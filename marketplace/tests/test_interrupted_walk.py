"""A walk that fails partway must not hide the ads below it from the next one.

An existing query stops at the first ad it already knows, on the grounds that everything below is
older and was read before. The ads an interrupted walk stored before it failed break that: they are
known, and nothing below them was ever read.
"""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from marketplace.const import INTERRUPTED_WALK_GIVE_UP, MAX_BLACKLIST_RETRIES, MAX_NEW_ADS_NOTIFIED_PER_PASS
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.models import AdDelivery, AdStatus, Query, QueryRun
from marketplace.scraping.bazos.bazos_scraper import BazosScraper
from marketplace.scraping.query_runner import QueryRunner
from marketplace.tests.test_runner_blacklist import make_runner, run_one_pass

pytestmark = pytest.mark.django_db

OLD, OLDER = 101, 100


@pytest.fixture
def listing(query, category, make_ad, make_delivery):
    """The site, newest first: four new ads over two pages, then two a completed run stored."""
    other = Query.objects.create(text="other", category=category, location_center="", location_radius=25,
                                 price_lower=0, price_upper=0, enabled=False)
    hour_ago = timezone.now() - timedelta(hours=1)
    for bazos_id in (OLDER, OLD):
        ad = make_ad(query, bazos_id=bazos_id)
        ad.save()
        delivery = make_delivery(ad, query)
        AdDelivery.objects.filter(pk=delivery.pk).update(created=hour_ago - 3 * INTERRUPTED_WALK_GIVE_UP)
    QueryRun.objects.create(query=query, run_start=hour_ago - timedelta(minutes=1), run_end=hour_ago, new_ads_count=2)
    # Another query's later run says nothing about this one.
    later = timezone.now() + timedelta(hours=1)
    QueryRun.objects.create(query=other, run_start=later, run_end=later, new_ads_count=0)
    return Site(lambda bazos_id: make_ad(query, bazos_id=bazos_id))


class Site:
    def __init__(self, build):
        self.build = build
        self.failures: list[Exception] = []  # one per walk, raised between the two pages
        self.read: list[int] = []

    def run_query(self, _scraper, _query):
        self.read = []
        failure = self.failures.pop(0) if self.failures else None
        for page in ((205, 204), (203, 202, OLD, OLDER)):
            for bazos_id in page:
                self.read.append(bazos_id)
                yield self.build(bazos_id)
            if failure is not None:
                raise failure


def scrape_pass(site):
    with patch.object(BazosScraper, "run_query", autospec=True, side_effect=site.run_query):
        run_one_pass(make_runner())


def stored(query):
    return sorted(AdDelivery.objects.filter(query=query).values_list("ad__external_id", flat=True), reverse=True)


EVERYTHING = [205, 204, 203, 202, OLD, OLDER]


def test_the_retry_after_a_block_reads_past_what_the_blocked_attempt_stored(query, listing):
    listing.failures = [MarketplaceBlockedError()]

    scrape_pass(listing)

    assert stored(query) == EVERYTHING
    assert listing.read == [205, 204, 203, 202, OLD], "and still stops at the first ad from before"


@pytest.mark.parametrize("failures", [
    [MarketplaceBlockedError()] * MAX_BLACKLIST_RETRIES,
    [ConnectionError("the detail fetch died")],
], ids=["every attempt blocked", "a failure that is not retried"])
def test_the_next_pass_recovers_what_a_failed_one_never_reached(query, listing, failures):
    listing.failures = list(failures)
    scrape_pass(listing)
    assert stored(query) == [205, 204, OLD, OLDER]

    scrape_pass(listing)

    assert stored(query) == EVERYTHING


@pytest.mark.parametrize("run_end", [None, timezone.now], ids=["killed", "interrupted"])
def test_a_process_stopped_mid_walk_is_not_taken_for_a_completed_run(query, listing, run_end):
    """`success` defaults to True and the row is saved at the start. An interrupt even sets `run_end`,
    so only `new_ads_count` tells."""
    listing.failures = [ConnectionError("killed")]
    scrape_pass(listing)
    QueryRun.objects.filter(success=False).update(success=True, error=None, run_end=run_end and run_end())

    scrape_pass(listing)

    assert stored(query) == EVERYTHING


def test_a_completed_walk_is_not_repeated(query, listing):
    scrape_pass(listing)
    scrape_pass(listing)

    assert listing.read == [205]


def test_a_query_with_no_completed_run_on_record_stops_at_the_first_known_ad(query, listing):
    """Run history is pruned. Reading on without it could walk the whole catalogue every pass."""
    QueryRun.objects.all().delete()
    with patch.object(BazosScraper, "run_query", autospec=True, side_effect=listing.run_query):
        QueryRunner(query, None).run_existing_query()
        QueryRunner(query, None).run_existing_query()

    assert listing.read == [205]


def test_the_notification_cap_holds_across_the_attempts_of_one_pass(query, make_ad, listing):
    ads = range(1000, 940, -1)

    def blocked_ten_rows_deeper_each_time(_scraper, _query):
        listing.read = []
        depth = 10 * next(attempt)
        for bazos_id in ads:
            if len(listing.read) == depth:
                raise MarketplaceBlockedError()
            listing.read.append(bazos_id)
            yield make_ad(query, bazos_id=bazos_id)

    attempt = iter(range(1, MAX_BLACKLIST_RETRIES + 1))
    with patch.object(BazosScraper, "run_query", autospec=True, side_effect=blocked_ten_rows_deeper_each_time):
        run_one_pass(make_runner())

    new = AdDelivery.objects.filter(query=query, ad__external_id__in=ads)
    assert new.count() == 60
    assert new.exclude(status=AdStatus.SUPPRESSED).count() == MAX_NEW_ADS_NOTIFIED_PER_PASS


def test_a_walk_that_keeps_failing_gives_up_on_what_is_below(query, listing):
    """One listing the parser cannot read would otherwise fail the query until it is taken down."""
    listing.failures = [AttributeError("a row nobody can parse")] * 3
    scrape_pass(listing)
    scrape_pass(listing)
    assert listing.read == [205, 204]
    assert not QueryRun.objects.filter(query=query).latest("pk").success

    stored_then = AdDelivery.objects.filter(query=query, ad__external_id__in=(205, 204))
    stored_then.update(created=timezone.now() - INTERRUPTED_WALK_GIVE_UP - timedelta(minutes=1))
    QueryRun.objects.filter(new_ads_count=2).update(run_end=timezone.now() - 2 * INTERRUPTED_WALK_GIVE_UP)
    scrape_pass(listing)

    assert listing.read == [205]
    assert QueryRun.objects.filter(query=query).latest("pk").success


def test_where_old_ads_surface_among_new_ones_the_retry_still_gets_as_deep(query, listing, make_ad, make_delivery):
    """Sbazar's order. A new ad resets the count of known ones, and must on the retry as well."""
    hour_ago = timezone.now() - timedelta(hours=2)
    for bazos_id in range(1, 9):
        ad = make_ad(query, bazos_id=bazos_id)
        ad.save()
        AdDelivery.objects.filter(pk=make_delivery(ad, query).pk).update(created=hour_ago)
    rows = [row for pair in zip(range(301, 309), range(1, 9)) for row in pair]
    fail_after = iter([8, None])

    def interleaved(_scraper, _query):
        stop = next(fail_after)
        for index, bazos_id in enumerate(rows):
            if index == stop:
                raise MarketplaceBlockedError()
            yield make_ad(query, bazos_id=bazos_id)

    with patch.object(BazosScraper, "run_query", autospec=True, side_effect=interleaved), \
            patch.object(BazosScraper, "dedup_break_streak", 3, create=True):
        run_one_pass(make_runner())

    assert AdDelivery.objects.filter(query=query, ad__external_id__in=range(301, 309)).count() == 8


def test_after_a_long_outage_a_blocked_pass_still_recovers_what_it_had_stored_itself(query, listing, make_ad):
    listing.failures = [ConnectionError("the Pi lost power")]
    scrape_pass(listing)
    long_ago = timezone.now() - INTERRUPTED_WALK_GIVE_UP - timedelta(hours=1)
    AdDelivery.objects.filter(query=query, ad__external_id__in=(205, 204)).update(created=long_ago)
    QueryRun.objects.filter(new_ads_count=2).update(run_end=long_ago - timedelta(hours=1))
    blocks = iter([True, False])

    def backlog(_scraper, _query):
        block = next(blocks)
        for bazos_id in (304, 303, 302, 301, 205, 204):
            if bazos_id == 302 and block:
                raise MarketplaceBlockedError()
            yield make_ad(query, bazos_id=bazos_id)

    with patch.object(BazosScraper, "run_query", autospec=True, side_effect=backlog):
        run_one_pass(make_runner())

    assert stored(query)[:4] == [304, 303, 302, 301]
