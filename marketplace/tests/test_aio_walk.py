"""The async walk and its single writer, driven by a scripted site so each decision is visible.

The site adapters are tested on their own in `test_aio_sites.py` and the whole path against the
synchronous one in `test_async_equivalence.py`. Here a `FakeSite` hands the walk exactly the pages a
test wants, so what is under test is the fetcher's stop rules and bookkeeping and the writer's error
policy. Everything runs inside the test's own transaction: `run` uses `async_to_sync`, which keeps
the ORM on the test thread.
"""
import asyncio
import json
from unittest.mock import patch

import httpx
import pytest
from django.db import DatabaseError
from django.utils import timezone

from marketplace import const
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.models import (
    Ad,
    AdDelivery,
    AdStatus,
    EmailPublisher,
    PhonePublisher,
    PostalCode,
    PriceChange,
    PriceType,
    Query,
)
from marketplace.scraping.aio import walk as aio_walk
from marketplace.scraping.aio import writer as aio_writer
from marketplace.scraping.aio.sites import NO_DETAIL, Detail, Listing
from marketplace.scraping.aio.transport import AsyncClient
from marketplace.scraping.aio.walk import walk_query
from marketplace.scraping.aio.writer import (
    DB,
    EnsurePublishers,
    Geocode,
    MarkNotNew,
    PriceSeen,
    StoreNew,
    StoreSuppressed,
    Writer,
    WriteTracker,
)
from marketplace.scraping.walk import FLOOD_SUPPRESSED_REASON
from marketplace.tests.aio_support import RecordingPacer, run

pytestmark = pytest.mark.django_db


def make_listing(external_id: int, *, topped=False, price="1 000 Kč", location="Praha 1, 110 00",
                 marketplace="bazos", email_id=0, phone_id=0, **overrides) -> Listing:
    amount = int("".join(ch for ch in price if ch.isdigit()) or 0)
    fields = {
        "external_id": external_id, "marketplace": marketplace, "name": f"Ad {external_id}", "price_raw": price,
        "price": amount, "price_type": PriceType.EXACT, "url": f"https://pc.bazos.cz/inzerat/{external_id}/x.php",
        "location": location, "publish_date": timezone.now(), "topped": topped, "short_description": "short",
        "publisher_name": "seller", "view_count": 10, **overrides,
    }
    return Listing(marketplace, external_id, topped, price, fields, email_id, phone_id)


class FakeSite:
    """Serves scripted pages; an exception in the list is raised when its turn comes."""

    def __init__(self, pages, *, marketplace="bazos", streak=1, publishers=False, details=None):
        self.marketplace = marketplace
        self.dedup_break_streak = streak
        self.resolves_publishers_on_pages = publishers
        self._pages = list(pages)
        self._details = details or {}
        self.pages_served = 0
        self.detail_calls: list[int] = []
        self.detail_urls: list[str] = []

    async def pages(self, client, query, pacer):
        for page in self._pages:
            if isinstance(page, Exception):
                raise page
            self.pages_served += 1
            yield page

    async def detail(self, client, listing, pacer):
        self.detail_calls.append(listing.external_id)
        self.detail_urls.append(listing.fields["url"])
        result = self._details.get(listing.external_id, NO_DETAIL)
        if isinstance(result, Exception):
            raise result
        return result


ZIP_PAYLOADS = {
    "11000": [{"zip_code": "110 00", "latitude": "50.0835", "longitude": "14.4341", "city": "Praha 1"}],
    "60200": [{"zip_code": "602 00", "latitude": "49.1951", "longitude": "16.6068", "city": "Brno"}],
}


def zip_transport(requests_seen: list[str], outcome=None):
    """A transport that answers `zip.php`; `outcome` replaces the answer (a response or an exception)."""
    def handler(request: httpx.Request) -> httpx.Response:
        code = request.url.params["query"]
        requests_seen.append(code)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            return outcome
        return httpx.Response(200, text=json.dumps(ZIP_PAYLOADS.get(code, [])))
    return httpx.MockTransport(handler)


def do_walk(query: Query, site, *, transport=None, db: DB | None = None):
    async def main():
        client = AsyncClient(use_tor=False, transport=transport or zip_transport([]))
        try:
            async with Writer(db or DB()) as writer:
                return await walk_query(query, site, client, db or DB(), writer, RecordingPacer())
        finally:
            await client.aclose()
    return run(main())


@pytest.fixture
def new_query(query):
    query.new_query = True
    query.ignore_first_run = False
    query.save()
    return query


@pytest.fixture
def existing_query(query):
    query.new_query = False
    query.save()
    return query


def statuses(query):
    return {d.ad.external_id: (d.status, d.filter_reason) for d in AdDelivery.objects.filter(query=query).select_related("ad")}


# ---------------------------------------------------------------------------
# The writer on its own
# ---------------------------------------------------------------------------

def writer_session(commands_factory):
    """Run `commands_factory(writer)` inside a started writer and return the tracker list it returns."""
    async def main():
        async with Writer(DB()) as writer:
            return await commands_factory(writer)
    return run(main())


def test_commands_are_applied_in_order_and_a_barrier_waits_for_all_of_them(query):
    tracker = WriteTracker()

    async def commands(writer):
        for external_id in (11, 12, 13):
            await writer.submit(StoreNew(tracker, query, make_listing(external_id), None, False, None))
        await writer.flush(tracker)

    writer_session(commands)

    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [11, 12, 13]
    assert tracker.created_deliveries == 3


def test_a_database_error_skips_one_command_and_the_next_still_applies(query):
    tracker = WriteTracker()
    real_resolve = aio_writer.resolve_ad
    calls = []

    def flaky(product):
        calls.append(product.external_id)
        if product.external_id == 21:
            raise DatabaseError("value too long for type character varying(120)")
        return real_resolve(product)

    async def commands(writer):
        for external_id in (21, 22):
            await writer.submit(StoreNew(tracker, query, make_listing(external_id), None, False, None))
        await writer.flush(tracker)

    with patch.object(aio_writer, "resolve_ad", flaky):
        writer_session(commands)

    assert calls == [21, 22]
    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [22]
    assert (tracker.skipped, tracker.created_deliveries, tracker.error) == (1, 1, None)


def test_any_other_error_is_recorded_on_that_trackers_query_and_never_kills_the_writer(query):
    failing, healthy = WriteTracker(), WriteTracker()
    real_resolve = aio_writer.resolve_ad

    def explode_on_31(product):
        if product.external_id == 31:
            raise ValueError("not a database problem")
        return real_resolve(product)

    async def commands(writer):
        await writer.submit(StoreNew(failing, query, make_listing(31), None, False, None))
        await writer.submit(StoreNew(failing, query, make_listing(32), None, False, None))
        await writer.submit(StoreNew(healthy, query, make_listing(33), None, False, None))
        await writer.flush(failing)
        await writer.submit(StoreNew(healthy, query, make_listing(34), None, False, None))
        await writer.flush(healthy)

    with patch.object(aio_writer, "resolve_ad", explode_on_31):
        writer_session(commands)

    assert isinstance(failing.error, ValueError)
    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [33, 34], "32 belongs to the failed query"
    assert healthy.error is None and healthy.created_deliveries == 2


def test_a_full_queue_makes_a_fetcher_wait():
    class Gate(DB):
        def __init__(self):
            self.release = asyncio.Event()
            self.started = 0

        async def run(self, fn, *args):
            self.started += 1
            await self.release.wait()

    async def main():
        gate = Gate()
        tracker = WriteTracker()
        async with Writer(gate, maxsize=2) as writer:
            commands = [PriceSeen(tracker, make_listing(i)) for i in range(5)]
            await writer.submit(commands[0])  # taken by the consumer, which then blocks in `run`
            while gate.started == 0:
                await asyncio.sleep(0)
            await writer.submit(commands[1])
            await writer.submit(commands[2])  # the queue now holds two
            blocked = asyncio.ensure_future(writer.submit(commands[3]))
            await asyncio.sleep(0.02)
            was_waiting = not blocked.done()
            gate.release.set()
            await blocked
            await writer.flush(tracker)
        return was_waiting

    assert run(main()) is True


def test_the_queue_bound_is_the_constant_unless_one_is_given():
    assert Writer(DB())._queue.maxsize == const.WRITE_QUEUE_MAXSIZE == 200
    with patch.object(const, "WRITE_QUEUE_MAXSIZE", 7):
        assert Writer(DB())._queue.maxsize == 7
    assert Writer(DB(), maxsize=3)._queue.maxsize == 3


def test_a_detail_is_applied_to_the_stored_row_a_listing_resolves_to_and_saved(query, make_ad):
    stored = make_ad(query, 41)
    stored.price_raw, stored.price, stored.name = "9 000 Kč", 9000, "Stored name"
    stored.save()
    tracker = WriteTracker()
    payload = {"description": "From the API", "price_type": "EXACT", "price": "8500", "email_id": "71", "phone_id": "0"}

    async def commands(writer):
        listing = make_listing(41, price="9 500 Kč", name="A name seen today")
        await writer.submit(StoreNew(tracker, query, listing, Detail("api", payload=payload), False, None))
        await writer.flush(tracker)

    writer_session(commands)

    stored.refresh_from_db()
    assert (stored.full_description, stored.price, stored.price_type) == ("From the API", 8500, PriceType.EXACT)
    assert stored.email_publisher.bazos_id == 71 and stored.phone_publisher is None
    assert (stored.name, stored.price_raw) == ("Stored name", "9 000 Kč"), "only the detail's fields change"
    assert tracker.created_deliveries == 1


@pytest.mark.parametrize(("detail", "expected"), [
    (Detail("html", description="Text from the page"), "Text from the page"),
    (Detail("sbazar", payload={"description": "x" * 500}), "x" * 500),
    (NO_DETAIL, None),
])
def test_each_kind_of_detail_sets_the_description_it_carries(query, detail, expected):
    tracker = WriteTracker()

    async def commands(writer):
        await writer.submit(StoreNew(tracker, query, make_listing(42), detail, False, None))
        await writer.flush(tracker)

    writer_session(commands)

    ad = Ad.objects.get(external_id=42)
    assert ad.full_description == expected
    if detail.kind == "sbazar":
        assert ad.short_description == "x" * 300


def test_a_detail_is_not_applied_over_a_description_another_query_stored_meanwhile(query, make_ad):
    stored = make_ad(query, 43)
    stored.full_description = "Already there"
    stored.save()
    tracker = WriteTracker()

    async def commands(writer):
        await writer.submit(StoreNew(tracker, query, make_listing(43), Detail("html", description="Late"), False, None))
        await writer.flush(tracker)

    writer_session(commands)

    stored.refresh_from_db()
    assert stored.full_description == "Already there"
    assert AdDelivery.objects.filter(ad=stored, query=query).exists()


def test_a_listing_with_publisher_ids_gets_publisher_rows_and_the_ad_links_them(query):
    tracker = WriteTracker()

    async def commands(writer):
        await writer.submit(EnsurePublishers(tracker, [(81, 91), (0, 92), (83, 0), (81, 91)]))
        await writer.submit(StoreNew(tracker, query, make_listing(44, email_id=81, phone_id=91), None, False, None))
        await writer.flush(tracker)

    writer_session(commands)

    assert sorted(EmailPublisher.objects.values_list("bazos_id", flat=True)) == [81, 83]
    assert sorted(PhonePublisher.objects.values_list("bazos_id", flat=True)) == [91, 92]
    ad = Ad.objects.get(external_id=44)
    assert (ad.email_publisher.bazos_id, ad.phone_publisher.bazos_id) == (81, 91)


def test_a_geocode_is_stored_only_when_this_command_created_the_ad(query, make_ad):
    existing = make_ad(query, 45)
    existing.save()
    tracker = WriteTracker()
    praha, brno = Geocode("11000", 50.08, 14.43, "Praha 1"), Geocode("60200", 49.19, 16.6, "Brno")

    async def commands(writer):
        await writer.submit(StoreNew(tracker, query, make_listing(45), None, False, praha))
        await writer.submit(StoreNew(tracker, query, make_listing(46), None, False, brno))
        await writer.flush(tracker)

    writer_session(commands)

    assert list(PostalCode.objects.values_list("code", "city")) == [("60200", "Brno")]


def test_a_price_seen_is_compared_again_against_the_stored_row(query, make_ad, make_delivery):
    stored = make_ad(query, 47)
    stored.price_raw, stored.price = "1 000 Kč", 1000
    stored.save()
    make_delivery(stored, query, status=AdStatus.SENT)
    tracker = WriteTracker()

    async def commands(writer):
        await writer.submit(PriceSeen(tracker, make_listing(47, price="1 000 Kč")))
        await writer.submit(PriceSeen(tracker, make_listing(47, price="750 Kč")))
        await writer.submit(PriceSeen(tracker, make_listing(48, price="1 Kč")))
        await writer.flush(tracker)

    writer_session(commands)

    change = PriceChange.objects.get()
    assert (change.old_price, change.new_price, change.old_price_amount, change.new_price_amount) == ("1 000 Kč", "750 Kč", 1000, 750)
    assert AdDelivery.objects.get(ad=stored).status == AdStatus.PRICE_CHANGED
    assert tracker.error is None


def test_mark_not_new_changes_nothing_but_the_flag(new_query):
    tracker = WriteTracker()
    before = Query.objects.values().get(pk=new_query.pk)

    async def commands(writer):
        await writer.submit(MarkNotNew(tracker, new_query))
        await writer.flush(tracker)

    writer_session(commands)

    after = Query.objects.values().get(pk=new_query.pk)
    assert before["new_query"] is True and after["new_query"] is False
    assert {k: v for k, v in before.items() if k != "new_query"} == {k: v for k, v in after.items() if k != "new_query"}


def test_a_suppressed_store_writes_a_suppressed_delivery_with_no_reason(query):
    tracker = WriteTracker()

    async def commands(writer):
        await writer.submit(StoreSuppressed(tracker, query, make_listing(49), None))
        await writer.flush(tracker)

    writer_session(commands)

    assert statuses(query) == {49: (AdStatus.SUPPRESSED, None)}
    assert tracker.created_deliveries == 0


# ---------------------------------------------------------------------------
# A new query: the first-run cap, the flood cap, ignore_first_run
# ---------------------------------------------------------------------------

def test_a_new_query_stops_before_the_capth_non_topped_ad_and_is_marked_not_new(new_query):
    page_one = [make_listing(1), make_listing(2, topped=True), make_listing(3), make_listing(4, topped=True)]
    page_two = [make_listing(5), make_listing(6), make_listing(7)]
    site = FakeSite([page_one, page_two])

    with patch.object(aio_walk, "NEW_PRODUCT_LOAD_MAX", 4):
        outcome = do_walk(new_query, site)

    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [1, 2, 3, 4, 5]
    assert (outcome.rows_seen, outcome.new_ads, outcome.emitted_new) == (6, 5, 5)
    assert new_query.new_query is False
    assert Query.objects.get(pk=new_query.pk).new_query is False


def test_the_flood_cap_suppresses_the_rest_records_the_reason_and_skips_their_detail_fetch(new_query):
    new_query.load_full_description = True
    new_query.save()
    listings = [make_listing(i) for i in range(1, 8)]
    site = FakeSite([listings], details={i: Detail("html", description=f"Text {i}") for i in range(1, 8)})

    with patch.object(aio_walk, "MAX_NEW_ADS_NOTIFIED_PER_PASS", 3):
        outcome = do_walk(new_query, site)

    result = statuses(new_query)
    assert [result[i] for i in (1, 2, 3)] == [(AdStatus.PENDING, "")] * 3
    assert [result[i] for i in (4, 5, 6, 7)] == [(AdStatus.SUPPRESSED, FLOOD_SUPPRESSED_REASON)] * 4
    assert site.detail_calls == [1, 2, 3]
    assert (outcome.new_ads, outcome.emitted_new, outcome.flood_suppressed) == (7, 7, 4)
    assert Ad.objects.get(external_id=2).full_description == "Text 2"
    assert Ad.objects.get(external_id=5).full_description is None


def test_a_suppressed_first_run_stores_everything_notifies_nobody_and_counts_nothing(new_query):
    new_query.ignore_first_run = True
    new_query.load_full_description = True
    new_query.save()
    listings = [make_listing(i, topped=(i % 3 == 0), location="Brno, 602 00") for i in range(1, 9)]
    site = FakeSite([listings[:5], listings[5:]], details={i: Detail("html", description="x") for i in range(1, 9)})
    zip_requests: list[str] = []

    with patch.object(aio_walk, "NEW_PRODUCT_LOAD_MAX", 3):
        outcome = do_walk(new_query, site, transport=zip_transport(zip_requests))

    assert {v for v in statuses(new_query).values()} == {(AdStatus.SUPPRESSED, None)}
    assert len(statuses(new_query)) == 8, "the cap bounds notifications, so a suppressed run walks it all"
    assert (outcome.rows_seen, outcome.new_ads, outcome.emitted_new) == (8, 0, 0)
    assert site.detail_calls == [], "no detail fetch for a delivery nobody will read"
    assert zip_requests == ["60200"], "the ads are new, so the code is geocoded once"
    assert PostalCode.objects.filter(code="60200", city="Brno").exists()
    assert Query.objects.get(pk=new_query.pk).new_query is False


def test_an_interrupted_first_run_replayed_does_not_count_or_cap_what_it_already_has(new_query, make_ad, make_delivery):
    first = make_ad(new_query, 1)
    first.save()
    make_delivery(first, new_query)
    site = FakeSite([[make_listing(1), make_listing(2), make_listing(3)]])

    outcome = do_walk(new_query, site)

    assert sorted(statuses(new_query)) == [1, 2, 3]
    assert (outcome.new_ads, outcome.emitted_new) == (2, 2), "the replayed ad already had its delivery"


def test_the_same_ad_twice_in_a_new_query_is_stored_once_and_counted_once(new_query):
    site = FakeSite([[make_listing(1, price="5 000 Kč"), make_listing(2), make_listing(1, price="4 000 Kč")]])

    outcome = do_walk(new_query, site)

    assert (outcome.rows_seen, outcome.new_ads, outcome.emitted_new) == (3, 2, 2)
    assert Ad.objects.get(external_id=1).price_raw == "5 000 Kč"
    assert not PriceChange.objects.exists(), "a new query never looks for price changes"


def test_a_failed_fetch_after_some_pages_leaves_what_was_written_and_leaves_the_query_new(new_query):
    site = FakeSite([[make_listing(1), make_listing(2)], MarketplaceBlockedError(exit_ip="1.2.3.4")])

    with pytest.raises(MarketplaceBlockedError) as excinfo:
        do_walk(new_query, site)

    assert excinfo.value.exit_ip == "1.2.3.4"
    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [1, 2], "written before the walk failed"
    assert Query.objects.get(pk=new_query.pk).new_query is True
    assert new_query.new_query is True


def test_a_blocked_detail_fetch_fails_the_walk_after_the_earlier_rows_are_written(new_query):
    new_query.load_full_description = True
    new_query.save()
    site = FakeSite([[make_listing(1), make_listing(2), make_listing(3)]],
                    details={2: MarketplaceBlockedError(exit_ip="9.9.9.9")})

    with pytest.raises(MarketplaceBlockedError):
        do_walk(new_query, site)

    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [1]
    assert Query.objects.get(pk=new_query.pk).new_query is True


def test_a_write_that_fails_for_a_reason_other_than_the_database_fails_the_walk_after_the_barrier(new_query):
    real_resolve = aio_writer.resolve_ad

    def explode_on_2(product):
        if product.external_id == 2:
            raise ValueError("not a database problem")
        return real_resolve(product)

    site = FakeSite([[make_listing(1), make_listing(2), make_listing(3)]])

    with patch.object(aio_writer, "resolve_ad", explode_on_2), pytest.raises(ValueError, match="not a database"):
        do_walk(new_query, site)

    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [1]
    assert Query.objects.get(pk=new_query.pk).new_query is True


def test_a_database_error_on_one_listing_costs_that_listing_only(new_query):
    real_resolve = aio_writer.resolve_ad

    def explode_on_2(product):
        if product.external_id == 2:
            raise DatabaseError("boom")
        return real_resolve(product)

    site = FakeSite([[make_listing(1), make_listing(2), make_listing(3)]])

    with patch.object(aio_writer, "resolve_ad", explode_on_2):
        outcome = do_walk(new_query, site)

    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [1, 3]
    assert outcome.new_ads == 2 and outcome.emitted_new == 3, "the fetcher cannot know a write was skipped"


# ---------------------------------------------------------------------------
# An existing query: the dedup streak, price changes, the same ad twice
# ---------------------------------------------------------------------------

def known_ads(query, make_ad, make_delivery, ids, price="1 000 Kč"):
    for external_id in ids:
        ad = make_ad(query, external_id)
        ad.price_raw = price
        ad.save()
        make_delivery(ad, query)


def test_the_walk_stops_after_a_streak_of_known_ads_even_across_pages(existing_query, make_ad, make_delivery):
    known_ads(existing_query, make_ad, make_delivery, [1, 2, 3, 4, 5, 6])
    page_one = [make_listing(1), make_listing(2), make_listing(90), make_listing(3)]
    page_two = [make_listing(4), make_listing(5), make_listing(6), make_listing(91)]
    page_three = [make_listing(92)]
    site = FakeSite([page_one, page_two, page_three], streak=3)

    outcome = do_walk(existing_query, site)

    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [1, 2, 3, 4, 5, 6, 90]
    assert (outcome.rows_seen, outcome.new_ads) == (6, 1), "3, 4 and 5 are the third known ad since 90 reset the count"
    assert site.pages_served == 2, "the third page is never asked for"


def test_known_topped_ads_neither_stop_the_walk_nor_count(existing_query, make_ad, make_delivery):
    known_ads(existing_query, make_ad, make_delivery, [1, 2, 3])
    site = FakeSite([[make_listing(1, topped=True), make_listing(2, topped=True), make_listing(80),
                      make_listing(3), make_listing(81)]], streak=1)

    outcome = do_walk(existing_query, site)

    assert sorted(Ad.objects.values_list("external_id", flat=True)) == [1, 2, 3, 80]
    assert outcome.rows_seen == 4


def test_a_known_ad_with_a_new_price_is_recorded_and_still_counts_toward_the_streak(existing_query, make_ad, make_delivery):
    known_ads(existing_query, make_ad, make_delivery, [1, 2])
    site = FakeSite([[make_listing(1, price="700 Kč"), make_listing(2, price="1 000 Kč"), make_listing(77)]], streak=2)

    outcome = do_walk(existing_query, site)

    change = PriceChange.objects.get()
    assert (change.ad.external_id, change.old_price, change.new_price) == (1, "1 000 Kč", "700 Kč")
    assert Ad.objects.get(external_id=1).price_raw == "700 Kč"
    assert AdDelivery.objects.get(ad__external_id=1).status == AdStatus.PRICE_CHANGED
    assert AdDelivery.objects.get(ad__external_id=2).status == AdStatus.PENDING
    assert not Ad.objects.filter(external_id=77).exists()
    assert outcome.new_ads == 0


def test_the_same_ad_twice_in_an_existing_walk_is_known_the_second_time(existing_query):
    site = FakeSite([[make_listing(1, price="5 000 Kč"), make_listing(2), make_listing(1, price="4 000 Kč"),
                      make_listing(2), make_listing(3)]], streak=2)

    outcome = do_walk(existing_query, site)

    assert (outcome.rows_seen, outcome.new_ads, outcome.emitted_new) == (4, 2, 2)
    assert sorted(statuses(existing_query)) == [1, 2]
    change = PriceChange.objects.get()
    assert (change.ad.external_id, change.old_price, change.new_price) == (1, "5 000 Kč", "4 000 Kč")
    assert not Ad.objects.filter(external_id=3).exists(), "the two repeats were two known ads in a row"


def test_a_repeat_with_the_price_it_already_has_writes_no_price_change(existing_query):
    site = FakeSite([[make_listing(1, price="5 000 Kč"), make_listing(2, topped=True), make_listing(1, price="5 000 Kč", topped=True)]],
                    streak=9)

    do_walk(existing_query, site)

    assert not PriceChange.objects.exists()


def test_two_repeats_each_compare_against_the_price_the_previous_one_left(existing_query):
    page = [make_listing(1, price="5 000 Kč", topped=True), make_listing(1, price="4 000 Kč", topped=True),
            make_listing(1, price="4 000 Kč", topped=True), make_listing(1, price="3 500 Kč", topped=True)]

    do_walk(existing_query, FakeSite([page], streak=9))

    assert [(c.old_price, c.new_price) for c in PriceChange.objects.order_by("pk")] == [
        ("5 000 Kč", "4 000 Kč"), ("4 000 Kč", "3 500 Kč"),
    ]


def test_the_fetcher_queues_a_price_change_only_when_the_price_differs_from_what_it_already_queued(existing_query):
    """The writer would catch the redundant ones too, so what is pinned here is the queue traffic."""
    page = [make_listing(1, price="5 000 Kč", topped=True), make_listing(1, price="4 000 Kč", topped=True),
            make_listing(1, price="4 000 Kč", topped=True), make_listing(1, price="4 000 Kč", topped=True),
            make_listing(1, price="3 500 Kč", topped=True), make_listing(1, price="3 500 Kč", topped=True)]
    submitted = []
    real_submit = Writer.submit

    async def recording_submit(self, command):
        submitted.append(command)
        await real_submit(self, command)

    with patch.object(Writer, "submit", recording_submit):
        do_walk(existing_query, FakeSite([page], streak=9))

    assert [type(c).__name__ for c in submitted] == ["StoreNew", "PriceSeen", "PriceSeen", "Barrier"]
    assert [c.listing.price_raw for c in submitted if isinstance(c, PriceSeen)] == ["4 000 Kč", "3 500 Kč"]


def test_a_repeat_of_an_ad_another_query_stored_compares_with_the_stored_price(existing_query, make_ad):
    other = make_ad(existing_query, 1)
    other.price_raw = "9 000 Kč"
    other.save()
    site = FakeSite([[make_listing(1, price="8 000 Kč"), make_listing(1, price="8 000 Kč")]], streak=9)

    do_walk(existing_query, site)

    change = PriceChange.objects.get()
    assert (change.old_price, change.new_price) == ("9 000 Kč", "8 000 Kč")
    assert Ad.objects.get(external_id=1).price_raw == "8 000 Kč"


def test_an_existing_walk_does_not_mark_anything_not_new(existing_query):
    do_walk(existing_query, FakeSite([[make_listing(1)]]))

    assert not Query.objects.filter(pk=existing_query.pk, new_query=True).exists()


# ---------------------------------------------------------------------------
# Detail fetches
# ---------------------------------------------------------------------------

def test_a_detail_is_fetched_only_for_a_query_that_asks_and_an_ad_with_no_description(existing_query, make_ad):
    existing_query.load_full_description = True
    existing_query.save()
    described = make_ad(existing_query, 2)
    described.full_description = "has one"
    described.save()
    bare = make_ad(existing_query, 3)
    bare.price_raw, bare.price = "2 000 Kč", 2000
    bare.save()
    site = FakeSite([[make_listing(1), make_listing(2), make_listing(3, price="9 999 Kč")]], streak=9,
                    details={n: Detail("html", description=f"Text {n}") for n in (1, 2, 3)})

    do_walk(existing_query, site)

    assert site.detail_calls == [1, 3]
    assert Ad.objects.get(external_id=1).full_description == "Text 1"
    assert Ad.objects.get(external_id=2).full_description == "has one"
    bare.refresh_from_db()
    assert (bare.full_description, bare.price_raw) == ("Text 3", "2 000 Kč"), "applied to the stored row, which keeps its price"
    assert AdDelivery.objects.filter(ad=bare, query=existing_query).exists()


def test_a_detail_is_fetched_from_the_url_the_ad_is_stored_with_not_the_one_this_page_gave(existing_query, make_ad):
    """The synchronous walk fetches the resolved row's own URL, and the same ad can be linked under
    another host by another page (`pc.bazos.cz` and `bazos.cz`), which Tor routes differently."""
    existing_query.load_full_description = True
    existing_query.save()
    stored = make_ad(existing_query, 9)
    stored.url = "https://pc.bazos.cz/inzerat/9/old-slug.php"
    stored.save()
    site = FakeSite([[make_listing(9, url="https://bazos.cz/inzerat/9/new-slug.php"),
                      make_listing(10, url="https://bazos.cz/inzerat/10/x.php"),
                      make_listing(10, url="https://elektro.bazos.cz/inzerat/10/y.php")]],
                    streak=9, details={9: NO_DETAIL, 10: NO_DETAIL})

    do_walk(existing_query, site)

    assert site.detail_urls == [
        "https://pc.bazos.cz/inzerat/9/old-slug.php",
        "https://bazos.cz/inzerat/10/x.php",
    ], "a new ad is fetched from its own URL, and its repeat is known, so not fetched at all"


def test_a_query_that_does_not_ask_never_fetches_a_detail(existing_query):
    site = FakeSite([[make_listing(1), make_listing(2)]], streak=9, details={1: Detail("html", description="x")})

    do_walk(existing_query, site)

    assert site.detail_calls == []


def test_a_second_listing_of_an_ad_is_not_fetched_again_once_the_first_left_it_described(new_query):
    new_query.load_full_description = True
    new_query.save()
    site = FakeSite([[make_listing(1), make_listing(1), make_listing(2), make_listing(2)]],
                    details={1: Detail("html", description="Text"), 2: NO_DETAIL})

    do_walk(new_query, site)

    assert site.detail_calls == [1, 2, 2], "ad 2 was still undescribed the second time"


# ---------------------------------------------------------------------------
# Publishers and geocoding
# ---------------------------------------------------------------------------

def test_a_site_that_parses_publishers_on_pages_gets_every_listing_of_a_page_resolved_even_past_a_stop(existing_query, make_ad, make_delivery):
    known_ads(existing_query, make_ad, make_delivery, [1])
    page = [make_listing(1, email_id=11, phone_id=21), make_listing(2, email_id=12, phone_id=22), make_listing(3, email_id=13, phone_id=0)]
    site = FakeSite([page], publishers=True)

    do_walk(existing_query, site)

    assert not Ad.objects.filter(external_id__in=[2, 3]).exists(), "the walk stopped at the first known ad"
    assert sorted(EmailPublisher.objects.values_list("bazos_id", flat=True)) == [11, 12, 13]
    assert sorted(PhonePublisher.objects.values_list("bazos_id", flat=True)) == [21, 22]


def test_a_site_that_does_not_parse_publishers_on_pages_resolves_none_for_the_listings_it_never_stores(existing_query, make_ad, make_delivery):
    known_ads(existing_query, make_ad, make_delivery, [1])
    page = [make_listing(1, email_id=11, phone_id=21), make_listing(2, email_id=12, phone_id=22)]

    do_walk(existing_query, FakeSite([page], publishers=False))

    assert not EmailPublisher.objects.exists() and not PhonePublisher.objects.exists()


def test_a_postal_code_is_fetched_once_for_the_ads_that_are_new_and_not_for_the_ones_that_are_not(existing_query, make_ad, make_delivery):
    already = make_ad(existing_query, 5)
    already.location = "Brno, 602 00"
    already.save()
    PostalCode.objects.create(code="12000", city="Praha 2", latitude=50.07, longitude=14.43)
    page_one = [make_listing(1), make_listing(2, location="Brno, 602 00"), make_listing(3), make_listing(4, location="Praha 2, 120 00")]
    page_two = [make_listing(5, location="Brno, 602 00"), make_listing(6, location="Ostrava"), make_listing(7, location="Brno, 602 00")]
    requests_seen: list[str] = []

    do_walk(existing_query, FakeSite([page_one, page_two], streak=99), transport=zip_transport(requests_seen))

    assert sorted(requests_seen) == ["11000", "60200"]
    assert sorted(PostalCode.objects.values_list("code", flat=True)) == ["11000", "12000", "60200"]


@pytest.mark.parametrize("outcome", [
    httpx.Response(403, text="<H1>Forbidden</H1> IP: 1.2.3.4"),
    httpx.Response(500, text="oops"),
    httpx.Response(200, text="<html>not json</html>"),
    httpx.Response(200, text='[{"zip_code": "999 99", "latitude": "1", "longitude": "2"}]'),
    httpx.ConnectError("refused"),
    httpx.ReadTimeout("stalled"),
])
def test_a_geocode_that_fails_for_any_reason_is_silent_and_is_tried_again_by_the_next_new_ad(existing_query, outcome):
    requests_seen: list[str] = []
    site = FakeSite([[make_listing(1), make_listing(2), make_listing(3)]], streak=9)

    result = do_walk(existing_query, site, transport=zip_transport(requests_seen, outcome))

    assert result.new_ads == 3, "the walk and the ads are unaffected"
    assert not PostalCode.objects.exists()
    assert requests_seen == ["11000"] * 3, "a failure is not cached, as in the synchronous scraper"


# ---------------------------------------------------------------------------
# Two queries of one site
# ---------------------------------------------------------------------------

class SlowDB(DB):
    """Every command takes a moment, so a walk that did not wait for its writes would show it."""

    async def run(self, fn, *args):
        await asyncio.sleep(0.01)
        return await super().run(fn, *args)


def test_the_second_query_sees_the_ad_the_first_one_just_stored_as_existing_not_new(existing_query):
    other = Query.objects.create(
        text="another", marketplace=existing_query.marketplace, location_center="", location_radius=25,
        price_lower=0, price_upper=0, new_query=False, load_full_description=True,
    )
    existing_query.load_full_description = True
    existing_query.save()
    shared = make_listing(1, location="Brno, 602 00")
    first = FakeSite([[shared, make_listing(2, location="Brno, 602 00")]], streak=9, details={1: Detail("html", description="Text")})
    second = FakeSite([[shared, make_listing(3, location="Brno, 602 00")]], streak=9, details={1: Detail("html", description="Late"),
                                                                                              3: NO_DETAIL})
    requests_seen: list[str] = []
    db = SlowDB()

    async def main():
        client = AsyncClient(use_tor=False, transport=zip_transport(requests_seen))
        async with Writer(db) as writer:
            await walk_query(existing_query, first, client, db, writer, RecordingPacer())
            # No wait between the two: the barrier at the end of the first walk is the only thing
            # making its rows visible to the second one's page lookup.
            await walk_query(other, second, client, db, writer, RecordingPacer())
        await client.aclose()

    run(main())

    assert requests_seen == ["60200"], "the second query did not geocode an ad the first had just created"
    assert second.detail_calls == [3], "nor refetch the description the first one stored"
    assert Ad.objects.filter(external_id=1).count() == 1 and Ad.objects.get(external_id=1).full_description == "Text"
    assert sorted(AdDelivery.objects.filter(query=other).values_list("ad__external_id", flat=True)) == [1, 3]
    assert sorted(AdDelivery.objects.filter(query=existing_query).values_list("ad__external_id", flat=True)) == [1, 2]


def test_a_walk_returns_only_once_every_write_is_applied_even_when_the_writer_is_slow(existing_query):
    site = FakeSite([[make_listing(i) for i in range(1, 9)]], streak=99)

    outcome = do_walk(existing_query, site, db=SlowDB())

    assert Ad.objects.count() == 8 and outcome.new_ads == 8
