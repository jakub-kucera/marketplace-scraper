"""`QueryRun` parity: the async runner's retry loop writes what `ScrapeRunner._run_query_with_rotation` writes.

The sync runner and the async one are each handed the same stateful responder and the same starting
rows, inside a transaction rolled back afterwards, and compared on what an operator reads: the
`QueryRun` row of every attempt (success, error, exit IP, new ads, whether it ended), the
`QueryResult` the digest is built from, how many times the circuit was rotated, what was posted to
the logging channels, and the rows the query left behind.
"""
import logging
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Callable
from unittest.mock import patch

import pytest
from django.db import transaction

from marketplace.const import MAX_BLACKLIST_RETRIES
from marketplace.models import AdDelivery, Query, QueryRun
from marketplace.scraping.aio.runner import AsyncScrapeRunner
from marketplace.scraping.aio.transport import AsyncClient
from marketplace.scraping.aio.writer import DB, Writer
from marketplace.scraping.runner import ScrapeRunner
from marketplace.tests.aio_support import RecordingPacer, run
from marketplace.tests.test_async_equivalence import (
    SITES,
    FakeSession,
    Item,
    Spec,
    items,
    mock_transport,
)

pytestmark = pytest.mark.django_db

HTML_BLOCK = "<H1>Forbidden</H1>You don't have permission to access this server. IP: 37.114.63.5"
JSON_BLOCK = '{"error_code":"403","message":"You don\'t have permission to access this server. IP: 86.54.28.49"}'
BLOCK_BODY = {"bazos": HTML_BLOCK, "bazos_api": JSON_BLOCK}


def is_listing_request(base: str) -> bool:
    return base.endswith(("/search.php", "/ads.php", "/api/v1/items/search"))


class Flaky:
    """Answers the first `blocks` listing requests with a 403, then whatever the site serves."""

    def __init__(self, site_name: str, inner: Callable, blocks: int):
        self.body, self.inner, self.blocks, self.seen = BLOCK_BODY[site_name], inner, blocks, 0

    def __call__(self, base, params):
        if is_listing_request(base):
            self.seen += 1
            if self.seen <= self.blocks:
                return Spec(403, self.body)
        return self.inner(base, params)


@dataclass
class Observed:
    runs: list[tuple]
    result: tuple
    rotations: int
    logged: list[tuple[str, int]]
    deliveries: int
    new_query: bool
    requests: list = field(default_factory=list)


def describe(query: Query) -> tuple[list[tuple], int, bool]:
    runs = [
        (r.success, r.error, r.exit_ip, r.new_ads_count, r.run_end is not None)
        for r in QueryRun.objects.filter(query=query).order_by("pk")
    ]
    return runs, AdDelivery.objects.filter(query=query).count(), Query.objects.get(pk=query.pk).new_query


def failure_kind(error: str) -> str:
    """`requests` and httpx name their HTTP errors differently; that is the one difference by design."""
    return "request failed" if error.split(":")[0] in {"HTTPError", "HTTPStatusError"} else error


def normalise(observed: Observed) -> Observed:
    observed.runs = [(s, failure_kind(e) if e else e, ip, n, ended) for s, e, ip, n, ended in observed.runs]
    observed.result = tuple(failure_kind(v) if isinstance(v, str) and ":" in v else v for v in observed.result)
    return observed


def run_old(site_name, make_respond, query, rotate: Callable[[], bool]) -> Observed:
    seen: list = []
    rotations = []
    runner = ScrapeRunner.__new__(ScrapeRunner)
    runner.unsafe = False
    runner.discord_loggers = []
    logged: list[tuple[str, int]] = []
    runner.log = lambda message, level=logging.INFO: logged.append((message, level))  # type: ignore[method-assign]

    def rotate_circuit() -> bool:
        rotations.append(1)
        return rotate()

    runner.ip_changer = SimpleNamespace(session=FakeSession(make_respond(), seen), rotate_circuit=rotate_circuit)

    with patch("marketplace.scraping.bazos.bazos_scraper.sleep"), patch("marketplace.scraping.bazos.bazos_api_scraper.sleep"):
        result = runner._run_query_with_rotation(query)

    runs, deliveries, new_query = describe(query)
    return Observed(runs, (result.label, result.new_ads, result.rows_seen, result.error, result.exit_ip),
                    len(rotations), logged, deliveries, new_query, seen)


def run_new(site_name, make_respond, query, rotate: Callable[[], bool], use_tor: bool) -> Observed:
    seen: list = []
    rotations = []
    logged: list[tuple[str, int]] = []
    runner = AsyncScrapeRunner([site_name], pacer=RecordingPacer())

    async def log(message, level=logging.INFO):
        logged.append((message, level))

    runner.log = log  # type: ignore[method-assign]

    async def main():
        db = DB()
        client = AsyncClient(use_tor=use_tor, transport=mock_transport(make_respond(), seen))
        real_rotate = client.rotate

        async def counting_rotate() -> bool:
            rotations.append(1)
            if not await db.run(rotate):  # may touch the database, so on its thread
                return False
            return await real_rotate()

        client.rotate = counting_rotate  # type: ignore[method-assign]
        try:
            async with Writer(db) as writer:
                runner.writer = writer
                loaded = await db.run(lambda: Query.objects.select_related("category__section", "section").get(pk=query.pk))
                return await runner._run_query_with_rotation(loaded, client)
        finally:
            await client.aclose()

    result = run(main())

    runs, deliveries, new_query = describe(query)
    return Observed(runs, (result.label, result.new_ads, result.rows_seen, result.error, result.exit_ip),
                    len(rotations), logged, deliveries, new_query, seen)


def both(site_name: str, make_respond: Callable[[], Callable], *, query_fields=None, rotate: Callable[[], bool] = lambda: True,
         use_tor: bool = True) -> tuple[Observed, Observed]:
    observed = []
    for side in ("old", "new"):
        with transaction.atomic():
            query = Query.objects.create(
                text="parity", marketplace=SITES[site_name].marketplace, location_center="", location_radius=25,
                price_lower=0, price_upper=0, **{"new_query": False, "ignore_first_run": False, **(query_fields or {})},
            )
            if side == "old":
                observed.append(normalise(run_old(site_name, make_respond, query, rotate)))
            else:
                observed.append(normalise(run_new(site_name, make_respond, query, rotate, use_tor)))
            transaction.set_rollback(True)
    old, new = observed
    assert new.runs == old.runs, "QueryRun rows"
    assert new.result == old.result, "QueryResult"
    assert new.rotations == old.rotations, "rotations"
    assert new.logged == old.logged, "what was posted to the logging channels"
    assert (new.deliveries, new.new_query) == (old.deliveries, old.new_query)
    assert new.requests == old.requests, "requests"
    return old, new


def responder(site_name: str, pages: list[list[Item]]):
    return lambda: SITES[site_name].responder(pages)


EVERY_SITE = pytest.mark.parametrize("site_name", ["bazos", "bazos_api", "sbazar"])
BLOCKABLE = pytest.mark.parametrize("site_name", ["bazos", "bazos_api"])


@EVERY_SITE
def test_a_successful_attempt_is_one_successful_query_run_with_its_new_ads(site_name):
    old, new = both(site_name, responder(site_name, [items(1, 9)]))

    assert new.runs == [(True, None, "", 9, True)]
    assert new.result[1:3] == (9, 9) and new.rotations == 0 and new.logged == []


@BLOCKABLE
def test_two_blocks_then_a_success_leave_three_query_runs_two_of_them_naming_the_exit_ip(site_name):
    inner = SITES[site_name].responder([items(1, 6)])
    old, new = both(site_name, lambda: Flaky(site_name, inner, blocks=2))

    assert [r[0] for r in new.runs] == [False, False, True]
    assert {r[1] for r in new.runs[:2]} == {"MarketplaceBlockedError: Marketplace returned 403/429 for the current IP"}
    assert {r[2] for r in new.runs[:2]} == {"37.114.63.5" if site_name == "bazos" else "86.54.28.49"}
    assert new.runs[2] == (True, None, "", 6, True) and new.rotations == 2


@BLOCKABLE
def test_a_query_blocked_on_every_attempt_is_abandoned_after_the_retry_budget(site_name):
    inner = SITES[site_name].responder([items(1, 6)])
    old, new = both(site_name, lambda: Flaky(site_name, inner, blocks=10 * MAX_BLACKLIST_RETRIES))

    assert len(new.runs) == MAX_BLACKLIST_RETRIES and not any(r[0] for r in new.runs)
    assert new.result[3] == f"blacklisted after {MAX_BLACKLIST_RETRIES} attempts"
    assert new.rotations == MAX_BLACKLIST_RETRIES - 1, "no rotation after the last attempt"
    assert (new.logged[-1][0].endswith(f"still blacklisted after {MAX_BLACKLIST_RETRIES} attempts, skipping it this pass"))


@BLOCKABLE
def test_a_transport_with_no_second_egress_abandons_the_query_after_the_first_block(site_name):
    inner = SITES[site_name].responder([items(1, 6)])
    old, new = both(site_name, lambda: Flaky(site_name, inner, blocks=5), rotate=lambda: False, use_tor=False)

    assert len(new.runs) == 1 and new.result[3] == "blacklisted, IP rotation failed"
    assert [message for message, _ in new.logged][0] == "IP rotation FAILED, this transport has only one egress"
    abandoned = new.logged[1][0]
    assert len(new.logged) == 2
    assert abandoned.startswith("Could not rotate onto a fresh circuit, abandoning parity") and abandoned.endswith(" this pass")


@BLOCKABLE
def test_a_rotation_that_raises_abandons_the_query_without_posting_the_one_egress_message(site_name):
    inner = SITES[site_name].responder([items(1, 6)])

    def explode() -> bool:
        raise RuntimeError("tor control port refused")

    old, new = both(site_name, lambda: Flaky(site_name, inner, blocks=5), rotate=explode)

    assert len(new.runs) == 1 and new.result[3] == "blacklisted, IP rotation failed"
    assert len(new.logged) == 1 and new.logged[0][0].startswith("Could not rotate onto a fresh circuit")


def test_a_non_2xx_answer_from_sbazar_is_a_failure_with_no_retry_and_no_rotation():
    pages = [items(1, 3)]
    inner = SITES["sbazar"].responder(pages)

    def fails(base, params):
        return Spec(503, "unavailable") if is_listing_request(base) else inner(base, params)

    old, new = both("sbazar", lambda: fails)

    assert new.runs == [(False, "request failed", "", None, True)] and new.rotations == 0
    assert new.result[3] == "request failed"


def test_an_error_that_is_not_a_request_failure_is_a_failure_with_no_retry_and_its_message():
    rows = items(1, 4)
    inner = SITES["sbazar"].responder([rows])

    def malformed(base, params):
        spec = inner(base, params)
        if is_listing_request(base) and spec.status == 200 and '"results": [{' in spec.text:
            return Spec(200, spec.text.replace('"seo_name"', '"seo_nome"'))
        return spec

    old, new = both("sbazar", lambda: malformed)

    assert len(new.runs) == 1 and new.runs[0][:3] == (False, "KeyError: 'seo_name'", "")
    assert new.result[3] == "KeyError: 'seo_name'" and new.rotations == 0


@BLOCKABLE
def test_a_new_query_that_was_blocked_is_still_a_new_query_when_the_retry_runs(site_name):
    """The sync runner reloads the query so the retry does not take the existing-query path with the
    first-run cap and `ignore_first_run` gone; the async walk leaves it new until it succeeds."""
    inner = SITES[site_name].responder([items(1, 60, topped_every=6)])
    old, new = both(
        site_name, lambda: Flaky(site_name, inner, blocks=1), query_fields={"new_query": True, "ignore_first_run": True},
    )

    assert [r[0] for r in new.runs] == [False, True]
    assert new.new_query is False and new.deliveries == 60


def test_a_retry_runs_on_the_query_as_it_is_in_the_database_not_as_it_was_loaded():
    """Both runners reload the query between attempts, so an edit made in the admin mid-pass is
    what the retry searches for. The requests are compared, so the new text has to reach them."""
    inner = SITES["bazos_api"].responder([items(1, 4)])

    def edit_the_query_while_rotating() -> bool:
        Query.objects.filter(text="parity").update(text="edited in the admin")
        return True

    old, new = both("bazos_api", lambda: Flaky("bazos_api", inner, blocks=1), rotate=edit_the_query_while_rotating)

    searched = [dict(params)["query"] for base, params, _ in new.requests if base.endswith("/ads.php")]
    assert searched == ["parity", "edited in the admin"]
