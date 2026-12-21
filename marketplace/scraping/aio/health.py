"""What the async runner watches about itself: the zero-results canaries, the failure streaks, loop lag.

The canaries and streaks are `ScrapeRunner`'s, ported to be shared by the site tasks. The old runner
makes one pass over every site and checks once; here each site passes on its own, so the counts are
of *site passes* and the thresholds scale with the number of sites to keep about today's sensitivity.
"""
import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable

from django.conf import settings

from marketplace.models import Query
from marketplace.scraping.pass_summary import QueryResult

logger = logging.getLogger(__name__)

Log = Callable[..., Awaitable[None]]


class PooledCanary:
    """One zero-results canary shared by every site task, counting site passes.

    Each threshold is multiplied by the number of sites. One old pass is `n` site passes, and with
    the thresholds left alone the first would fire after a third of the quiet time it does today.
    """

    def __init__(self, sites: int, log: Log):
        self.sites = sites
        self._log = log
        self.zero_rows_passes = 0
        self.zero_new_ads_passes = 0

    async def check(self, rows_seen: int, new_ads: int, successful_queries: int) -> None:
        """Alert when the pipeline stops producing - parser drift looks exactly like a quiet market.

        Never fatal: a genuinely dead category at 3am must not stop the scraper.
        """
        if successful_queries == 0:
            # No query completed, so this site pass carries no evidence either way. Those failures
            # are already loud via QueryRun.success and logger.exception - don't double-alert, and
            # don't let a crash storm masquerade as parser drift.
            return

        if rows_seen == 0:
            self.zero_rows_passes += 1
            if self.zero_rows_passes >= settings.ZERO_ROWS_ALERT_THRESHOLD * self.sites:
                await self._log(
                    f"CANARY: {self.zero_rows_passes} consecutive site passes parsed ZERO rows across "
                    f"{successful_queries} successful queries - the scraper is probably broken "
                    f"(parser drift / blocked transport), not the market being quiet.",
                    level=logging.ERROR,
                )
                self.zero_rows_passes = 0
            # A zero-rows pass isn't a "rows parsed but zero new ads" pass: it's not evidence for the
            # quiet-market signal at all, so don't let it count toward that streak either.
            self.zero_new_ads_passes = 0
            return

        self.zero_rows_passes = 0

        if new_ads == 0:
            self.zero_new_ads_passes += 1
            if self.zero_new_ads_passes >= settings.ZERO_NEW_ADS_ALERT_THRESHOLD * self.sites:
                await self._log(
                    f"CANARY: {self.zero_new_ads_passes} consecutive site passes found zero NEW ads "
                    f"({rows_seen} rows parsed, so scraping itself works) - either a quiet market "
                    f"or dedup drift.",
                    level=logging.WARNING,
                )
                self.zero_new_ads_passes = 0
        else:
            self.zero_new_ads_passes = 0


class FailureStreaks:
    """Alert when one query fails pass after pass, naming it and its error.

    The canaries aggregate only successful queries, so a single marketplace dying contributes
    nothing to either: Vinted returned 404 on every query for eight days with both green. Keyed on
    `Query.pk`, so editing a query's text cannot reset its streak.

    One dict is shared by every site task. The step that forgets queries that did not run drops
    only the finishing site's, or one site's pass would erase the streaks of the others.
    """

    def __init__(self, log: Log):
        self._log = log
        self.streaks: dict[int, int] = {}
        self._site_of: dict[int, str] = {}

    async def check(self, site: str, outcomes: list[tuple[Query, QueryResult]]) -> None:
        threshold = settings.QUERY_FAILURE_ALERT_THRESHOLD
        for query, result in outcomes:
            if not result.failed:
                self._forget(query.pk)
                continue
            streak = self.streaks.get(query.pk, 0) + 1
            self.streaks[query.pk] = streak
            self._site_of[query.pk] = site
            if streak >= threshold:
                await self._log(
                    f"CANARY: query {query} has failed {streak} consecutive passes - "
                    f"last error: {result.error}",
                    level=logging.ERROR,
                )
                # Reset after alerting so a permanently broken query reports every `threshold`
                # passes instead of every pass, matching the canaries.
                self._forget(query.pk)
        # Drop this site's queries that did not run (disabled, deleted) so a streak cannot be
        # resumed weeks later against a query that has since been fixed or removed.
        ran = {query.pk for query, _ in outcomes}
        for pk in [pk for pk, owner in self._site_of.items() if owner == site and pk not in ran]:
            self._forget(pk)

    def _forget(self, pk: int) -> None:
        self.streaks.pop(pk, None)
        self._site_of.pop(pk, None)


class LoopLagSampler:
    """How late the event loop wakes a task that asked for a short sleep.

    A blocking call on the loop (a mistaken ORM read, a slow parse) shows up here as lag long before
    it shows up as a stalled site, which is what makes the number worth logging once a pass.
    """

    def __init__(self, interval: float = 0.1, clock: Callable[[], float] = time.monotonic, keep: int = 20_000):
        self.interval = interval
        self._clock = clock
        self._samples: deque[tuple[float, float]] = deque(maxlen=keep)

    async def run(self, finished: asyncio.Event) -> None:
        while not finished.is_set():
            expected = self._clock() + self.interval
            await asyncio.sleep(self.interval)
            self._samples.append((self._clock(), max(0.0, self._clock() - expected)))

    def since(self, started: float) -> tuple[float, float]:
        """(max, 95th percentile) lag in seconds of the samples taken at or after `started`."""
        lags = sorted(lag for taken, lag in self._samples if taken >= started)
        if not lags:
            return 0.0, 0.0
        return lags[-1], lags[int(0.95 * (len(lags) - 1))]
