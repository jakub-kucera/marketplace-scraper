"""The async runner end to end: `--once` passes over MockTransport, isolation between sites, shutdown.

Everything is driven with `httpx.MockTransport` and a recording pacer; nothing opens a socket. The
site data and responders are the ones the equivalence gate uses, so what a site serves here is what
it served there.
"""
import asyncio
import os
import signal
import threading
from unittest.mock import patch

import httpx
import pytest
from django.test import override_settings

from marketplace.const import QUERY_WAIT_TIME
from marketplace.models import Ad, AdDelivery, Marketplace, PostalCode, Query, QueryRun
from marketplace.scraping.aio import runner as runner_module
from marketplace.scraping.aio.runner import AsyncScrapeRunner
from marketplace.scraping.aio.transport import AsyncClient
from marketplace.tests.aio_support import RecordingPacer, run
from marketplace.tests.test_async_equivalence import BAZOS_SEARCH, SITES, Spec, chunks, items, mock_transport
from senders.models import Discord
from senders.services.discord_sender import DiscordSender


class Channel:
    """What reached Discord, and on which thread."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, int]] = []

    def record(self, sender, text: str) -> None:
        self.posts.append((text, threading.get_ident()))

    @property
    def texts(self) -> list[str]:
        return [text for text, _ in self.posts]


@pytest.fixture
def channel():
    ch = Channel()
    with patch.object(DiscordSender, "send_plain", autospec=True, side_effect=ch.record):
        yield ch


@pytest.fixture
def discord(db):
    Discord.objects.create(channel_name="logs", url="https://discord.example/logs", for_logging=True)
    Discord.objects.create(channel_name="digest", url="https://discord.example/digest", for_summary=True)


@pytest.fixture(autouse=True)
def closed_connections():
    """`close_old_connections` closes a connection that is mid-transaction, which is every test's.

    Django's own test client disconnects it from the request signals for the same reason, so it is
    replaced by a recorder here and tested for being called, on the right thread, below.
    """
    with patch.object(runner_module, "close_old_connections") as closer:
        yield closer


@pytest.fixture(autouse=True)
def tor(settings):
    """DUMMY skips the leak check, and a developer's `.env` may say so."""
    settings.IP_CHANGER_TYPE = "TOR"


@pytest.fixture
def flag(tmp_path):
    path = tmp_path / "force_run.flag"
    with override_settings(FORCE_RUN_FLAG_PATH=path):
        yield path


def make_query(text: str, marketplace: str, **fields) -> Query:
    return Query.objects.create(
        text=text, marketplace=marketplace, location_center="", location_radius=25, price_lower=0, price_upper=0,
        **{"new_query": False, "ignore_first_run": False, **fields},
    )


class World:
    """Per-site responders, the requests each site's client made, and the threads they ran on."""

    def __init__(self, **pages) -> None:
        self.responders = {name: SITES[name].responder(page_list) for name, page_list in pages.items()}
        self.requests: dict[str, list] = {name: [] for name in pages}
        self.loop_threads: set[int] = set()
        self.egress = "185.220.101.7"  # what the IP echo answers; None fails the lookup
        self.egress_checks: list[str] = []  # the site whose client asked
        self.use_tor = False  # True lets a client rotate, which a block needs in order to be retried

    def client(self, marketplace: str) -> AsyncClient:
        respond = self.responders[marketplace]

        def counted(base, params):
            self.loop_threads.add(threading.get_ident())
            return respond(base, params)
        site_transport = mock_transport(counted, self.requests[marketplace])

        def route(request: httpx.Request):
            if str(request.url) != runner_module.IP_ECHO_URL:
                return site_transport.handler(request)
            self.egress_checks.append(marketplace)
            if self.egress is None:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, text=f"{self.egress}\n")

        return AsyncClient(use_tor=self.use_tor, transport=httpx.MockTransport(route))


def make_runner(sites, world: World, **kwargs) -> AsyncScrapeRunner:
    kwargs.setdefault("pacer", RecordingPacer())
    kwargs.setdefault("once", True)
    kwargs.setdefault("interval", lambda: 3600.0)
    return AsyncScrapeRunner(sites, client_factory=world.client, **kwargs)


pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# A pass over two sites
# ---------------------------------------------------------------------------

def test_once_runs_one_pass_per_site_with_its_own_queries_and_writes_what_the_sync_runner_does(discord, channel, flag):
    html_query = make_query("html", "bazos")
    sbazar_query = make_query("sbazar", "sbazar")
    make_query("not mine", "bazos_api")
    make_query("switched off", "sbazar", enabled=False)
    html_pages = chunks(items(1, 30), 20)
    world = World(bazos=html_pages, sbazar=[items(500, 7)])
    runner = make_runner(["bazos", "sbazar"], world)

    run(runner.run())

    assert runner.passes == {"bazos": 1, "sbazar": 1}
    runs = {r.query.text: r for r in QueryRun.objects.select_related("query")}
    assert set(runs) == {"html", "sbazar"}, "one QueryRun per query attempt, only for the sites it owns"
    assert (runs["html"].success, runs["html"].new_ads_count, runs["html"].error) == (True, 30, None)
    assert (runs["sbazar"].success, runs["sbazar"].new_ads_count) == (True, 7)
    assert all(r.run_end is not None and r.exit_ip == "" for r in runs.values())
    assert AdDelivery.objects.filter(query=html_query).count() == 30
    assert AdDelivery.objects.filter(query=sbazar_query).count() == 7
    assert not Ad.objects.filter(marketplace=Marketplace.BAZOS_API).exists()
    assert all("sbazar.cz" not in base for base, _, _ in world.requests["bazos"])
    assert all("sbazar.cz" in base for base, _, _ in world.requests["sbazar"])


def test_each_site_posts_its_own_digest_and_the_log_lines_reach_the_logging_channel(discord, channel, flag):
    make_query("html", "bazos")
    make_query("sbazar", "sbazar")
    world = World(bazos=[items(1, 5)], sbazar=[items(500, 3)])

    run(make_runner(["bazos", "sbazar"], world).run())

    digests = [text for text in channel.texts if "```" in text]
    assert len(digests) == 2, "one end-of-pass digest per site pass"
    assert any("BAZOS" in d for d in digests) and any("SBAZAR" in d for d in digests)
    logged = [text for text in channel.texts if "```" not in text]
    assert any("[bazos] Waking up" in text for text in logged) and any("[sbazar] Waking up" in text for text in logged)
    assert any("running query html" in text for text in logged)
    assert any("Finished running 1 queries" in text for text in logged)


def test_every_discord_post_runs_on_a_thread_of_its_own(discord, channel, flag):
    """Not on the event loop, which would stall every site, and not on the database thread."""
    make_query("html", "bazos")
    world = World(bazos=[items(1, 3)])
    database_thread = threading.get_ident()  # `async_to_sync` runs thread-sensitive code on the caller's

    run(make_runner(["bazos"], world).run())

    loop_thread = next(iter(world.loop_threads))
    assert loop_thread != database_thread
    assert channel.posts and not {thread for _, thread in channel.posts} & {loop_thread, database_thread}


def test_a_local_ip_skips_the_site_pass_and_says_so(discord, channel, flag):
    make_query("html", "bazos")
    world = World(bazos=[items(1, 3)])
    world.egress = "192.168.1.20"

    with override_settings(LOCAL_IP_SUBNET="192.168.1.0/24"):
        run(make_runner(["bazos"], world).run())

    assert not QueryRun.objects.exists() and not world.requests["bazos"]
    assert "WARNING: IP IS LOCAL, skipping this pass" in channel.texts


def test_each_site_checks_for_a_leak_through_the_client_it_scrapes_with(discord, channel, flag):
    """A check on any other connection passes while a client that lost its proxy leaks the home IP."""
    make_query("html", "bazos")
    make_query("sbazar", "sbazar")
    world = World(bazos=[items(1, 3)], sbazar=[items(500, 3)])

    run(make_runner(["bazos", "sbazar"], world).run())

    assert sorted(world.egress_checks) == ["bazos", "sbazar"]


def test_a_failed_egress_lookup_skips_the_pass(discord, channel, flag):
    make_query("html", "bazos")
    world = World(bazos=[items(1, 3)])
    world.egress = None

    run(make_runner(["bazos"], world).run())

    assert not QueryRun.objects.exists() and not world.requests["bazos"]
    assert any("Pass FAILED (RuntimeError: could not look up the egress IP)" in text for text in channel.texts)


@pytest.mark.parametrize("changer_type, use_tor", [("TOR", True), ("DUMMY", False)])
def test_the_client_a_site_gets_goes_through_tor_unless_tor_is_switched_off(changer_type, use_tor):
    with override_settings(IP_CHANGER_TYPE=changer_type):
        client = AsyncScrapeRunner(["bazos"])._client_factory("bazos")

    assert client.use_tor is use_tor
    assert (client.proxy_url is not None) is use_tor


def test_a_pass_that_raises_is_posted_and_skipped_and_does_not_stop_the_other_site(discord, channel, flag):
    make_query("html", "bazos")
    make_query("sbazar", "sbazar")
    world = World(bazos=[items(1, 3)], sbazar=[items(500, 4)])
    real_load = runner_module._load_pass

    def load(marketplace, **kwargs):
        if marketplace == "bazos":
            raise RuntimeError("the database went away")
        return real_load(marketplace, **kwargs)

    with patch.object(runner_module, "_load_pass", load):
        run(make_runner(["bazos", "sbazar"], world).run())

    assert any(t.startswith("[bazos] Pass FAILED (RuntimeError: the database went away), skipping to the next one")
               for t in channel.texts)
    assert QueryRun.objects.get().query.text == "sbazar" and AdDelivery.objects.count() == 4


def test_under_unsafe_a_pass_that_raises_stops_the_runner_instead(discord, channel, flag):
    make_query("html", "bazos")
    world = World(bazos=[items(1, 3)])

    with patch.object(runner_module, "_load_pass", side_effect=RuntimeError("boom")):
        with pytest.raises(Exception) as raised:  # an ExceptionGroup, which is what a task group raises
            run(make_runner(["bazos"], world, unsafe=True).run())

    assert [str(e) for e in getattr(raised.value, "exceptions", [raised.value])] == ["boom"]
    assert not channel.texts or not any("Pass FAILED" in text for text in channel.texts)


# ---------------------------------------------------------------------------
# Alerts and pass housekeeping: the wiring, since the classes behind it have tests of their own
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sites, passes, alerts", [
    (["bazos"], 2, 1),
    (["bazos", "sbazar"], 1, 0),
    (["bazos", "sbazar"], 2, 1),
])
def test_passes_that_parse_no_rows_raise_the_canary_scaled_by_the_number_of_sites(
    discord, channel, flag, sites, passes, alerts
):
    for site in sites:
        make_query(site, site)
    waits = {site: iter([0.0] * (passes - 1)) for site in sites}
    runner = make_runner(sites, World(bazos=[[]], sbazar=[[]]), once=False)

    async def sleep(site, seconds):
        await runner.stop.wait() if next(waits[site], None) is None else None

    async def main():
        task = asyncio.create_task(runner.run())
        await wait_for(lambda: set(runner.passes.values()) == {passes})
        runner.request_stop()
        await task

    with patch.object(runner, "_sleep", sleep), override_settings(ZERO_ROWS_ALERT_THRESHOLD=2):
        run(main())

    assert len([text for text in channel.texts if "parsed ZERO rows" in text]) == alerts


def test_a_query_that_keeps_failing_is_named_in_the_logging_channel(discord, channel, flag):
    make_query("rtx 3080", "sbazar")
    world = World(sbazar=[items(1, 3)])
    world.responders["sbazar"] = lambda base, params: Spec(503, "unavailable")
    intervals = iter([0.0])
    runner = make_runner(["sbazar"], world, once=False, interval=lambda: next(intervals, 3600.0))

    async def main():
        task = asyncio.create_task(runner.run())
        await wait_for(lambda: runner.passes["sbazar"] == 2)
        runner.request_stop()
        await task

    with override_settings(QUERY_FAILURE_ALERT_THRESHOLD=2):
        run(main())

    (alert,) = [text for text in channel.texts if "has failed 2 consecutive passes" in text]
    assert "rtx 3080" in alert


def test_section_and_category_queries_run_and_survive_a_retry(discord, channel, flag, section, category):
    """Both read a foreign key to build their URL, which is an ORM call on the event loop unless
    the row was loaded with it."""
    make_query("by section", "bazos", section=section)
    make_query("by category", "bazos", category=category)
    world = World(bazos=[items(1, 3)])
    world.use_tor = True
    serve, blocked = world.responders["bazos"], []

    def block_each_query_once(base, params):
        if params.get("hledat") not in blocked:
            blocked.append(params.get("hledat"))
            return Spec(403, "<H1>Forbidden</H1> IP: 37.114.63.5")
        offset = base.rstrip("/").rsplit("/", 1)[-1]  # the stand-in site only knows the general search
        return serve(BAZOS_SEARCH, {**params, "crz": offset}) if offset.isdigit() else serve(base, params)

    world.responders["bazos"] = block_each_query_once
    run(make_runner(["bazos"], world).run())

    runs = sorted(QueryRun.objects.values_list("query__text", "success"))
    assert runs == [("by category", False), ("by category", True), ("by section", False), ("by section", True)]


def test_a_discord_webhook_that_refuses_costs_no_scraping(discord, flag):
    make_query("html", "bazos")
    world = World(bazos=[items(1, 3)])

    with patch.object(DiscordSender, "send_plain", side_effect=RuntimeError("429")):
        run(make_runner(["bazos"], world).run())

    assert QueryRun.objects.get().success is True and AdDelivery.objects.count() == 3


def test_queries_are_paced_between_them_and_generated_ones_are_switched_off(discord, channel, flag):
    for text in ("one", "two", "three"):
        make_query(text, "sbazar")
    generated = make_query("generated", "sbazar", randomly_generated=True)
    world = World(sbazar=[items(1, 3)])
    pacer = RecordingPacer()

    run(make_runner(["sbazar"], world, pacer=pacer).run())

    assert pacer.waits.count(QUERY_WAIT_TIME) == 2
    generated.refresh_from_db()
    assert generated.enabled is False and not QueryRun.objects.filter(query=generated).exists()


# ---------------------------------------------------------------------------
# Filter centres
# ---------------------------------------------------------------------------

def test_a_query_filter_centre_is_geocoded_once_through_the_client_and_never_by_the_sync_helper(discord, channel, flag):
    make_query("html", "bazos", filter_location_center="110 00", filter_location_radius=20)
    make_query("html two", "bazos", filter_location_center="602 00", filter_location_radius=20)
    PostalCode.objects.create(code="60200", city="Brno", latitude=49.19, longitude=16.6)
    world = World(bazos=[[]])
    zip_requests = world.requests["bazos"]

    with patch("marketplace.geo.ensure_postal_code") as sync_helper:
        run(make_runner(["bazos"], world).run())

    asked = [dict(params)["query"] for base, params, _ in zip_requests if base.endswith("/zip.php")]
    assert asked == ["11000"], "the cached centre is not asked for again"
    assert PostalCode.objects.filter(code="11000", city="Praha 1").exists()
    sync_helper.assert_not_called()


def test_a_filter_centre_that_cannot_be_resolved_costs_nothing(discord, channel, flag):
    make_query("html", "bazos", filter_location_center="140 00", filter_location_radius=20)  # the stand-in geocoder fails it
    world = World(bazos=[items(1, 2)])

    run(make_runner(["bazos"], world).run())

    assert not PostalCode.objects.filter(code="14000").exists()
    assert QueryRun.objects.get().success is True


# ---------------------------------------------------------------------------
# Sleeping and the force-run flag
# ---------------------------------------------------------------------------

def wait_for(condition, timeout: float = 5.0):
    async def poll():
        waited = 0.0
        while not condition():
            await asyncio.sleep(0.01)
            waited += 0.01
            assert waited < timeout, "timed out waiting"
    return poll()


def test_the_force_run_flag_wakes_every_site_from_its_sleep(discord, channel, flag):
    make_query("html", "bazos")
    make_query("sbazar", "sbazar")
    world = World(bazos=[items(1, 3)], sbazar=[items(500, 3)])
    runner = make_runner(["bazos", "sbazar"], world, once=False, interval=lambda: 3600.0, force_run_poll=0.01)

    async def main():
        task = asyncio.create_task(runner.run())
        await wait_for(lambda: runner.passes == {"bazos": 1, "sbazar": 1})
        flag.touch()
        await wait_for(lambda: runner.passes == {"bazos": 2, "sbazar": 2})
        assert not flag.exists(), "the one watcher consumed it"
        runner.request_stop()
        await task

    run(main())

    assert any("Force-run flag detected" in text for text in channel.texts)
    assert QueryRun.objects.filter(query__text="html").count() == 2


def test_a_shutdown_wakes_a_sleeping_site_and_ends_the_run_without_another_pass(discord, channel, flag):
    make_query("html", "bazos")
    world = World(bazos=[items(1, 3)])
    runner = make_runner(["bazos"], world, once=False)

    async def main():
        task = asyncio.create_task(runner.run())
        await wait_for(lambda: runner.passes["bazos"] == 1)
        runner.request_stop()
        await asyncio.wait_for(task, timeout=5)

    run(main())

    assert runner.passes["bazos"] == 1


def test_the_interval_is_the_night_multiplier_times_a_draw_between_the_bounds():
    runner = AsyncScrapeRunner(["bazos"])

    with override_settings(INTERVAL_LOWER=100, INTERVAL_UPPER=300):
        with patch.object(runner.interval_multiplier, "get_current_multiplier", return_value=2.0), \
             patch.object(runner_module, "uniform", return_value=250.0) as draw:
            assert runner._next_interval() == 500.0

    draw.assert_called_once_with(100, 300)


# ---------------------------------------------------------------------------
# Shutdown during a pass
# ---------------------------------------------------------------------------

def test_a_shutdown_mid_pass_drains_the_queue_records_the_interruption_and_runs_no_further_query(discord, channel, flag):
    first = make_query("first", "bazos")
    second = make_query("second", "bazos")
    pages = chunks(items(1, 45), 20)
    world = World(bazos=pages)
    runner = make_runner(["bazos"], world)
    serve = world.responders["bazos"]

    def stop_when_page_one_is_served(base, params):
        if base.endswith("/search.php") and params["crz"] == "0":
            runner.request_stop()
        return serve(base, params)
    world.responders["bazos"] = stop_when_page_one_is_served

    run(runner.run())

    runs = list(QueryRun.objects.select_related("query"))
    assert len(runs) == 1, "the second query never started"
    assert (runs[0].query_id, runs[0].success, runs[0].error) in {(first.pk, False, "Interrupted: shutdown"), (second.pk, False, "Interrupted: shutdown")}
    assert runs[0].run_end is not None
    interrupted_query = runs[0].query
    assert AdDelivery.objects.filter(query=interrupted_query).count() == 20, "the page that was fetched was written"
    assert runner.writer is not None and runner.writer._queue.empty()
    assert not [text for text in channel.texts if "```" in text], "an interrupted pass posts no digest"


# ---------------------------------------------------------------------------
# No sites, and real signals
# ---------------------------------------------------------------------------

def test_with_no_sites_the_runner_idles_until_it_is_stopped_rather_than_exiting():
    runner = AsyncScrapeRunner([])

    async def main():
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.05)
        assert not task.done(), "a compose service that exited would restart forever"
        runner.request_stop()
        await asyncio.wait_for(task, timeout=2)

    run(main())


def test_with_no_sites_and_once_it_returns_at_once():
    run(asyncio.wait_for(AsyncScrapeRunner([], once=True).run(), timeout=2))


@pytest.mark.parametrize("signal_number", [signal.SIGTERM, signal.SIGINT])
def test_sigterm_and_sigint_stop_the_runner(signal_number):
    """Needs the main thread's loop, which is why this one does not go through `run`."""
    runner = AsyncScrapeRunner([])

    async def main():
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.05)
        os.kill(os.getpid(), signal_number)
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(main())

    assert runner.stop.is_set()


def test_the_signal_handlers_are_taken_down_again_when_the_run_ends():
    runner = AsyncScrapeRunner([], once=True)

    async def main():
        await runner.run()
        return asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)

    assert asyncio.run(main()) is False, "nothing was left installed"


def test_the_stats_line_of_a_site_pass_reports_the_loop_and_the_queue(discord, channel, flag):
    make_query("html", "bazos")
    world = World(bazos=[items(1, 3)])

    with patch.object(runner_module, "logger") as log:
        run(make_runner(["bazos"], world).run())

    stats = [call for call in log.info.call_args_list if "site pass" in call.args[0]]
    assert len(stats) == 1
    template, marketplace, seconds, queries, rows, new_ads, lag_max, lag_p95, depth = stats[0].args
    assert (marketplace, queries, rows, new_ads) == ("bazos", 1, 3, 3)
    assert depth >= 1 and lag_max >= 0 and lag_p95 >= 0 and seconds >= 0


def test_stale_database_connections_are_closed_at_the_start_of_every_pass_on_the_database_thread(closed_connections, discord, channel, flag):
    make_query("html", "bazos")
    world = World(bazos=[items(1, 2)])
    runner = make_runner(["bazos"], world, once=False, force_run_poll=0.01)
    threads: list[int] = []
    closed_connections.side_effect = lambda: threads.append(threading.get_ident())

    async def main():
        task = asyncio.create_task(runner.run())
        await wait_for(lambda: runner.passes["bazos"] == 1)
        flag.touch()
        await wait_for(lambda: runner.passes["bazos"] == 2)
        runner.request_stop()
        await task

    run(main())

    assert threads == [threading.get_ident()] * 2, "once per pass, on the thread every ORM call shares"


# ---------------------------------------------------------------------------
# What a failed query is logged as, and what a successful one saves
# ---------------------------------------------------------------------------

def failures_logged(spec_for_listing) -> tuple[list, list]:
    make_query("sbazar", "sbazar")
    inner = SITES["sbazar"].responder([items(1, 3)])
    world = World(sbazar=[items(1, 3)])

    def serve(base, params):
        return spec_for_listing(inner(base, params)) if base.endswith("/search") else inner(base, params)

    world.responders["sbazar"] = serve
    with patch.object(runner_module, "logger") as log:
        run(make_runner(["sbazar"], world).run())
    return log.warning.call_args_list, log.exception.call_args_list


def test_a_request_failure_is_logged_as_a_warning_with_its_traceback_and_anything_else_as_an_error(discord, channel, flag):
    warnings, exceptions = failures_logged(lambda spec: Spec(503, "unavailable"))
    assert [c for c in warnings if c.args[0] == "Query %s failed"] and not exceptions
    assert all(c.kwargs.get("exc_info") for c in warnings if c.args[0] == "Query %s failed")

    QueryRun.objects.all().delete()
    Query.objects.all().delete()
    warnings, exceptions = failures_logged(lambda spec: Spec(200, spec.text.replace("seo_name", "seo_nome")))
    assert [c for c in exceptions if c.args[0] == "Query %s failed"]
    assert not [c for c in warnings if c.args[0] == "Query %s failed"]


def test_a_successful_attempt_still_saves_the_query_as_the_sync_runner_does(discord, channel, flag):
    query = make_query("html", "bazos")
    world = World(bazos=[items(1, 3)])

    with patch.object(Query, "save", autospec=True, side_effect=Query.save) as save:
        run(make_runner(["bazos"], world).run())

    assert [call.args[0].pk for call in save.call_args_list if call.args[0].pk == query.pk] == [query.pk]
