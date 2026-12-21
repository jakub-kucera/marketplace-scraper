"""The three async site adapters, against `httpx.MockTransport` with varied pages.

Each adapter is the async twin of one synchronous scraper, so these tests pin the same things the
synchronous ones do: what a page becomes, where paging stops, where the pacing sits, what a 403 or a
dead transport does, and which of those raise. No database is needed except where a `Query` row
supplies a category.
"""
from contextlib import aclosing
from unittest.mock import patch

import httpx
import pytest
import requests_random_user_agent  # type: ignore

from marketplace.const import (
    API_PAGE_SIZE,
    BAZOS_API_BASE_URL,
    BAZOS_DETAIL_WAIT_TIME,
    BAZOS_PAGE_WAIT_TIME,
    MAX_ATTEMPTS,
    PAGE_SIZE,
    SBAZAR_BASE_URL,
    SBAZAR_PAGE_SIZE,
)
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.models import Marketplace, PriceType, Query
from marketplace.scraping.aio import sites
from marketplace.scraping.aio.sites import (
    AD_FIELDS,
    NO_DETAIL,
    BazosApiSite,
    BazosHtmlSite,
    Detail,
    Listing,
    SbazarSite,
    site_for,
)
from marketplace.scraping.aio.transport import AsyncClient
from marketplace.scraping.bazos.user_agent import default_user_agent
from marketplace.scraping.sbazar.sbazar_scraper import REQUEST_HEADERS as SBAZAR_HEADERS
from marketplace.tests.aio_support import RecordingPacer, run
from marketplace.tests.test_bazos_api_scraper import load_fixture, make_listing_item
from marketplace.tests.test_parse_product import make_product_html
from marketplace.tests.test_sbazar_scraper import make_row

JSON_BLOCK = '{"error_code":"403","message":"You don\'t have permission to access this server. IP: 86.54.28.49"}'
HTML_BLOCK = "<H1>Forbidden</H1>You don't have permission to access this server. IP: 37.114.63.5"


def general_query(**overrides) -> Query:
    fields = dict(text="thinkpad", location_center="", location_radius=25, price_lower=0, price_upper=0)
    return Query(**{**fields, **overrides})


class Server:
    """An `httpx.MockTransport` that records requests and answers from a callable."""

    def __init__(self, answer):
        self.requests: list[httpx.Request] = []
        self._answer = answer
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self._answer(request)
        if isinstance(result, Exception):
            raise result
        return result

    def client(self) -> AsyncClient:
        return AsyncClient(use_tor=False, transport=self.transport)


async def collect(site, client, query, pacer):
    """The pages an adapter yielded, and what it raised after them, if anything."""
    pages, error = [], None
    try:
        async with aclosing(site.pages(client, query, pacer)) as stream:
            async for page in stream:
                pages.append(page)
    except Exception as e:
        error = e
    return pages, error


def walk_pages(server, site, query=None):
    pacer = RecordingPacer()
    pages, error = run(collect(site, server.client(), query or general_query(), pacer))
    return pages, error, pacer


# ---------------------------------------------------------------------------
# The registry and the data classes
# ---------------------------------------------------------------------------

def test_each_marketplace_has_its_adapter_and_vinted_has_none():
    assert isinstance(site_for(Marketplace.BAZOS), BazosHtmlSite)
    assert isinstance(site_for("bazos_api"), BazosApiSite)
    assert isinstance(site_for("sbazar"), SbazarSite)
    with pytest.raises(KeyError):
        site_for(Marketplace.VINTED)


def test_the_dedup_streak_is_copied_from_the_synchronous_scraper():
    assert (BazosHtmlSite().dedup_break_streak, BazosApiSite().dedup_break_streak) == (1, 1)
    assert SbazarSite().dedup_break_streak == 40


def test_only_bazos_html_resolves_publishers_when_a_page_is_parsed():
    assert (BazosHtmlSite.resolves_publishers_on_pages, BazosApiSite.resolves_publishers_on_pages,
            SbazarSite.resolves_publishers_on_pages) == (True, False, False)


@pytest.mark.parametrize(("detail", "sets_description"), [
    (NO_DETAIL, False),
    (Detail("html", description=""), True),
    (Detail("html", description="Text"), True),
    (Detail("api", payload={"description": ""}), True),
    (Detail("api", payload={"description": None}), False),
    (Detail("api", payload={}), False),
    (Detail("sbazar", payload={"description": "Popis"}), True),
    (Detail("sbazar", payload={"description": ""}), False),
    (Detail("sbazar", payload={"description": None}), False),
])
def test_a_detail_knows_whether_applying_it_leaves_the_ad_with_a_description(detail, sets_description):
    """The fetcher cannot ask the database, so it needs this to decide a later detail fetch."""
    assert detail.sets_description is sets_description


# ---------------------------------------------------------------------------
# Bazos HTML
# ---------------------------------------------------------------------------

def html_page(*elements: str) -> httpx.Response:
    return httpx.Response(200, text="<html><body>" + "".join(elements) + "</body></html>")


def html_server(*pages):
    """Serves page N for `crz=N*PAGE_SIZE`; past the list, a page with no ads."""
    def answer(request: httpx.Request):
        index = int(request.url.params["crz"]) // PAGE_SIZE
        return pages[index] if index < len(pages) else html_page()
    return Server(answer)


def test_html_pages_come_back_one_list_per_page_and_an_empty_page_ends_the_walk():
    server = html_server(
        html_page(
            make_product_html(bazos_id=301, price="12 000 Kč", topped=True, publisher_email_id=51, publisher_phone_id=61),
            make_product_html(bazos_id=302, price="Dohodou", publisher_email_id=0, publisher_phone_id=62),
            make_product_html(bazos_id=303, price="450 Kč", publisher_email_id=53, publisher_phone_id=0),
        ),
        html_page(make_product_html(bazos_id=304, price="7 Kč")),
    )

    pages, error, pacer = walk_pages(server, BazosHtmlSite())

    assert error is None
    assert [[listing.external_id for listing in page] for page in pages] == [[301, 302, 303], [304]]
    first = pages[0]
    assert [(listing.topped, listing.price_raw) for listing in first] == [(True, "12 000 Kč"), (False, "Dohodou"), (False, "450 Kč")]
    assert [(listing.email_id, listing.phone_id) for listing in first] == [(51, 61), (0, 62), (53, 0)]
    assert all(isinstance(listing, Listing) and isinstance(listing.external_id, int) for page in pages for listing in page)
    assert first[0].fields["url"] == "https://bazos.cz/inzerat/301/macbook-pro-15.php", "made absolute from the page URL"
    assert len(server.requests) == 3
    assert pacer.waits == [BAZOS_PAGE_WAIT_TIME] * 3, "a wait before every page, the first included"


def test_a_html_listing_carries_exactly_the_ad_fields_and_no_publisher_rows():
    server = html_server(html_page(make_product_html(
        bazos_id=310, name="ThinkPad  T14", price="15 500 Kč", location="Praha", view_count="9", short_desc="Popis",
        publisher_name="Seller",
    )))

    pages, _, _ = walk_pages(server, BazosHtmlSite())

    (listing,) = pages[0]
    assert set(listing.fields) == set(AD_FIELDS)
    assert listing.marketplace == "bazos"
    assert (listing.fields["name"], listing.fields["price"], listing.fields["price_type"]) == ("ThinkPad T14", 15500, PriceType.EXACT)
    assert (listing.fields["short_description"], listing.fields["publisher_name"], listing.fields["view_count"]) == ("Popis", "Seller", "9")
    assert listing.fields["marketplace"] == Marketplace.BAZOS and listing.fields["external_id"] == 310


def test_a_page_that_never_loads_ends_the_walk_without_raising():
    served = [html_page(make_product_html(bazos_id=320))]

    def answer(request):
        return served.pop(0) if served else httpx.ReadTimeout("stalled")

    server = Server(answer)

    pages, error, pacer = walk_pages(server, BazosHtmlSite())

    assert error is None and [listing.external_id for listing in pages[0]] == [320] and len(pages) == 1
    assert len(server.requests) == 1 + MAX_ATTEMPTS
    assert len(pacer.waits) == 2


def test_a_403_on_the_second_page_raises_blocked_after_the_first_was_yielded():
    server = html_server(html_page(make_product_html(bazos_id=330)), httpx.Response(403, text=HTML_BLOCK))

    pages, error, _ = walk_pages(server, BazosHtmlSite())

    assert [[listing.external_id for listing in page] for page in pages] == [[330]]
    assert isinstance(error, MarketplaceBlockedError) and error.exit_ip == "37.114.63.5"


def test_a_malformed_element_costs_the_whole_page():
    broken = make_product_html(bazos_id=341).replace('<div class="inzeratycena">35 000 Kč</div>', "")
    server = html_server(html_page(make_product_html(bazos_id=340), broken))

    pages, error, _ = walk_pages(server, BazosHtmlSite())

    assert pages == [] and isinstance(error, AttributeError)


def test_a_consumer_that_stops_after_one_page_asks_for_no_more():
    server = html_server(html_page(make_product_html(bazos_id=350)), html_page(make_product_html(bazos_id=351)))

    async def first_page_only():
        async with aclosing(BazosHtmlSite().pages(server.client(), general_query(), RecordingPacer())) as stream:
            async for page in stream:
                return page

    page = run(first_page_only())

    assert [listing.external_id for listing in page] == [350]
    assert len(server.requests) == 1


@pytest.mark.django_db
def test_a_query_with_a_category_walks_the_category_urls(query):
    server = html_server(html_page(make_product_html(bazos_id=360)))

    walk_pages(server, BazosHtmlSite(), query)

    assert str(server.requests[0].url).startswith(query.url)


def listing_for(url: str, external_id: int = 370) -> Listing:
    return Listing("bazos", external_id, False, "1 Kč", {"url": url})


def test_html_detail_waits_then_returns_the_description_text():
    page = httpx.Response(200, text='<div class="popisdetail">Prodam <b>levne</b>.</div>')
    server = Server(lambda request: page)
    pacer = RecordingPacer()

    detail = run(BazosHtmlSite().detail(server.client(), listing_for("https://pc.bazos.cz/inzerat/370/x.php"), pacer))

    assert detail == Detail("html", description="Prodam levne.")
    assert pacer.waits == [BAZOS_DETAIL_WAIT_TIME]
    assert str(server.requests[0].url) == "https://pc.bazos.cz/inzerat/370/x.php"


@pytest.mark.parametrize("answer", [
    httpx.Response(200, text="<html>removed</html>"),
    httpx.Response(404, text="<html>gone</html>"),
    httpx.ConnectError("down"),
])
def test_html_detail_with_no_description_block_or_no_answer_means_no_description(answer):
    server = Server(lambda request: answer)

    detail = run(BazosHtmlSite().detail(server.client(), listing_for("https://pc.bazos.cz/inzerat/371/x.php"), RecordingPacer()))

    assert detail is NO_DETAIL


def test_html_detail_raises_blocked_on_a_403_instead_of_parsing_the_block_body():
    server = Server(lambda request: httpx.Response(403, text=HTML_BLOCK))

    with pytest.raises(MarketplaceBlockedError) as excinfo:
        run(BazosHtmlSite().detail(server.client(), listing_for("https://pc.bazos.cz/inzerat/372/x.php"), RecordingPacer()))

    assert excinfo.value.exit_ip == "37.114.63.5"


# ---------------------------------------------------------------------------
# Bazos API
# ---------------------------------------------------------------------------

def api_items(first_id: int, count: int) -> list[dict]:
    return [make_listing_item(id=str(first_id + i), title=f"Ad {first_id + i}", price_formatted=f"{(first_id + i) % 97 + 1} 000 Kč",
                              topped="true" if i % 4 == 0 else "false") for i in range(count)]


def api_response(items, total=None, status=200):
    headers = {} if total is None else {"x-total-count": str(total)}
    return httpx.Response(status, json=items, headers=headers)


def api_server(*responses):
    """Serves response N for `offset` N-th request; asserts the paging params on the way."""
    queue = list(responses)

    def answer(request: httpx.Request):
        assert request.url.path.endswith("/ads.php")
        assert request.url.params["limit"] == str(API_PAGE_SIZE)
        return queue.pop(0)
    return Server(answer)


def test_api_pages_follow_the_offset_and_stop_when_the_total_is_reached():
    server = api_server(api_response(api_items(100, 4), total=7), api_response(api_items(200, 3), total=7))

    pages, error, pacer = walk_pages(server, BazosApiSite())

    assert error is None
    assert [[listing.external_id for listing in page] for page in pages] == [[100, 101, 102, 103], [200, 201, 202]]
    assert [r.url.params["offset"] for r in server.requests] == ["0", "4"]
    assert pacer.waits == [BAZOS_PAGE_WAIT_TIME], "paced between pages, not before the first and not after the last"
    assert [listing.topped for listing in pages[0]] == [True, False, False, False]


def test_an_api_walk_without_a_total_runs_until_an_empty_page():
    server = api_server(api_response(api_items(10, 2)), api_response(api_items(20, 5)), api_response([]))

    pages, _, pacer = walk_pages(server, BazosApiSite())

    assert [len(page) for page in pages] == [2, 5]
    assert [r.url.params["offset"] for r in server.requests] == ["0", "2", "7"]
    assert pacer.waits == [BAZOS_PAGE_WAIT_TIME] * 2


def test_an_api_listing_has_the_fields_the_synchronous_scraper_builds():
    item = make_listing_item(id="221354384", price_formatted="Dohodou", topped="false", views="12")
    server = api_server(api_response([item], total=1))

    pages, _, _ = walk_pages(server, BazosApiSite())

    (listing,) = pages[0]
    assert set(listing.fields) == set(AD_FIELDS)
    assert (listing.marketplace, listing.external_id, listing.price_raw) == ("bazos_api", 221354384, "Dohodou")
    assert (listing.fields["price"], listing.fields["price_type"], listing.fields["view_count"]) == (None, PriceType.NEGOTIABLE, 12)
    assert (listing.fields["short_description"], listing.fields["publisher_name"], listing.email_id, listing.phone_id) == ("", "", 0, 0)


@pytest.mark.parametrize(("status", "body", "exit_ip"), [(403, JSON_BLOCK, "86.54.28.49"), (429, HTML_BLOCK, "37.114.63.5")])
def test_an_api_block_raises_after_the_pages_before_it(status, body, exit_ip):
    server = api_server(api_response(api_items(1, 3), total=9), httpx.Response(status, text=body))

    pages, error, _ = walk_pages(server, BazosApiSite())

    assert len(pages) == 1
    assert isinstance(error, MarketplaceBlockedError) and error.exit_ip == exit_ip


def test_any_other_api_status_or_no_answer_ends_the_walk_quietly():
    server = api_server(api_response(api_items(1, 3), total=9), httpx.Response(500, text="oops"))
    pages, error, _ = walk_pages(server, BazosApiSite())
    assert len(pages) == 1 and error is None

    server = Server(lambda request: httpx.ConnectError("down"))
    pages, error, _ = walk_pages(server, BazosApiSite())
    assert pages == [] and error is None and len(server.requests) == MAX_ATTEMPTS


def test_a_malformed_api_row_hands_over_the_rows_before_it_and_then_raises():
    items = api_items(500, 5)
    del items[3]["views"]
    server = api_server(api_response(items, total=50))

    pages, error, pacer = walk_pages(server, BazosApiSite())

    assert [[listing.external_id for listing in page] for page in pages] == [[500, 501, 502]]
    assert isinstance(error, KeyError)
    assert pacer.waits == [], "the next page is never paced for, let alone fetched"
    assert len(server.requests) == 1


def test_a_consumer_that_stops_before_the_malformed_row_never_sees_it():
    items = api_items(600, 5)
    del items[4]["id"]
    server = api_server(api_response(items, total=50))

    async def take_three():
        taken = []
        async with aclosing(BazosApiSite().pages(server.client(), general_query(), RecordingPacer())) as stream:
            async for page in stream:
                taken.extend(page[:3])
                break
        return taken

    assert [listing.external_id for listing in run(take_three())] == [600, 601, 602]


def api_listing(external_id: int = 221354384) -> Listing:
    return Listing("bazos_api", external_id, False, "1 Kč", {})


def test_api_detail_waits_then_returns_the_payload():
    payload = load_fixture("ad_detail.json")
    server = Server(lambda request: httpx.Response(200, json=payload))
    pacer = RecordingPacer()

    detail = run(BazosApiSite().detail(server.client(), api_listing(), pacer))

    assert detail == Detail("api", payload=payload) and detail.sets_description
    assert pacer.waits == [BAZOS_DETAIL_WAIT_TIME]
    request = server.requests[0]
    assert str(request.url).startswith(f"{BAZOS_API_BASE_URL}/ad-detail-2.php") and request.url.params["ad_id"] == "221354384"


@pytest.mark.parametrize("answer", [
    httpx.Response(410, json={"status": "deleted"}),
    httpx.Response(500, text="oops"),
    httpx.Response(404, text="nope"),
    httpx.ReadTimeout("stalled"),
])
def test_api_detail_that_is_gone_or_unanswered_changes_nothing(answer):
    server = Server(lambda request: answer)

    assert run(BazosApiSite().detail(server.client(), api_listing(), RecordingPacer())) is NO_DETAIL


@pytest.mark.parametrize(("status", "body"), [(403, JSON_BLOCK), (429, HTML_BLOCK)])
def test_api_detail_raises_on_a_block_so_the_caller_can_rotate(status, body):
    server = Server(lambda request: httpx.Response(status, text=body))

    with pytest.raises(MarketplaceBlockedError):
        run(BazosApiSite().detail(server.client(), api_listing(), RecordingPacer()))


# ---------------------------------------------------------------------------
# Sbazar
# ---------------------------------------------------------------------------

def sbazar_rows(first_id: int, count: int) -> list[dict]:
    return [make_row(id=first_id + i, seo_name=f"{first_id + i}-x", price=(first_id + i) % 50 * 100,
                     price_by_agreement=(i % 5 == 4)) for i in range(count)]


def sbazar_server(*payloads):
    queue = list(payloads)

    def answer(request: httpx.Request):
        assert request.url.path == "/api/v1/items/search"
        item = queue.pop(0)
        return item if isinstance(item, (httpx.Response, Exception)) else httpx.Response(200, json=item)
    return Server(answer)


def test_sbazar_pages_follow_the_offset_and_stop_on_a_short_page():
    server = sbazar_server(
        {"results": sbazar_rows(1000, SBAZAR_PAGE_SIZE)},
        {"results": sbazar_rows(2000, 7)},
    )

    pages, error, pacer = walk_pages(server, SbazarSite())

    assert error is None
    assert [len(page) for page in pages] == [SBAZAR_PAGE_SIZE, 7]
    assert [r.url.params["offset"] for r in server.requests] == ["0", str(SBAZAR_PAGE_SIZE)]
    assert pacer.waits == [], "Sbazar is not paced"


def test_sbazar_stops_when_the_total_is_reached_even_on_a_full_page():
    server = sbazar_server({"results": sbazar_rows(1, SBAZAR_PAGE_SIZE), "pagination": {"total": SBAZAR_PAGE_SIZE}})

    pages, _, _ = walk_pages(server, SbazarSite())

    assert len(pages) == 1 and len(server.requests) == 1


def test_sbazar_stops_on_an_empty_page_and_on_a_missing_results_key():
    server = sbazar_server({"results": []})
    assert walk_pages(server, SbazarSite())[0] == []
    server = sbazar_server({"pagination": None})
    assert walk_pages(server, SbazarSite())[0] == []


def test_the_page_cap_is_the_only_stop_when_every_page_is_full_and_the_total_is_unknown():
    with patch.object(sites, "SBAZAR_MAX_PAGES", 3):
        server = sbazar_server(*[{"results": sbazar_rows(i * 1000, SBAZAR_PAGE_SIZE)} for i in range(5)])

        pages, error, _ = walk_pages(server, SbazarSite())

    assert error is None and len(pages) == 3 and len(server.requests) == 3


def test_the_query_builds_the_request_and_the_headers_are_the_synchronous_ones():
    server = sbazar_server({"results": sbazar_rows(1, 1)})
    query = general_query(text="rtx 4070", price_lower=4000, price_upper=15000, marketplace=Marketplace.SBAZAR,
                          extra_params={"category_id": 22, "base_url": "https://staging.sbazar.cz"})

    pages, _, _ = walk_pages(server, SbazarSite(), query)

    request = server.requests[0]
    assert request.url.host == "staging.sbazar.cz"
    assert dict(request.url.params) == {
        "limit": str(SBAZAR_PAGE_SIZE), "phrase": "rtx 4070", "price_from": "4000", "price_to": "15000",
        "category_id": "22", "offset": "0",
    }
    for name, value in SBAZAR_HEADERS.items():
        assert request.headers[name] == value
    assert pages[0][0].fields["url"].startswith("https://staging.sbazar.cz/inzerat/")


def test_a_sbazar_listing_has_the_fields_the_synchronous_scraper_builds():
    rows = [make_row(id=555, seo_name="555-x", price=0, price_by_agreement=False, topped=True)]
    server = sbazar_server({"results": rows})

    pages, _, _ = walk_pages(server, SbazarSite())

    (listing,) = pages[0]
    assert set(listing.fields) == set(AD_FIELDS)
    assert (listing.marketplace, listing.external_id, listing.topped, listing.price_raw) == ("sbazar", 555, True, "0 Kč")
    assert (listing.fields["price"], listing.fields["price_type"]) == (0, PriceType.FREE)
    assert (listing.email_id, listing.phone_id) == (0, 0)


@pytest.mark.parametrize("status", [404, 500, 503])
def test_a_non_2xx_search_response_raises_instead_of_ending_the_walk(status):
    server = sbazar_server({"results": sbazar_rows(1, SBAZAR_PAGE_SIZE)}, httpx.Response(status, text="error"))

    pages, error, _ = walk_pages(server, SbazarSite())

    assert len(pages) == 1
    assert isinstance(error, httpx.HTTPStatusError) and error.response.status_code == status


def test_a_transport_error_on_search_raises_after_one_attempt():
    server = sbazar_server(httpx.ConnectError("refused"))

    pages, error, _ = walk_pages(server, SbazarSite())

    assert pages == [] and isinstance(error, httpx.ConnectError)
    assert len(server.requests) == 1


def test_a_malformed_sbazar_row_hands_over_the_rows_before_it_and_then_raises():
    rows = sbazar_rows(700, 6)
    del rows[2]["seo_name"]
    server = sbazar_server({"results": rows, "pagination": {"total": 99}})

    pages, error, _ = walk_pages(server, SbazarSite())

    assert [[listing.external_id for listing in page] for page in pages] == [[700, 701]]
    assert isinstance(error, KeyError)


def sbazar_listing(external_id: int = 233341956) -> Listing:
    return Listing("sbazar", external_id, False, "1 Kč", {})


def test_sbazar_detail_returns_the_payload_unpaced_from_the_fixed_base_url():
    server = Server(lambda request: httpx.Response(200, json={"description": "Popis", "id": 233341956}))
    pacer = RecordingPacer()

    detail = run(SbazarSite().detail(server.client(), sbazar_listing(), pacer))

    assert detail == Detail("sbazar", payload={"description": "Popis", "id": 233341956})
    assert pacer.waits == []
    assert str(server.requests[0].url) == f"{SBAZAR_BASE_URL}/api/v1/items/233341956"


@pytest.mark.parametrize("answer", [
    httpx.Response(404, text="gone"),
    httpx.Response(500, text="oops"),
    httpx.ConnectError("refused"),
    httpx.ReadTimeout("stalled"),
    httpx.Response(200, text="<html>not json</html>"),
])
def test_sbazar_detail_swallows_any_request_failure_and_changes_nothing(answer):
    server = Server(lambda request: answer)

    assert run(SbazarSite().detail(server.client(), sbazar_listing(), RecordingPacer())) is NO_DETAIL
    assert len(server.requests) == 1, "no retry, as in the synchronous scraper"


def test_a_json_error_body_on_search_is_a_failure_not_a_block():
    server = sbazar_server(httpx.Response(200, text="<html>not json</html>"))

    _, error, _ = walk_pages(server, SbazarSite())

    assert isinstance(error, ValueError) and not isinstance(error, MarketplaceBlockedError)


# ---------------------------------------------------------------------------
# What each site sends as its User-Agent, read from the requests the transport recorded
# ---------------------------------------------------------------------------

def user_agents(server: Server) -> set[str]:
    return {request.headers["user-agent"] for request in server.requests}


def test_the_hidden_api_is_reached_as_the_android_app_on_every_request():
    """The API is the app's, and the synchronous scraper has always sent the app's agent to it. A
    desktop browser agent there would be a change nothing else in this suite can see."""
    server = Server(lambda request: (
        httpx.Response(200, json=load_fixture("ad_detail.json")) if "ad-detail" in request.url.path
        else api_response(api_items(1, 2), total=2)
    ))
    client = server.client()

    run(collect(BazosApiSite(), client, general_query(), RecordingPacer()))
    run(BazosApiSite().detail(client, api_listing(), RecordingPacer()))

    assert {request.url.path.rsplit("/", 1)[-1] for request in server.requests} == {"ads.php", "ad-detail-2.php"}
    agent = default_user_agent()
    assert agent.startswith("bazos/") and "okhttp/" in agent
    assert user_agents(server) == {agent}


def test_the_api_adapters_agent_is_drawn_once_for_each_adapter_the_way_a_scraper_instance_does():
    with patch.object(sites, "default_user_agent", side_effect=["agent one", "agent two"]):
        first, second = BazosApiSite(), BazosApiSite()
    server = Server(lambda request: api_response([], total=0))

    run(collect(first, server.client(), general_query(), RecordingPacer()))
    run(collect(second, server.client(), general_query(), RecordingPacer()))

    assert [request.headers["user-agent"] for request in server.requests] == ["agent one", "agent two"]


def test_site_for_hands_out_a_fresh_adapter_each_time_so_each_walk_has_its_own_agent():
    assert site_for("bazos_api") is not site_for("bazos_api")


def test_bazos_html_is_reached_with_a_desktop_agent_from_the_filtered_pool():
    server = html_server(html_page(make_product_html(bazos_id=1)))
    client = server.client()
    page = httpx.Response(200, text='<div class="popisdetail">x</div>')

    run(collect(BazosHtmlSite(), client, general_query(), RecordingPacer()))
    detail_server = Server(lambda request: page)
    run(BazosHtmlSite().detail(detail_server.client(), listing_for("https://pc.bazos.cz/inzerat/1/x.php"), RecordingPacer()))

    for agent in user_agents(server) | user_agents(detail_server):
        assert agent in requests_random_user_agent.USER_AGENTS
        assert not any(marker in agent for marker in ("Mobile", "Android", "iPhone", "iPad")) and "httpx" not in agent
        assert agent != default_user_agent()


def test_sbazar_is_reached_with_its_fixed_headers_on_search_and_detail():
    server = sbazar_server({"results": sbazar_rows(1, 1)})
    run(collect(SbazarSite(), server.client(), general_query(), RecordingPacer()))
    detail_server = Server(lambda request: httpx.Response(200, json={"description": "x"}))
    run(SbazarSite().detail(detail_server.client(), sbazar_listing(), RecordingPacer()))

    for request in [*server.requests, *detail_server.requests]:
        assert request.headers["user-agent"] == SBAZAR_HEADERS["User-Agent"]
        assert request.headers["accept"] == "application/json"
