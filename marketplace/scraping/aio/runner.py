"""The async scrape runner: one task per site, each running `ScrapeRunner`'s pass for its own queries.

`AsyncScrapeRunner` is `ScrapeRunner` split by marketplace. A site task sleeps, wakes, checks the
leak guard, walks its enabled queries in random order and posts its digest, on its own schedule and
its own Tor circuit, so a slow or retried query on one site no longer delays the others. Everything
that touches the database goes through one `DB` and one `Writer`, and everything that is a plain
blocking call (Discord) goes through `asyncio.to_thread`.

What this deliberately keeps from the old runner, because the numbers behind it were measured there:
the retry loop around a query (`_run_query_with_rotation`, ported line by line), `QueryRun` rows per
attempt, the pacing between queries, the night multiplier on the interval and the force-run button.
"""
import asyncio
import logging
import signal
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from functools import partial
from ipaddress import ip_address, ip_network
from pathlib import Path
from random import uniform

import httpx
import requests
from django.conf import settings
from django.db import close_old_connections

from marketplace.const import MAX_BLACKLIST_RETRIES, QUERY_WAIT_TIME
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.geo import normalize_postal_code
from marketplace.models import PostalCode, Query, QueryRun
from marketplace.scraping.aio.health import FailureStreaks, LoopLagSampler, PooledCanary
from marketplace.scraping.aio.logging_bridge import offloaded_db_logging
from marketplace.scraping.aio.shadow import NullWriter, ShadowRecorder
from marketplace.scraping.aio.sites import site_for
from marketplace.scraping.aio.transport import AsyncClient, Pacer
from marketplace.scraping.aio.walk import Interrupted, fetch_postal_code, walk_query
from marketplace.scraping.aio.writer import DB, Writer, _upsert_postal_code
from marketplace.scraping.interval_multiplier import NightMultiplier
from marketplace.scraping.pass_summary import PassSummary, QueryResult
from senders.models import Discord
from senders.services.discord_sender import DiscordSender

logger = logging.getLogger(__name__)

#: How often the force-run watcher looks for the flag file, as the old runner's sleep ticks did.
FORCE_RUN_POLL_SECONDS = 5.0
IP_ECHO_URL = "https://icanhazip.com"


def _load_pass(marketplace: str, *, disable_generated: bool = True) -> list[Query]:
    """The site's enabled queries in random order, with the rows `Query.url` and `str(query)` read.

    `select_related` is not tuning: the walk runs on the event loop, where a lazy foreign key
    fetch raises `SynchronousOnlyOperation`. The one write, disabling generated queries, is global
    and idempotent as it is in the old runner, and is left out of a shadow pass.
    """
    if disable_generated:
        Query.objects.filter(randomly_generated=True).update(enabled=False)
    queries = (
        Query.objects.filter(enabled=True, marketplace=marketplace)
        .select_related("category__section", "section")
        .order_by("?")
    )
    return list(queries)


def _reload_query(pk: int) -> Query:
    """`query.refresh_from_db()` as a new object: a refresh drops the cached foreign keys."""
    return Query.objects.select_related("category__section", "section").get(pk=pk)


def _load_senders() -> tuple[list[DiscordSender], list[DiscordSender]]:
    loggers = [DiscordSender.from_model(s) for s in Discord.objects.filter(for_logging=True)]
    summary = [DiscordSender(s.url, notify=False) for s in Discord.objects.filter(for_summary=True)]
    return loggers, summary


class AsyncScrapeRunner:
    def __init__(
        self,
        sites: Iterable[str],
        *,
        unsafe: bool = False,
        once: bool = False,
        shadow: bool = False,
        client_factory: Callable[[str], AsyncClient] | None = None,
        pacer: Pacer | None = None,
        interval: Callable[[], float] | None = None,
        force_run_poll: float = FORCE_RUN_POLL_SECONDS,
    ):
        self.sites = sorted(set(sites))
        self.unsafe = unsafe
        self.once = once
        self.shadow = shadow
        self.recorder = ShadowRecorder(settings.ASYNC_SHADOW_LOG_PATH)
        self.db = DB()
        self.pacer = pacer or Pacer()
        self.interval_multiplier = NightMultiplier()
        self._client_factory = client_factory or self._default_client
        self._interval = interval or self._next_interval
        self._force_run_poll = force_run_poll

        self.stop = asyncio.Event()
        self._finished = asyncio.Event()
        self._force = {site: asyncio.Event() for site in self.sites}
        self.discord_loggers: list[DiscordSender] = []
        self.summary_senders: list[DiscordSender] = []
        self.canary = PooledCanary(len(self.sites), self.log)
        self.streaks = FailureStreaks(self.log)
        self.lag = LoopLagSampler()
        self.writer: Writer | NullWriter | None = None
        #: Site passes finished so far, for tests and the idle log line.
        self.passes: dict[str, int] = {site: 0 for site in self.sites}

    # ----- lifecycle ------------------------------------------------------------------------

    def request_stop(self) -> None:
        self.stop.set()

    def _install_signal_handlers(self) -> list[signal.Signals]:
        loop = asyncio.get_running_loop()
        installed: list[signal.Signals] = []
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request_stop)
                installed.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                # Not the main thread (a test driving the runner under `async_to_sync`).
                logger.debug("Could not install a handler for %s", sig)
        return installed

    async def run(self) -> None:
        with offloaded_db_logging():
            await self._run()

    async def _run(self) -> None:
        signals = self._install_signal_handlers()
        try:
            if not self.sites:
                logger.info("No sites are assigned to the async runner (ASYNC_SCRAPER_SITES is empty); idling")
                if not self.once:
                    await self.stop.wait()
                return
            if self.shadow:
                logger.info("Shadow mode: nothing is written to the database or posted to Discord; ids go to %s",
                            self.recorder.path)
            else:
                self.discord_loggers, self.summary_senders = await self.db.run(_load_senders)
            async with (NullWriter() if self.shadow else Writer(self.db)) as writer:
                self.writer = writer
                async with asyncio.TaskGroup() as group:
                    if not self.shadow:
                        # The flag file is shared through the bind mount: a shadow run beside the
                        # live scraper must not consume a button press meant for it.
                        group.create_task(self._watch_force_run())
                    group.create_task(self.lag.run(self._finished))
                    site_tasks = [group.create_task(self._site_loop(site)) for site in self.sites]
                    group.create_task(self._close_when_done(site_tasks))
        finally:
            for sig in signals:
                asyncio.get_running_loop().remove_signal_handler(sig)

    async def _close_when_done(self, site_tasks: list[asyncio.Task]) -> None:
        await asyncio.gather(*site_tasks)
        self._finished.set()

    @staticmethod
    def _default_client(marketplace: str) -> AsyncClient:
        return AsyncClient(use_tor=settings.IP_CHANGER_TYPE != "DUMMY")

    # ----- logging --------------------------------------------------------------------------

    async def log(self, message: str, level: int = logging.INFO) -> None:
        """`ScrapeRunner.log`: the local log, and every `for_logging` channel.

        A failing webhook is logged rather than raised. The old runner let it escape, which cost the
        whole pass (and with a task group here, every other site's pass).
        """
        logger.log(level, message)
        for sender in self.discord_loggers:
            try:
                await asyncio.to_thread(sender.send_plain, message)
            except Exception:
                logger.exception("Could not post a log line to Discord")

    # ----- one site -------------------------------------------------------------------------

    async def _site_loop(self, marketplace: str) -> None:
        client = self._client_factory(marketplace)
        try:
            while not self.stop.is_set():
                try:
                    await self._site_pass(marketplace, client)
                except Exception as e:
                    # Without this a TaskGroup would cancel every sibling because one site's pass
                    # raised. `run_scraper` has the same guard for the same reason.
                    if self.unsafe:
                        raise
                    logger.exception("Pass failed, skipping to the next one")
                    await self.log(
                        f"[{marketplace}] Pass FAILED ({type(e).__name__}: {e}), skipping to the next one",
                        level=logging.ERROR,
                    )
                self.passes[marketplace] += 1
                if self.once or self.stop.is_set():
                    break
                seconds = self._interval()
                await self.log(f"[{marketplace}] sleeping for {seconds}")
                await self._sleep(marketplace, seconds)
        finally:
            await client.aclose()

    def _next_interval(self) -> float:
        return self.interval_multiplier.get_current_multiplier() * uniform(settings.INTERVAL_LOWER, settings.INTERVAL_UPPER)

    async def _sleep(self, marketplace: str, seconds: float) -> None:
        """Sleep, waking early for this site's force-run event or a shutdown."""
        force = self._force[marketplace]
        waiters = {asyncio.ensure_future(force.wait()), asyncio.ensure_future(self.stop.wait())}
        try:
            await asyncio.wait(waiters, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        force.clear()

    async def _watch_force_run(self) -> None:
        """One watcher for every site. Left to each sleeper, the first to see the flag would delete
        it and the other sites would sleep on."""
        flag = Path(settings.FORCE_RUN_FLAG_PATH)
        while not self._finished.is_set():
            if flag.exists():
                flag.unlink(missing_ok=True)
                await self.log("Force-run flag detected - skipping remaining sleep")
                for event in self._force.values():
                    event.set()
            try:
                await asyncio.wait_for(self._finished.wait(), timeout=self._force_run_poll)
            except asyncio.TimeoutError:
                pass

    @staticmethod
    async def _ip_is_local(client: AsyncClient) -> bool:
        """The leak check, through the client that scrapes: one that had lost its proxy would pass
        a check made on any other connection. Raises when the lookup fails, which skips the pass."""
        if settings.IP_CHANGER_TYPE == "DUMMY":  # the setting, not `client.use_tor`, which is what is in doubt
            return False
        response = await client.get(IP_ECHO_URL)
        if response is None:
            raise RuntimeError("could not look up the egress IP")
        return ip_address(response.text.strip()) in ip_network(settings.LOCAL_IP_SUBNET)

    async def _site_pass(self, marketplace: str, client: AsyncClient) -> None:
        loop = asyncio.get_running_loop()
        began = loop.time()
        await self.log(f"[{marketplace}] Waking up at {datetime.now(timezone.utc)}")
        await self.db.run(close_old_connections)
        if await self._ip_is_local(client):
            # Once per site pass, not once per query: it is a property of the transport.
            await self.log("WARNING: IP IS LOCAL, skipping this pass", level=logging.WARNING)
            return
        assert self.writer is not None

        queries = await self.db.run(partial(_load_pass, marketplace, disable_generated=not self.shadow))
        if not self.shadow:
            await self._ensure_filter_centres(queries, client)

        start = datetime.now(timezone.utc)
        results: list[QueryResult] = []
        outcomes: list[tuple[Query, QueryResult]] = []
        for index, query in enumerate(queries):
            if self.stop.is_set():
                break
            if index:
                await self.pacer.wait(QUERY_WAIT_TIME)
            await self.log(f"running query {query}")

            result = await self._run_query_with_rotation(query, client, pass_started=start)
            results.append(result)
            outcomes.append((query, result))
            if not result.failed:
                logger.info("Found %d new products for query %s", result.new_ads, query)

        end = datetime.now(timezone.utc)
        await self.log(f"[{marketplace}] Finished running {len(queries)} queries in {end - start}. End time: {end}")
        if self.stop.is_set():
            return
        if self.shadow:
            self._log_pass_stats(marketplace, began, results)
            return
        await self._send_pass_summary(PassSummary(started=start, finished=end, results=results))
        succeeded = [r for r in results if not r.failed]
        await self.canary.check(
            sum(r.rows_seen for r in succeeded), sum(r.new_ads for r in succeeded), len(succeeded)
        )
        await self.streaks.check(marketplace, outcomes)
        self._log_pass_stats(marketplace, began, results)

    def _log_pass_stats(self, marketplace: str, began: float, results: list[QueryResult]) -> None:
        """One line per site pass: how long, what it found, and whether the loop or the queue struggled."""
        assert self.writer is not None
        worst, p95 = self.lag.since(began)
        logger.info(
            "[%s] site pass: %.1f s, %d queries, %d rows seen, %d new ads, loop lag max %.0f ms p95 %.0f ms, "
            "write queue max depth %d",
            marketplace, asyncio.get_running_loop().time() - began, len(results),
            sum(r.rows_seen for r in results), sum(r.new_ads for r in results),
            worst * 1000, p95 * 1000, self.writer.pop_max_depth(),
        )

    async def _ensure_filter_centres(self, queries: list[Query], client: AsyncClient) -> None:
        """`ScrapeRunner._ensure_filter_centres`: geocode the distance filter's centres, silently.

        The cache check and the write run on the database thread, the request on the client, and
        a failure is the same non-event it is there.
        """
        for code in {q.filter_location_center for q in queries if q.filter_location_center}:
            normalized = normalize_postal_code(code)
            if not normalized:
                continue
            if await self.db.run(PostalCode.objects.filter(code=normalized).exists):
                continue
            geocode = await fetch_postal_code(client, normalized)
            if geocode is not None:
                await self.db.run(_upsert_postal_code, geocode)

    async def _save(self, row: QueryRun | Query) -> None:
        """Every write of the retry loop goes through here, so that a shadow run makes none."""
        if not self.shadow:
            await self.db.run(row.save)

    async def _run_query_with_rotation(
        self, query: Query, client: AsyncClient, *, pass_started: datetime | None = None
    ) -> QueryResult:
        """`ScrapeRunner._run_query_with_rotation`, ported: a `QueryRun` per attempt, rotating and
        retrying when the marketplace 403s the *real* request.

        Always returns a `QueryResult`; a failure is a result too, carrying the reason and the exit IP
        it died on. The attempt is the probe: there is no separate blacklist check. A block rotates
        and retries up to `MAX_BLACKLIST_RETRIES`; a request failure (`requests` or httpx) is a
        warning and a failure with no retry; anything else, including a write that failed after the
        barrier, is logged with its traceback and fails the query.

        In a shadow run nothing is saved, and a completed walk instead records the ids it parsed.
        """
        assert self.writer is not None
        for attempt in range(1, MAX_BLACKLIST_RETRIES + 1):
            query_run = QueryRun(query=query, run_start=datetime.now(timezone.utc))
            await self._save(query_run)
            parsed: list[int] = []
            try:
                outcome = await walk_query(
                    query, site_for(query.marketplace), client, self.db, self.writer, self.pacer,
                    stop=self.stop.is_set, shadow=self.shadow,
                    observe=lambda page: parsed.extend(listing.external_id for listing in page),
                )
                await self._save(query)
                query_run.new_ads_count = outcome.new_ads
                if self.shadow:
                    await self.recorder.record(
                        query.marketplace, query.pk, pass_started or datetime.now(timezone.utc), parsed
                    )
                return await self.db.run(QueryResult.success, query, outcome.rows_seen, outcome.new_ads)
            except Interrupted:
                query_run.success = False
                query_run.error = "Interrupted: shutdown"
                return await self.db.run(QueryResult.failure, query, "Interrupted: shutdown", query_run.exit_ip)
            except MarketplaceBlockedError as e:
                query_run.success = False
                query_run.error = f"{type(e).__name__}: {e}"
                query_run.exit_ip = e.exit_ip
                logger.warning(
                    "Query %s blacklisted on exit IP %s (attempt %d/%d)",
                    query, e.exit_ip or "unknown", attempt, MAX_BLACKLIST_RETRIES,
                )
            except Exception as e:
                query_run.success = False
                query_run.error = f"{type(e).__name__}: {e}"
                # ERROR is what reaches Sentry. A refused or timed-out request is the marketplace or
                # Tor, and the failure streak escalates it at ERROR if it persists.
                if isinstance(e, (requests.RequestException, httpx.HTTPError)):
                    logger.warning("Query %s failed", query, exc_info=True)
                else:
                    logger.exception("Query %s failed", query)
                return await self.db.run(QueryResult.failure, query, f"{type(e).__name__}: {e}", query_run.exit_ip)
            finally:
                query_run.run_end = datetime.now(timezone.utc)
                await self._save(query_run)

            # Only the MarketplaceBlockedError path falls through to here.
            if attempt >= MAX_BLACKLIST_RETRIES:
                break
            if not await self._rotate(query, client):
                await self.log(
                    f"Could not rotate onto a fresh circuit, abandoning {query} this pass",
                    level=logging.WARNING,
                )
                return await self.db.run(
                    QueryResult.failure, query, "blacklisted, IP rotation failed", query_run.exit_ip
                )
            # `walk_query` leaves a new query new when it fails, so this is not the sync runner's
            # reason for reloading (it flips the flag in memory first). It keeps the retry on fresh
            # state all the same, and gives it a row whose related objects are loaded.
            query = await self.db.run(_reload_query, query.pk)

        await self.log(
            f"Query {query} still blacklisted after {MAX_BLACKLIST_RETRIES} attempts, skipping it this pass",
            level=logging.WARNING,
        )
        return await self.db.run(
            QueryResult.failure, query, f"blacklisted after {MAX_BLACKLIST_RETRIES} attempts", query_run.exit_ip
        )

    async def _rotate(self, query: Query, client: AsyncClient) -> bool:
        """`ScrapeRunner.change_ip` and the guard around it: only a *failed* rotation is posted."""
        try:
            rotated = await client.rotate()
            if not rotated:
                await self.log("IP rotation FAILED, this transport has only one egress", level=logging.WARNING)
            return rotated
        except Exception:
            # Contained here so one query's failed rotation doesn't cost the other queries their turn.
            logger.exception("IP rotation failed while retrying %s", query)
            return False

    @staticmethod
    def _post(sender: DiscordSender, text: str) -> None:
        # `wrap_multi_line` is what makes the right-aligned counts line up: Discord renders
        # proportionally outside a code fence.
        sender.send_plain(sender.wrap_multi_line(text))

    async def _send_pass_summary(self, summary: PassSummary) -> None:
        """Post the end-of-pass digest to the `for_summary` channels, guarded on its own.

        A `RateLimitError` out of the webhook would otherwise be reported as "Pass FAILED", which is a
        lie about a pass that scraped fine. Not routed through `log`: it is neither a log line nor
        something the logger channels asked for.
        """
        if not self.summary_senders:
            return
        try:
            text = summary.format()
        except Exception:
            logger.exception("Could not format the pass summary")
            return
        for sender in self.summary_senders:
            try:
                await asyncio.to_thread(self._post, sender, text)
            except Exception:
                logger.exception("Could not post the pass summary to Discord")
