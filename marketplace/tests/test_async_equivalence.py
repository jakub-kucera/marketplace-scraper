"""The gate for the async walk: the old and the new path write the same rows from the same responses.

For each scenario, the same starting rows are created twice, each time inside a transaction that is
rolled back afterwards. The first time the synchronous `QueryRunner` runs against a fake `requests`
session; the second time `walk_query` runs against an `httpx.MockTransport`. Both are served by one
responder function keyed on (URL without its query string, parameters), so they are shown
byte-identical pages, details and geocoder answers. What is compared:

- a normalised snapshot of every table the walk writes (no primary keys, no timestamps),
- the sequence of requests each side made, which pins the order of page, geocode and detail fetches,
- the row and new-ad counts the runner would record, and how a failure is classified.

Nothing is patched except the sleeps. The caps are the real ones (50 first-run ads, 25 notifications,
a streak of 40 for Sbazar), so the scenarios are sized to reach them.
"""
import json
import re
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Callable
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
import requests
import requests_random_user_agent  # type: ignore
from django.db import transaction
from django.utils import timezone

from marketplace.const import API_PAGE_SIZE, BAZOS_API_BASE_URL, BAZOS_ZIP_API_URL, PAGE_SIZE, SBAZAR_BASE_URL, SBAZAR_PAGE_SIZE
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.models import (
    Ad,
    AdDelivery,
    AdStatus,
    EmailPublisher,
    Marketplace,
    PhonePublisher,
    PostalCode,
    PriceChange,
    PriceType,
    Query,
)
from marketplace.scraping.aio.sites import site_for
from marketplace.scraping.aio.transport import AsyncClient
from marketplace.scraping.aio.walk import walk_query
from marketplace.scraping.aio.writer import DB, Writer
from marketplace.scraping.bazos.user_agent import default_user_agent
from marketplace.scraping.query_runner import QueryRunner
from marketplace.scraping.sbazar.sbazar_scraper import REQUEST_HEADERS as SBAZAR_HEADERS
from marketplace.tests.aio_support import RecordingPacer, run
from marketplace.tests.test_bazos_api_scraper import make_listing_item
from marketplace.tests.test_sbazar_scraper import make_row

pytestmark = pytest.mark.django_db

HTML_BLOCK = "<H1>Forbidden</H1>You don't have permission to access this server. IP: 37.114.63.5"
JSON_BLOCK = '{"error_code":"403","message":"You don\'t have permission to access this server. IP: 86.54.28.49"}'
BAZOS_SEARCH = "https://bazos.cz/search.php"
SBAZAR_SEARCH = f"{SBAZAR_BASE_URL}/api/v1/items/search"


# ---------------------------------------------------------------------------
# One world of listings, rendered the way each site serves them
# ---------------------------------------------------------------------------

CITIES = [("Praha 1", "110 00"), ("Brno", "602 00"), ("Ostrava", "702 00"), ("Plzeň", "301 00"), ("Praha 4", "140 00")]
PRICES: list[int | None] = [1200, 15000, None, 399, 89000, 5400, 760, 23500]


@dataclass(frozen=True)
class Item:
    id: int
    name: str
    price: int | None  # None is "Dohodou"
    topped: bool
    city: str
    zip_code: str
    email: int
    phone: int
    detail: str  # "ok", "missing" (no description to find) or "fail" (the detail request fails)

    @property
    def description(self) -> str:
        return f"Popis inzerátu {self.id}"


def items(first_id: int, count: int, *, topped_every: int = 0, price: int | None = -1) -> list[Item]:
    result = []
    for i in range(count):
        n = first_id + i
        city, zip_code = CITIES[n % len(CITIES)]
        result.append(Item(
            id=n, name=f"Notebook {n} model {n % 7}", price=PRICES[n % len(PRICES)] if price == -1 else price,
            topped=bool(topped_every) and n % topped_every == 0, city=city, zip_code=zip_code,
            email=0 if n % 4 == 0 else 1000 + n % 7, phone=0 if n % 9 == 0 else 2000 + n % 5,
            detail=("missing", "fail", "ok", "ok", "ok")[n % 5],
        ))
    return result


def chunks(listing, size):
    return [listing[i:i + size] for i in range(0, len(listing), size)]


@dataclass(frozen=True)
class Spec:
    status: int = 200
    text: str = ""
    headers: dict = field(default_factory=dict)


class Fail:
    """The request fails at the transport (a refused connection)."""


ZIP_ANSWERS = {
    "11000": [{"zip_code": "110 00", "latitude": "50.0835", "longitude": "14.4341", "city": "Praha 1"}],
    "60200": [{"zip_code": "602 00", "latitude": "49.1951", "longitude": "16.6068", "city": "Brno"}],
    "70200": [{"zip_code": "702 00", "latitude": "49.8346", "longitude": "18.2820", "city": "Ostrava"}],
}


def zip_answer(code: str):
    if code == "30100":
        return Spec(500, "upstream error")
    if code == "14000":
        return Fail()
    return Spec(200, json.dumps(ZIP_ANSWERS.get(code, [])))


class HtmlSite:
    marketplace = Marketplace.BAZOS.value
    page_size = PAGE_SIZE

    @staticmethod
    def price_raw(item: Item) -> str:
        return "Dohodou" if item.price is None else f"{item.price:,} Kč".replace(",", " ")

    def element(self, item: Item) -> str:
        date = "TOP [1.12.2026]" if item.topped else "[1.12.2026]"
        return (
            f'<div class="inzeraty"><div class="inzeratynadpis"><div class="nadpis">'
            f'<a href="/inzerat/{item.id}/ad.php">{item.name}</a></div><div class="velikost10">{date}</div>'
            f'<div class="popis">Prodám {item.name}.</div></div><div class="inzeratycena">{self.price_raw(item)}</div>'
            f'<div class="inzeratylok">{item.city}<br/>{item.zip_code}</div><div class="inzeratyview">{item.id % 90} x</div>'
            f'<div class="inzeratyakce"><span onclick="reportAd(1,\'{item.id}\',\'t\')">Označit špatný inzerát</span>'
            f'<span onclick="rateUser(1,\'{item.email}\',\'{item.phone}\',\'seller{item.id % 3}\')">Ohodnotit uživatele</span>'
            f"</div></div>"
        )

    def responder(self, pages: list[list[Item]], *, block_page: int | None = None, details: dict[int, Item] | None = None):
        catalog = {item.id: item for page in pages for item in page} | (details or {})

        def respond(base: str, params: dict[str, str]):
            if base == BAZOS_SEARCH:
                index = int(params["crz"]) // PAGE_SIZE
                if index == block_page:
                    return Spec(403, HTML_BLOCK)
                page = pages[index] if index < len(pages) else []
                return Spec(200, "<html><body>" + "".join(self.element(i) for i in page) + "</body></html>")
            if base == BAZOS_ZIP_API_URL:
                return zip_answer(params["query"])
            match = re.search(r"/inzerat/(\d+)/", base)
            assert match, f"unexpected request {base} {params}"
            item = catalog[int(match.group(1))]
            if item.detail == "fail":
                return Fail()
            body = f'<div class="popisdetail">{item.description}</div>' if item.detail == "ok" else "<html>removed</html>"
            return Spec(200, body)
        return respond


class ApiSite:
    marketplace = Marketplace.BAZOS_API.value
    page_size = 30

    @staticmethod
    def price_raw(item: Item) -> str:
        return HtmlSite.price_raw(item)

    def listing(self, item: Item) -> dict:
        return make_listing_item(
            id=str(item.id), title=item.name, price_formatted=self.price_raw(item), topped="true" if item.topped else "false",
            views=str(item.id % 90), locality=item.city, url=f"https://pc.bazos.cz/inzerat/{item.id}/ad.php",
        )

    @staticmethod
    def detail_payload(item: Item) -> dict:
        return {
            "description": item.description, "price_type": "EXACT", "price": str(item.id * 11),
            "email_id": str(item.email), "phone_id": str(item.phone),
        }

    def responder(self, pages: list[list[Item]], *, block_page: int | None = None, details: dict[int, Item] | None = None):
        catalog = {item.id: item for page in pages for item in page} | (details or {})
        starts = [sum(len(p) for p in pages[:i]) for i in range(len(pages))]
        total = sum(len(p) for p in pages)

        def respond(base: str, params: dict[str, str]):
            if base == f"{BAZOS_API_BASE_URL}/ads.php":
                assert params["limit"] == str(API_PAGE_SIZE)
                offset = int(params["offset"])
                if offset not in starts:
                    return Spec(200, "[]", {"x-total-count": str(total)})
                index = starts.index(offset)
                if index == block_page:
                    return Spec(403, JSON_BLOCK)
                return Spec(200, json.dumps([self.listing(i) for i in pages[index]]), {"x-total-count": str(total)})
            assert base == f"{BAZOS_API_BASE_URL}/ad-detail-2.php", f"unexpected request {base} {params}"
            item = catalog[int(params["ad_id"])]
            if item.detail == "fail":
                return Spec(500, "server error")
            if item.detail == "missing":
                return Spec(410, json.dumps({"status": "deleted"}))
            return Spec(200, json.dumps(self.detail_payload(item)))
        return respond


class SbazarSite:
    marketplace = Marketplace.SBAZAR.value
    page_size = SBAZAR_PAGE_SIZE

    @staticmethod
    def price_raw(item: Item) -> str:
        return "Dohodou" if item.price is None else f"{item.price} Kč"

    @staticmethod
    def row(item: Item) -> dict:
        return make_row(
            id=item.id, seo_name=f"{item.id}-ad", name=item.name, price=item.price or 0,
            price_by_agreement=item.price is None, topped=item.topped,
        )

    def responder(self, pages: list[list[Item]], *, block_page: int | None = None, details: dict[int, Item] | None = None):
        catalog = {item.id: item for page in pages for item in page} | (details or {})
        starts = [sum(len(p) for p in pages[:i]) for i in range(len(pages))]
        total = sum(len(p) for p in pages)

        def respond(base: str, params: dict[str, str]):
            if base == SBAZAR_SEARCH:
                offset = int(params["offset"])
                if offset not in starts:
                    return Spec(200, json.dumps({"results": [], "pagination": {"total": total}}))
                index = starts.index(offset)
                if index == block_page:
                    return Spec(403, "Forbidden")
                return Spec(200, json.dumps({"results": [self.row(i) for i in pages[index]], "pagination": {"total": total}}))
            match = re.fullmatch(rf"{re.escape(SBAZAR_BASE_URL)}/api/v1/items/(\d+)", base)
            assert match, f"unexpected request {base} {params}"
            item = catalog[int(match.group(1))]
            if item.detail == "fail":
                return Spec(404, "not found")
            return Spec(200, json.dumps({"description": item.description if item.detail == "ok" else ""}))
        return respond


SITES = {"bazos": HtmlSite(), "bazos_api": ApiSite(), "sbazar": SbazarSite()}
EVERY_SITE = pytest.mark.parametrize("site_name", list(SITES))


# ---------------------------------------------------------------------------
# The two ways of serving a responder
# ---------------------------------------------------------------------------

def normalise(url: str, params: dict | None) -> tuple[str, dict[str, str]]:
    """A request as the responder sees it: the URL without a query string, and every parameter as text."""
    parts = urlsplit(url)
    merged = dict(parse_qsl(parts.query, keep_blank_values=True))
    merged.update({key: str(value) for key, value in (params or {}).items()})
    return f"{parts.scheme}://{parts.netloc}{parts.path}", merged


def request_key(base: str, params: dict[str, str], user_agent: str | None) -> tuple:
    """What a request is for the comparison: where it went, with what, and as which kind of client.

    The User-Agent is compared by kind, not by value, because the pool agents are random. `None` is a
    synchronous request that set none, so `requests` supplied one from the desktop pool it patches
    in; the async client does the same by drawing from that pool, and both are "pool". The Android
    app's agent on the hidden API and `zip.php`, and Sbazar's fixed one, must match exactly.
    """
    return base, tuple(sorted(params.items())), user_agent_kind(base, user_agent)


def user_agent_kind(base: str, user_agent: str | None) -> str:
    # Sbazar's fixed agent is also one of the pool's, so what it is depends on where it was sent.
    if base.startswith(SBAZAR_BASE_URL):
        return "sbazar fixed" if user_agent == SBAZAR_HEADERS["User-Agent"] else f"unexpected: {user_agent}"
    if user_agent == default_user_agent():
        return "bazos app"
    if user_agent is None or user_agent in requests_random_user_agent.USER_AGENTS:
        return "desktop pool"
    return f"unexpected: {user_agent}"


class FakeResponse:
    """The slice of `requests.Response` the synchronous scrapers use."""

    def __init__(self, url: str, spec: Spec):
        self.url, self.status_code, self.text, self.headers = url, spec.status, spec.text, spec.headers

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error for url: {self.url}")


class FakeSession:
    def __init__(self, respond: Callable, seen: list):
        self._respond, self._seen = respond, seen

    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        base, merged = normalise(url, params)
        self._seen.append(request_key(base, merged, (headers or {}).get("User-Agent")))
        spec = self._respond(base, merged)
        if isinstance(spec, Fail):
            raise requests.ConnectionError("refused")
        return FakeResponse(url, spec)


def mock_transport(respond: Callable, seen: list) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        base, merged = normalise(str(request.url), None)
        seen.append(request_key(base, merged, request.headers["user-agent"]))
        spec = respond(base, merged)
        if isinstance(spec, Fail):
            raise httpx.ConnectError("refused")
        return httpx.Response(spec.status, text=spec.text, headers=spec.headers)
    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# Snapshots, and running one side
# ---------------------------------------------------------------------------

def snapshot() -> dict[str, list]:
    return {
        "ads": sorted(
            (a.marketplace, a.external_id, a.name, a.price_raw, a.price, a.price_type, a.short_description,
             a.full_description, a.location, a.url, a.topped,
             a.email_publisher.bazos_id if a.email_publisher else None, a.phone_publisher.bazos_id if a.phone_publisher else None)
            for a in Ad.objects.select_related("email_publisher", "phone_publisher")
        ),
        "deliveries": sorted(
            (d.ad.marketplace, d.ad.external_id, d.query.text, d.status, d.filter_reason or "")
            for d in AdDelivery.objects.select_related("ad", "query")
        ),
        "price_changes": sorted(
            (c.ad.external_id, c.old_price, c.new_price, c.old_price_amount, c.new_price_amount)
            for c in PriceChange.objects.select_related("ad")
        ),
        "email_publishers": sorted(EmailPublisher.objects.values_list("bazos_id", flat=True)),
        "phone_publishers": sorted(PhonePublisher.objects.values_list("bazos_id", flat=True)),
        "postal_codes": sorted(PostalCode.objects.values_list("code", "city", "latitude", "longitude")),
        "queries": sorted(Query.objects.values_list("text", "new_query")),
    }


@dataclass
class Result:
    snapshot: dict[str, list]
    requests: list
    failure: tuple | None
    counts: list[tuple[int, int]]  # (rows seen, new ads) of each query that finished, in order
    emitted_new: list[int]  # the async fetcher's own count of new deliveries, per query


def classify(error: Exception) -> tuple:
    if isinstance(error, MarketplaceBlockedError):
        return ("blocked", error.exit_ip)
    if isinstance(error, (requests.RequestException, httpx.HTTPError)):
        return ("request failed",)
    return (type(error).__name__, str(error))


def run_sync(queries: list[Query], respond: Callable, seen: list, counts: list) -> None:
    session = FakeSession(respond, seen)
    with patch("marketplace.scraping.bazos.bazos_scraper.sleep"), patch("marketplace.scraping.bazos.bazos_api_scraper.sleep"):
        for query in queries:
            runner = QueryRunner(query, session)
            new_ads = runner.run()
            query.save()  # what `ScrapeRunner` does after a successful run
            counts.append((runner.rows_seen_counter, new_ads))


def run_async(queries: list[Query], respond: Callable, seen: list, counts: list, emitted: list) -> None:
    async def main():
        client = AsyncClient(use_tor=False, transport=mock_transport(respond, seen))
        db = DB()
        try:
            # One writer for the whole site, as the runner will have: the second query starts the
            # moment the first returns, with nothing in between to let its writes catch up.
            async with Writer(db) as writer:
                for query in queries:
                    outcome = await walk_query(query, site_for(query.marketplace), client, db, writer, RecordingPacer())
                    counts.append((outcome.rows_seen, outcome.new_ads))
                    emitted.append(outcome.emitted_new)
        finally:
            await client.aclose()
    run(main())


@dataclass
class Scenario:
    site: object
    respond: Callable
    query: dict = field(default_factory=dict)
    world: Callable[[Query], None] = lambda query: None
    second: dict | None = None  # a second query of the same site, walked right after the first


def run_side(scenario: Scenario, side: str) -> Result:
    seen: list = []
    counts: list = []
    emitted: list = []
    with transaction.atomic():
        def make(text: str, fields: dict) -> Query:
            return Query.objects.create(
                text=text, marketplace=scenario.site.marketplace, location_center="", location_radius=25,
                price_lower=0, price_upper=0, **{"new_query": False, **fields},
            )

        queries = [make("equiv", scenario.query)]
        scenario.world(queries[0])
        if scenario.second is not None:
            queries.append(make("second", scenario.second))
        failure = None
        try:
            if side == "sync":
                run_sync(queries, scenario.respond, seen, counts)
            else:
                run_async(queries, scenario.respond, seen, counts, emitted)
        except Exception as e:
            failure = classify(e)
        result = Result(snapshot(), seen, failure, counts, emitted)
        transaction.set_rollback(True)
    return result


def assert_equivalent(scenario: Scenario) -> tuple[Result, Result]:
    old, new = run_side(scenario, "sync"), run_side(scenario, "async")

    assert new.failure == old.failure
    for table in old.snapshot:
        assert new.snapshot[table] == old.snapshot[table], f"{table} differ"
    assert new.requests == old.requests, "the two paths asked for different things, or in a different order"
    assert new.counts == old.counts, "(rows seen, new ads) per query"
    if new.failure is None:
        assert new.emitted_new == [new_ads for _, new_ads in new.counts], "the fetcher's count of new deliveries and the writer's must agree"
    return old, new


# ---------------------------------------------------------------------------
# Starting rows
# ---------------------------------------------------------------------------

def store(site, item: Item, query: Query | None = None, *, status=AdStatus.PENDING, price_raw: str | None = None,
          full_description: str | None = None, price: int | None = -1) -> Ad:
    ad = Ad.objects.create(
        external_id=item.id, marketplace=site.marketplace, url=f"https://pc.bazos.cz/inzerat/{item.id}/ad.php",
        name=item.name, price_raw=price_raw if price_raw is not None else site.price_raw(item),
        price=item.price if price == -1 else price, price_type=PriceType.EXACT if item.price else PriceType.NEGOTIABLE,
        location=f"{item.city}, {item.zip_code}", topped=item.topped, short_description="", publisher_name="seller",
        view_count=1, publish_date=timezone.now() - timedelta(days=3), full_description=full_description,
    )
    if query is not None:
        AdDelivery.objects.create(ad=ad, query=query, status=status)
    return ad


def another_query(query: Query, text: str = "other") -> Query:
    return Query.objects.create(
        text=text, marketplace=query.marketplace, location_center="", location_radius=25,
        price_lower=0, price_upper=0, new_query=False,
    )


# ---------------------------------------------------------------------------
# The scenarios
# ---------------------------------------------------------------------------

def is_detail(base: str) -> bool:
    return "/inzerat/" in base or base.endswith("/ad-detail-2.php") or bool(
        re.fullmatch(rf"{re.escape(SBAZAR_BASE_URL)}/api/v1/items/\d+", base)
    )


MODES = {
    "existing": {"new_query": False, "load_full_description": True},
    "new": {"new_query": True, "ignore_first_run": False, "load_full_description": True},
    "suppressed": {"new_query": True, "ignore_first_run": True, "load_full_description": True},
}


def fetched_details(result: Result) -> set:
    """Distinct detail requests: a failing request is retried, which is not another detail."""
    return {request for request in result.requests if is_detail(request[0])}


@EVERY_SITE
def test_1_a_new_query_stops_at_the_first_run_cap_and_suppresses_what_the_flood_cap_excludes(site_name):
    """More than 50 non-topped ads across pages, topped ones mixed in, details wanted, codes to geocode."""
    site = SITES[site_name]
    world = items(1, 130, topped_every=6)
    pages = chunks(world, site.page_size)
    assert sum(not i.topped for i in world) > 50 and len(pages) > 1
    expected_stored, non_topped = [], 0
    for item in world:
        non_topped += not item.topped
        if non_topped == 50:
            break
        expected_stored.append(item.id)
    assert any(i.topped for i in world[:len(expected_stored)])

    old, new = assert_equivalent(Scenario(
        site, site.responder(pages), {"new_query": True, "ignore_first_run": False, "load_full_description": True},
        world=lambda query: PostalCode.objects.create(code="70200", city="Ostrava", latitude=49.83, longitude=18.28),
    ))

    assert [row[1] for row in new.snapshot["ads"]] == expected_stored
    statuses = [d[3] for d in new.snapshot["deliveries"]]
    assert statuses.count(AdStatus.PENDING) == 25 and statuses.count(AdStatus.SUPPRESSED) == len(expected_stored) - 25
    assert new.snapshot["queries"] == [("equiv", False)]
    assert new.counts[0][1] == new.emitted_new[0] == len(expected_stored)
    assert len(fetched_details(new)) == 25, "no detail fetch past the notification cap"


@EVERY_SITE
def test_2_a_new_query_with_ignore_first_run_walks_the_whole_catalog_and_notifies_nobody(site_name):
    site = SITES[site_name]
    world = items(1, 130, topped_every=6)

    def starting_rows(query):
        other = another_query(query)
        for item in (world[2], world[7]):  # ads another query found first: not new, so never geocoded
            store(site, item, other)

    old, new = assert_equivalent(Scenario(
        site, site.responder(chunks(world, site.page_size)), MODES["suppressed"], world=starting_rows,
    ))

    assert [row[1] for row in new.snapshot["ads"]] == [i.id for i in world], "no cap stops a suppressed first run"
    mine = [d for d in new.snapshot["deliveries"] if d[2] == "equiv"]
    assert len(mine) == len(world) and {d[3] for d in mine} == {AdStatus.SUPPRESSED} and {d[4] for d in mine} == {""}
    assert (new.counts[0][1], new.emitted_new[0]) == (0, 0), "suppressed deliveries are not counted"
    assert not fetched_details(new), "no detail fetch for a delivery nobody will read"
    assert ("equiv", False) in new.snapshot["queries"]


@pytest.mark.parametrize("site_name", ["bazos", "bazos_api"])
def test_3_a_known_ad_ends_the_walk_but_the_publishers_of_the_whole_page_are_still_resolved(site_name):
    site = SITES[site_name]
    known = items(1, 8)
    fresh = items(101, 6)
    page_one = [fresh[0], replace(known[1], topped=True), fresh[1], known[2], fresh[2], fresh[3]]

    def starting_rows(query):
        for item in known:
            store(site, item, query)

    old, new = assert_equivalent(Scenario(
        site, site.responder([page_one, [fresh[4], fresh[5]]]), {"load_full_description": True}, world=starting_rows,
    ))

    stored = {row[1] for row in new.snapshot["ads"]}
    assert {101, 102} <= stored and not stored & {103, 104, 105, 106}, "stopped at the first known, non-topped ad"
    if site_name == "bazos":
        assert {i.email for i in page_one if i.email} <= set(new.snapshot["email_publishers"]), "ads past the stop too"
    assert not [r for r in new.requests if r[0] == BAZOS_SEARCH and dict(r[1]).get("crz") == str(PAGE_SIZE)]


def test_3_sbazar_needs_forty_known_ads_in_a_row_and_counts_them_across_a_page_boundary():
    site = SITES["sbazar"]
    known = items(1, 140)
    page_one = [items(500, 1)[0], *known[:30], items(501, 1)[0], *known[30:60], items(502, 1)[0], *known[60:97]]
    page_two = [*known[97:100], *items(600, 5), *known[100:]]
    assert len(page_one) == SBAZAR_PAGE_SIZE and len(page_two) == 48

    def starting_rows(query):
        for item in known:
            store(site, item, query)

    old, new = assert_equivalent(Scenario(
        site, site.responder([page_one, page_two]), {"load_full_description": True}, world=starting_rows,
    ))

    stored = {row[1] for row in new.snapshot["ads"]}
    assert {500, 501, 502} <= stored, "an unknown ad restarts the count"
    assert not stored & set(range(600, 605)), "the walk stopped at the fortieth known ad, three rows into page two"
    assert new.counts[0][0] == len(page_one) + 3


@EVERY_SITE
def test_4_a_known_ad_with_a_new_price_is_recorded_and_every_delivery_of_it_is_reopened(site_name):
    site = SITES[site_name]
    known = items(1, 6, price=2500)
    page = [
        replace(known[0], topped=True),
        replace(known[1], price=1900, topped=True),
        replace(known[2], price=None, topped=True),
        items(101, 1)[0],
        replace(known[3], price=990),
        items(102, 1)[0],
    ]

    def starting_rows(query):
        other = another_query(query)
        for index, item in enumerate(known):
            ad = store(site, item, query, status=AdStatus.SENT if index % 2 else AdStatus.SUPPRESSED)
            if index in (1, 2):
                AdDelivery.objects.create(ad=ad, query=other, status=AdStatus.SENT)

    old, new = assert_equivalent(Scenario(site, site.responder([page]), world=starting_rows))

    assert len(new.snapshot["price_changes"]) == 3
    assert [d[3] for d in new.snapshot["deliveries"] if d[1] in (2, 3, 4)] == [AdStatus.PRICE_CHANGED] * 5


@EVERY_SITE
def test_5_more_than_the_notification_cap_of_new_ads_are_recorded_suppressed_and_not_fetched(site_name):
    site = SITES[site_name]
    fresh = items(1, 36, topped_every=7)
    known = items(900, 3)
    pages = chunks([*fresh, *known], site.page_size)

    def starting_rows(query):
        for item in known:
            store(site, item, query)
        PostalCode.objects.create(code="11000", city="Praha 1", latitude=50.08, longitude=14.43)

    old, new = assert_equivalent(Scenario(
        site, site.responder(pages), {"load_full_description": True}, world=starting_rows,
    ))

    statuses = [d[3] for d in new.snapshot["deliveries"]]
    assert statuses.count(AdStatus.SUPPRESSED) == 36 - 25
    assert statuses.count(AdStatus.PENDING) == 25 + 3, "the three known ads were already pending"
    assert len(fetched_details(new)) == 25
    assert new.counts[0][1] == 36


@pytest.mark.parametrize("mode", list(MODES))
@EVERY_SITE
def test_6_the_same_ad_twice_in_one_walk(site_name, mode):
    site = SITES[site_name]
    first, second, third, fourth = items(1, 4, price=1500)
    again = replace(first, price=1100, topped=True)
    page = [first, second, again, third, replace(second, topped=True), fourth, items(200, 1)[0]]

    old, new = assert_equivalent(Scenario(
        site, site.responder(chunks(page, site.page_size)), MODES[mode],
    ))

    assert [row[1] for row in new.snapshot["ads"]].count(1) == 1
    if mode == "existing":
        assert [c[0] for c in new.snapshot["price_changes"]] == [1], "the repeat of ad 1 carried another price"
    else:
        assert not new.snapshot["price_changes"], "a new query never compares prices"


@pytest.mark.parametrize("mode", list(MODES))
@EVERY_SITE
def test_7_a_403_on_page_two_fails_both_and_leaves_the_same_rows_behind(site_name, mode):
    site = SITES[site_name]
    pages = chunks(items(1, site.page_size * 3, topped_every=1), site.page_size)

    old, new = assert_equivalent(Scenario(
        site, site.responder(pages, block_page=1), MODES[mode],
    ))

    expected = {
        "bazos": ("blocked", "37.114.63.5"), "bazos_api": ("blocked", "86.54.28.49"), "sbazar": ("request failed",),
    }[site_name]
    assert new.failure == expected
    assert len(new.snapshot["ads"]) == site.page_size
    assert new.snapshot["queries"] == [("equiv", mode != "existing")], "a failed walk leaves a new query new"


@EVERY_SITE
def test_8_an_ad_another_query_stored_is_reused_and_only_described_when_it_has_no_description(site_name):
    site = SITES[site_name]
    with_text, without_text, empty_text, brand_new = items(1, 4)

    def starting_rows(query):
        other = another_query(query)
        store(site, with_text, other, full_description="the other query already has this one")
        store(site, without_text, other, price_raw="stored price", price=77)
        store(site, empty_text, other, full_description="")

    old, new = assert_equivalent(Scenario(
        site, site.responder([[with_text, without_text, empty_text, brand_new]]), {"load_full_description": True},
        world=starting_rows,
    ))

    rows = {row[1]: row for row in new.snapshot["ads"]}
    assert rows[with_text.id][7] == "the other query already has this one"
    assert rows[empty_text.id][7] == "", "an empty description is still a description"
    assert sorted(d[1] for d in new.snapshot["deliveries"] if d[2] == "equiv") == [1, 2, 3, 4]
    assert len(fetched_details(new)) == 2, "only the ad with no description and the brand new one"


@EVERY_SITE
def test_9_a_second_query_of_the_site_finds_what_the_first_just_stored_already_there(site_name):
    """No pause between the two walks: the barrier is all that makes the first one's rows visible."""
    site = SITES[site_name]
    shared = items(1, 24, topped_every=5)
    only_second = items(300, 4)

    old, new = assert_equivalent(Scenario(
        site, site.responder(chunks([*shared, *only_second], site.page_size)),
        {"load_full_description": True}, second={"load_full_description": True},
    ))

    assert len(new.counts) == 2
    first_new, second_new = new.counts[0][1], new.counts[1][1]
    assert first_new == second_new == 28, "each query is new to every ad, so each creates 28 deliveries"
    if site_name == "bazos":
        resolved = [dict(r[1])["query"] for r in new.requests if r[0] == BAZOS_ZIP_API_URL]
        assert [resolved.count(code) for code in ZIP_ANSWERS] == [1, 1, 1], "a code that resolved is never asked for twice"
    assert len(new.snapshot["ads"]) == 28, "one Ad row per listing however many queries found it"


def expected_user_agent_kind(base: str) -> str:
    if base.endswith(("/zip.php", "/ads.php", "/ad-detail-2.php")):
        return "bazos app"  # the hidden API is the Android app's, and so is the geocoder the scraper calls
    if base.startswith(SBAZAR_BASE_URL):
        return "sbazar fixed"
    return "desktop pool"  # Bazos's HTML site


@EVERY_SITE
def test_10_every_request_goes_out_as_the_kind_of_client_the_synchronous_path_uses(site_name):
    """The gate compares the kind of User-Agent request by request; this states what each must be."""
    site = SITES[site_name]

    old, new = assert_equivalent(Scenario(site, site.responder([items(1, 6)]), {"load_full_description": True}))

    assert new.requests, "nothing was requested"
    assert {(base, kind) for base, _, kind in new.requests if kind != expected_user_agent_kind(base)} == set()
