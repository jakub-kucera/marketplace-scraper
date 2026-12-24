"""A walk that fails partway must not hide the ads below it from the next one.

An existing query stops at the first ad it already knows, on the grounds that everything below is
older and was read before. The ads an interrupted walk stored before it failed break that: they are
known, and nothing below them was ever read.
"""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from marketplace.const import MAX_BLACKLIST_RETRIES
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.models import AdDelivery, QueryRun
from marketplace.scraping.bazos.bazos_scraper import BazosScraper
from marketplace.scraping.query_runner import QueryRunner
from marketplace.tests.test_runner_blacklist import make_runner, run_one_pass

pytestmark = pytest.mark.django_db

OLD, OLDER = 101, 100


@pytest.fixture
def listing(query, make_ad, make_delivery):
    """The site, newest first: four new ads over two pages, then two a completed run stored."""
    hour_ago = timezone.now() - timedelta(hours=1)
    for bazos_id in (OLDER, OLD):
        ad = make_ad(query, bazos_id=bazos_id)
        ad.save()
        delivery = make_delivery(ad, query)
        AdDelivery.objects.filter(pk=delivery.pk).update(created=hour_ago)
    QueryRun.objects.create(query=query, run_start=hour_ago - timedelta(minutes=1), run_end=hour_ago)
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


def test_a_process_killed_mid_walk_is_not_taken_for_a_completed_run(query, listing):
    """`success` defaults to True and the row is saved at the start, so only `run_end` tells."""
    listing.failures = [ConnectionError("killed")]
    scrape_pass(listing)
    QueryRun.objects.filter(success=False).update(success=True, error=None, run_end=None)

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
