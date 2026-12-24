"""The shared canary, the failure streaks and the loop lag sampler of the async runner."""
import asyncio
import logging
import time

import pytest
from django.test import override_settings

from marketplace.models import Marketplace, Query
from marketplace.scraping.aio.health import FailureStreaks, LoopLagSampler, PooledCanary
from marketplace.scraping.pass_summary import QueryResult
from marketplace.tests.aio_support import run


class Posted:
    """A `log` that remembers what it was asked to say."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, int]] = []

    async def __call__(self, message: str, level: int = logging.INFO) -> None:
        self.lines.append((message, level))


def passes(canary: PooledCanary, count: int, *, rows: int, new_ads: int, succeeded: int = 3) -> None:
    for _ in range(count):
        run(canary.check(rows, new_ads, succeeded))


# ---------------------------------------------------------------------------
# PooledCanary
# ---------------------------------------------------------------------------

@override_settings(ZERO_ROWS_ALERT_THRESHOLD=2, ZERO_NEW_ADS_ALERT_THRESHOLD=10)
@pytest.mark.parametrize("sites", [1, 2, 3])
def test_zero_rows_alerts_after_the_threshold_times_the_number_of_sites_and_not_before(sites):
    posted = Posted()
    canary = PooledCanary(sites, posted)

    passes(canary, 2 * sites - 1, rows=0, new_ads=0)
    assert posted.lines == [], "one site pass short of threshold x sites"

    passes(canary, 1, rows=0, new_ads=0)
    assert len(posted.lines) == 1
    message, level = posted.lines[0]
    assert level == logging.ERROR and "site passes parsed ZERO rows" in message
    assert str(2 * sites) in message and "consecutive passes" not in message

    assert canary.zero_rows_passes == 0, "the count restarts after an alert"


@override_settings(ZERO_ROWS_ALERT_THRESHOLD=2, ZERO_NEW_ADS_ALERT_THRESHOLD=10)
def test_zero_new_ads_alerts_at_a_warning_after_ten_times_the_sites_and_says_the_scraper_works():
    posted = Posted()
    canary = PooledCanary(2, posted)

    passes(canary, 19, rows=40, new_ads=0)
    assert posted.lines == []
    passes(canary, 1, rows=40, new_ads=0)

    (message, level), = posted.lines
    assert level == logging.WARNING and "20 consecutive site passes found zero NEW ads" in message
    assert "40 rows parsed" in message


@override_settings(ZERO_ROWS_ALERT_THRESHOLD=2, ZERO_NEW_ADS_ALERT_THRESHOLD=3)
def test_a_pass_with_rows_resets_the_zero_rows_count_and_a_new_ad_resets_the_quiet_count():
    posted = Posted()
    canary = PooledCanary(1, posted)

    passes(canary, 1, rows=0, new_ads=0)
    passes(canary, 1, rows=5, new_ads=0)
    passes(canary, 1, rows=0, new_ads=0)
    assert posted.lines == [], "rows in between: the zero-rows passes were not consecutive"

    passes(canary, 2, rows=5, new_ads=0)
    passes(canary, 1, rows=5, new_ads=2)
    passes(canary, 2, rows=5, new_ads=0)
    assert posted.lines == [], "a pass with new ads in between: the quiet passes were not consecutive"


@override_settings(ZERO_ROWS_ALERT_THRESHOLD=1, ZERO_NEW_ADS_ALERT_THRESHOLD=1)
def test_a_zero_rows_pass_is_not_evidence_for_the_quiet_market_signal():
    posted = Posted()
    canary = PooledCanary(1, posted)

    passes(canary, 1, rows=0, new_ads=0)

    assert [level for _, level in posted.lines] == [logging.ERROR], "only the ERROR, not also the WARNING"
    assert canary.zero_new_ads_passes == 0


@override_settings(ZERO_ROWS_ALERT_THRESHOLD=1, ZERO_NEW_ADS_ALERT_THRESHOLD=1)
def test_a_site_pass_with_no_successful_query_carries_no_evidence_either_way():
    posted = Posted()
    canary = PooledCanary(1, posted)

    passes(canary, 5, rows=0, new_ads=0, succeeded=0)

    assert posted.lines == [] and canary.zero_rows_passes == 0


# ---------------------------------------------------------------------------
# FailureStreaks
# ---------------------------------------------------------------------------

def make_query(text: str, marketplace=Marketplace.SBAZAR) -> Query:
    return Query.objects.create(
        text=text, marketplace=marketplace, location_center="", location_radius=25, price_lower=0, price_upper=0,
        new_query=False,
    )


def failed(query: Query, error: str = "RuntimeError: boom") -> tuple[Query, QueryResult]:
    return query, QueryResult.failure(query, error)


def worked(query: Query) -> tuple[Query, QueryResult]:
    return query, QueryResult.success(query, 4, 1)


@pytest.mark.django_db
@override_settings(QUERY_FAILURE_ALERT_THRESHOLD=3)
def test_a_query_that_fails_three_site_passes_in_a_row_is_named_with_its_last_error():
    posted = Posted()
    streaks = FailureStreaks(posted)
    flaky, steady = make_query("flaky"), make_query("steady")

    run(streaks.check("sbazar", [failed(flaky), worked(steady)]))
    run(streaks.check("sbazar", [failed(flaky), worked(steady)]))
    assert posted.lines == []
    run(streaks.check("sbazar", [failed(flaky, "HTTPStatusError: 503"), worked(steady)]))

    (message, level), = posted.lines
    assert level == logging.ERROR and "flaky" in message and "failed 3 consecutive passes" in message
    assert "HTTPStatusError: 503" in message
    assert flaky.pk not in streaks.streaks, "reset after alerting, so it reports every threshold passes"


@pytest.mark.django_db
@override_settings(QUERY_FAILURE_ALERT_THRESHOLD=3)
def test_a_success_in_between_restarts_the_streak():
    posted = Posted()
    streaks = FailureStreaks(posted)
    query = make_query("flaky")

    for outcome in (failed, failed, worked, failed, failed):
        run(streaks.check("sbazar", [outcome(query)]))

    assert posted.lines == [] and streaks.streaks == {query.pk: 2}


@pytest.mark.django_db
@override_settings(QUERY_FAILURE_ALERT_THRESHOLD=5)
def test_one_sites_pass_forgets_only_its_own_queries_that_did_not_run():
    streaks = FailureStreaks(Posted())
    bazos_a, bazos_b = make_query("a", Marketplace.BAZOS), make_query("b", Marketplace.BAZOS)
    sbazar_a = make_query("c")

    run(streaks.check("bazos", [failed(bazos_a), failed(bazos_b)]))
    run(streaks.check("sbazar", [failed(sbazar_a)]))
    assert set(streaks.streaks) == {bazos_a.pk, bazos_b.pk, sbazar_a.pk}

    # Bazos's next pass runs only `a`: `b` was disabled meanwhile, so its streak goes; Sbazar's stays.
    run(streaks.check("bazos", [failed(bazos_a)]))
    assert streaks.streaks == {bazos_a.pk: 2, sbazar_a.pk: 1}


@pytest.mark.django_db
@override_settings(QUERY_FAILURE_ALERT_THRESHOLD=5)
def test_a_site_pass_with_no_queries_does_not_touch_another_sites_streaks():
    streaks = FailureStreaks(Posted())
    sbazar_a = make_query("c")
    run(streaks.check("sbazar", [failed(sbazar_a)]))

    run(streaks.check("bazos", []))

    assert streaks.streaks == {sbazar_a.pk: 1}


# ---------------------------------------------------------------------------
# LoopLagSampler
# ---------------------------------------------------------------------------

def test_a_blocking_call_on_the_loop_shows_up_as_lag():
    sampler = LoopLagSampler(interval=0.01)

    async def main() -> tuple[float, float]:
        finished = asyncio.Event()
        task = asyncio.create_task(sampler.run(finished))
        await asyncio.sleep(0.05)
        started = time.monotonic()
        time.sleep(0.15)  # what a mistaken blocking call would do
        await asyncio.sleep(0.05)
        finished.set()
        await task
        return sampler.since(started)

    worst, p95 = run(main())

    assert worst >= 0.1, "the blocked loop woke the sleeper at least 100 ms late"
    assert 0 <= p95 <= worst


def test_the_lag_stats_cover_only_the_samples_since_the_given_time_and_are_zero_when_there_are_none():
    sampler = LoopLagSampler(interval=0.01)
    sampler._samples.extend([(1.0, 0.5), (2.0, 0.01), (3.0, 0.02), (4.0, 0.03)])

    assert sampler.since(2.0) == (0.03, 0.02)
    assert sampler.since(99.0) == (0.0, 0.0)
