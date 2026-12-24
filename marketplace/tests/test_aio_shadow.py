"""Shadow mode and `compare_shadow`.

A shadow run is the async runner pointed at a live database without being allowed to change it, so
the tests that matter count every table and compare every query row before and after, then look at
what was recorded and at what the walk was and was not allowed to request.
"""
import json
import re
from pathlib import Path
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest.mock import patch

import pytest
from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from marketplace.models import AdDelivery, AdStatus, Query, QueryRun
from marketplace.scraping.aio.shadow import (
    PASSES_TO_FIND,
    ShadowPass,
    ShadowRecorder,
    compare,
    parse_moment,
    read_shadow_log,
)
from marketplace.tests.aio_support import run
from marketplace.tests.test_aio_runner import (  # noqa: F401  (the fixtures are used through `usefixtures`)
    Channel,
    World,
    closed_connections,
    discord,
    flag,
    make_query,
    make_runner,
    wait_for,
)
from marketplace.tests.test_async_equivalence import SITES, Item, Spec, items, store
from senders.services.discord_sender import DiscordSender

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("discord", "flag", "closed_connections")]

T0 = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)


def table_sizes() -> dict[str, int]:
    return {model._meta.label: model._base_manager.count() for model in apps.get_models()}


def query_rows() -> list[dict]:
    return list(Query.objects.order_by("pk").values())


@pytest.fixture
def posted():
    """Everything that reaches a Discord webhook."""
    channel = Channel()
    with patch.object(DiscordSender, "send_plain", autospec=True, side_effect=channel.record):
        yield channel


@pytest.fixture
def shadow_log(tmp_path):
    path = tmp_path / "shadow.jsonl"
    with override_settings(ASYNC_SHADOW_LOG_PATH=str(path)):
        yield path


def lines(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# ---------------------------------------------------------------------------
# A shadow run changes nothing
# ---------------------------------------------------------------------------

def world_to_shadow():
    """An existing query that will stop on a known ad, a new one, a generated one, and Discord rows."""
    html = make_query("html", "bazos", load_full_description=True, filter_location_center="110 00", filter_location_radius=20)
    for item in items(1, 2):
        store(SITES["bazos"], item, html)
    make_query("brand new", "bazos_api", new_query=True, ignore_first_run=False)
    make_query("generated", "sbazar", randomly_generated=True)
    return html


def test_a_shadow_run_writes_no_row_to_any_table_and_leaves_every_query_as_it_was(shadow_log, posted):
    world_to_shadow()
    pages = [[*items(101, 3), *items(1, 2), *items(103, 1)]]
    world = World(bazos=pages, bazos_api=[items(500, 25)], sbazar=[items(600, 3)])
    before_tables, before_queries = table_sizes(), query_rows()

    run(make_runner(["bazos", "bazos_api", "sbazar"], world, shadow=True).run())

    assert table_sizes() == before_tables
    assert query_rows() == before_queries, "not even `randomly_generated` was acted on, nor a new query marked old"
    assert not QueryRun.objects.exists()
    assert {entry["site"] for entry in lines(shadow_log)} == {"bazos", "bazos_api", "sbazar"}, "the passes really ran"
    assert posted.posts == [], "nothing is posted to Discord, whatever the rows say"


def test_a_shadow_walk_requests_listing_pages_only_not_geocodes_and_not_details(shadow_log):
    world_to_shadow()
    world = World(bazos=[[*items(101, 4), *items(1, 1)]], bazos_api=[[]], sbazar=[[]])

    run(make_runner(["bazos"], world, shadow=True).run())

    asked = {base for base, _, _ in world.requests["bazos"]}
    assert asked == {"https://bazos.cz/search.php"}, "a geocode or a detail fetch is traffic the shadow adds for nothing"


def test_the_shadow_walk_stops_where_the_live_data_says_it_would(shadow_log):
    world_to_shadow()
    page_one = [*items(101, 2), *items(1, 1), *items(103, 2)]
    world = World(bazos=[page_one, items(200, 3)], bazos_api=[[]], sbazar=[[]])

    run(make_runner(["bazos"], world, shadow=True).run())

    (line,) = [entry for entry in lines(shadow_log) if entry["site"] == "bazos"]
    assert line["external_ids"] == [i.id for i in page_one], "the whole page is recorded, past the stop"
    assert len([r for r in world.requests["bazos"] if r[0].endswith("/search.php")]) == 1, "the second page was never asked for"


# ---------------------------------------------------------------------------
# What it records
# ---------------------------------------------------------------------------

def test_one_json_line_is_appended_per_site_query_and_pass(shadow_log):
    first, second = make_query("one", "bazos"), make_query("two", "bazos")
    world = World(bazos=[items(1, 3)])
    # A short first sleep and then a long one: exactly two passes before the stop.
    intervals = iter([0.01])
    runner = make_runner(["bazos"], world, shadow=True, once=False, interval=lambda: next(intervals, 3600.0))

    async def main():
        import asyncio
        task = asyncio.create_task(runner.run())
        await wait_for(lambda: runner.passes["bazos"] == 2)
        runner.request_stop()
        await task

    run(main())

    entries = lines(shadow_log)
    assert len(entries) == 4, "two queries, two passes, appended rather than overwritten"
    assert {e["query_id"] for e in entries} == {first.pk, second.pk}
    assert all(set(e) == {"site", "query_id", "pass_started_at", "external_ids"} and e["site"] == "bazos" for e in entries)
    assert all(e["external_ids"] == [1, 2, 3] for e in entries)
    starts = [parse_moment(e["pass_started_at"]) for e in entries]
    assert all(start.tzinfo is not None for start in starts) and sorted(starts) == starts


def test_a_shadow_run_leaves_the_force_run_flag_to_the_live_runner(shadow_log):
    """Every service bind-mounts the checkout, so the flag file is shared: a shadow process that
    consumed it would swallow a button press meant for the live scraper running beside it."""
    make_query("one", "bazos")
    world = World(bazos=[items(1, 3)])
    runner = make_runner(["bazos"], world, shadow=True, once=False, interval=lambda: 3600.0, force_run_poll=0.01)
    flag_path = Path(settings.FORCE_RUN_FLAG_PATH)

    async def main():
        import asyncio
        task = asyncio.create_task(runner.run())
        await wait_for(lambda: runner.passes["bazos"] == 1)
        flag_path.touch()
        await asyncio.sleep(0.2)  # twenty polls of a watcher, if one were running
        seen = flag_path.exists(), runner.passes["bazos"]
        runner.request_stop()
        await task
        return seen

    still_there, passes = run(main())
    assert still_there, "the shadow run deleted the live runner's force-run flag"
    assert passes == 1, "the shadow run woke early on a flag that was not meant for it"


def test_a_blocked_attempt_records_nothing_and_the_retry_that_works_records_its_ids(shadow_log):
    make_query("html", "bazos")
    world = World(bazos=[items(1, 4)])
    world.use_tor = True
    serve = world.responders["bazos"]
    blocks: list[int] = []

    def blocked_once(base, params):
        if base.endswith("/search.php") and not blocks:
            blocks.append(1)
            return Spec(403, "<H1>Forbidden</H1> IP: 37.114.63.5")
        return serve(base, params)

    world.responders["bazos"] = blocked_once
    run(make_runner(["bazos"], world, shadow=True).run())

    (line,) = lines(shadow_log)
    assert line["external_ids"] == [1, 2, 3, 4] and blocks == [1]


def test_a_failed_query_leaves_no_line(shadow_log):
    make_query("sbazar", "sbazar")
    world = World(sbazar=[items(1, 3)])
    inner = world.responders["sbazar"]
    world.responders["sbazar"] = lambda base, params: Spec(503, "down") if base.endswith("/search") else inner(base, params)

    run(make_runner(["sbazar"], world, shadow=True).run())

    assert lines(shadow_log) == []


def test_the_recorder_creates_its_directory_and_writes_ids_as_plain_numbers(tmp_path):
    path = tmp_path / "logs" / "deeper" / "shadow.jsonl"

    run(ShadowRecorder(path).record("sbazar", 7, T0, [3, 1, 2]))

    assert lines(path) == [{"site": "sbazar", "query_id": 7, "pass_started_at": T0.isoformat(), "external_ids": [3, 1, 2]}]


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------

def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def shadow_pass(site: str, query: Query, minutes: int, ids: set[int]) -> ShadowPass:
    return ShadowPass(site, query.pk, at(minutes), frozenset(ids))


def delivered(query: Query, external_id: int, minutes: int, *, status=AdStatus.PENDING, reason=None, marketplace="bazos"):
    item = Item(external_id, f"Ad {external_id}", 1000, False, "Praha 1", "110 00", 0, 0, "ok")
    delivery_site = SITES[marketplace]
    store(delivery_site, item, query, status=status)
    AdDelivery.objects.filter(ad__external_id=external_id, query=query).update(created=at(minutes), filter_reason=reason)


def test_an_ad_is_seen_if_either_of_the_next_two_shadow_passes_has_it(shadow_log):
    q = make_query("a", "bazos")
    for external_id, minutes in ((1, 5), (2, 5), (3, 5), (5, 5)):
        delivered(q, external_id, minutes)
    passes = [shadow_pass("bazos", q, 10, {1, 2}), shadow_pass("bazos", q, 40, {2, 3}), shadow_pass("bazos", q, 70, {4, 5})]

    (report,) = compare(passes, at(0))

    assert (report.hits, len(report.misses), report.pending) == (3, 1, 0)
    assert [m.external_id for m in report.misses] == [5], "ad 5 only turned up in a third pass, which is too late"
    assert report.misses[0].passes_checked == (at(10), at(40))
    assert report.recall == 0.75


def test_an_ad_with_fewer_than_two_later_passes_and_no_sighting_is_pending_not_missed(shadow_log):
    q = make_query("a", "bazos")
    delivered(q, 1, 60)
    delivered(q, 2, 60)
    passes = [shadow_pass("bazos", q, 10, {3}), shadow_pass("bazos", q, 70, {1})]

    (report,) = compare(passes, at(0))

    assert (report.hits, len(report.misses), report.pending) == (1, 0, 1)


def test_an_ad_the_shadow_saw_before_the_live_runner_stored_it_is_seen(shadow_log):
    q = make_query("a", "bazos")
    delivered(q, 1, 60)
    passes = [shadow_pass("bazos", q, 10, {1}), shadow_pass("bazos", q, 70, set()), shadow_pass("bazos", q, 100, set())]

    (report,) = compare(passes, at(0))

    assert (report.hits, report.misses) == (1, [])


def live_pass(query: Query, minutes: int, first_id: int, count: int, *, spacing_seconds: int = 1) -> None:
    """One successful pass of the live runner that stored `count` ads, newest first."""
    for position in range(count):
        delivered(query, first_id + position, minutes)
        AdDelivery.objects.filter(ad__external_id=first_id + position, query=query).update(
            created=at(minutes) + timedelta(seconds=position * spacing_seconds))
    QueryRun.objects.create(query=query, run_start=at(minutes) - timedelta(seconds=5),
                            run_end=at(minutes) + timedelta(seconds=count * spacing_seconds + 5))


def test_ads_below_the_page_a_shadow_walk_stops_on_are_reported_apart_from_misses(shadow_log):
    """The live runner has stored page 1 by then, so the shadow meets a known ad there and stops."""
    q = make_query("a", "bazos")
    live_pass(q, 5, first_id=1, count=30)
    first_page = set(range(1, 21))
    passes = [shadow_pass("bazos", q, 10, first_page), shadow_pass("bazos", q, 40, first_page)]

    (report,) = compare(passes, at(0))

    assert (report.hits, len(report.misses), report.out_of_reach) == (20, 0, 10)
    assert report.recall == 1.0


def test_ads_stored_since_push_older_ones_out_of_reach(shadow_log):
    q = make_query("a", "bazos")
    live_pass(q, 5, first_id=1, count=12)
    live_pass(q, 20, first_id=101, count=15)
    page = set(range(101, 116)) | set(range(1, 6))
    passes = [shadow_pass("bazos", q, 30, page), shadow_pass("bazos", q, 60, page)]

    (report,) = compare(passes, at(0))

    assert (report.hits, len(report.misses), report.out_of_reach) == (20, 0, 7)


def test_an_ad_the_shadow_should_have_reached_is_still_a_miss(shadow_log):
    q = make_query("a", "bazos")
    live_pass(q, 5, first_id=1, count=30)
    dropped_rows = set(range(1, 21)) - {7, 20}
    passes = [shadow_pass("bazos", q, 10, dropped_rows), shadow_pass("bazos", q, 40, dropped_rows)]

    (report,) = compare(passes, at(0))

    assert [m.external_id for m in report.misses] == [7, 20], "a pass that read a short page does not excuse itself"
    assert report.out_of_reach == 10


def test_one_pass_that_could_have_reached_the_ad_makes_it_a_miss(shadow_log):
    q = make_query("a", "bazos")
    live_pass(q, 5, first_id=1, count=30)
    passes = [shadow_pass("bazos", q, 10, set(range(1, 21))), shadow_pass("bazos", q, 40, set(range(1, 26)) | set(range(900, 915)))]

    (report,) = compare(passes, at(0))

    assert [m.external_id for m in report.misses] == [26, 27, 28, 29, 30]


def test_an_ad_no_recorded_live_pass_explains_is_a_miss(shadow_log):
    q = make_query("a", "bazos")
    live_pass(q, 5, first_id=1, count=30)
    QueryRun.objects.all().delete()
    passes = [shadow_pass("bazos", q, 10, set(range(1, 21))), shadow_pass("bazos", q, 40, set(range(1, 21)))]

    (report,) = compare(passes, at(0))

    assert (len(report.misses), report.out_of_reach) == (10, 0)


def test_ads_stored_before_since_and_first_run_suppressions_are_not_counted(shadow_log):
    q = make_query("a", "bazos")
    delivered(q, 1, -60)
    delivered(q, 2, 5, status=AdStatus.SUPPRESSED, reason=None)
    delivered(q, 3, 5, status=AdStatus.SUPPRESSED, reason="not sent: more than 25 new ads for this query in one pass")
    passes = [shadow_pass("bazos", q, 10, set()), shadow_pass("bazos", q, 40, set())]

    (report,) = compare(passes, at(0))

    assert (report.hits, [m.external_id for m in report.misses]) == (0, [3]), "only the flood-suppressed ad was ever expected"


def test_other_queries_deliveries_and_other_sites_are_kept_apart(shadow_log):
    a, b = make_query("a", "bazos"), make_query("b", "sbazar")
    delivered(a, 1, 5)
    delivered(b, 2, 5, marketplace="sbazar")
    passes = [
        shadow_pass("bazos", a, 10, {1}), shadow_pass("bazos", a, 40, {1}),
        shadow_pass("sbazar", b, 10, set()), shadow_pass("sbazar", b, 40, set()),
    ]

    reports = compare(passes, at(0))
    only_sbazar = compare(passes, at(0), site="sbazar")

    assert [(r.site, r.query_id, r.hits, len(r.misses)) for r in reports] == [("bazos", a.pk, 1, 0), ("sbazar", b.pk, 0, 1)]
    assert [(r.site, len(r.misses)) for r in only_sbazar] == [("sbazar", 1)]


def test_a_query_with_nothing_judged_has_no_recall_rather_than_a_perfect_one(shadow_log):
    q = make_query("a", "bazos")

    (report,) = compare([shadow_pass("bazos", q, 10, {1})], at(0))

    assert report.recall is None and PASSES_TO_FIND == 2


def test_a_log_line_that_was_cut_short_is_skipped_and_the_rest_read(tmp_path):
    path = tmp_path / "shadow.jsonl"
    good = json.dumps({"site": "bazos", "query_id": 3, "pass_started_at": "2026-12-22T03:10:00", "external_ids": [1, 2]})
    path.write_text(good + "\n" + '{"site": "bazos", "query_id": 3, "pass_star' + "\n\n" + good + "\n")

    passes = read_shadow_log(path)

    assert len(passes) == 2 and passes[0].started_at == datetime(2026, 12, 22, 3, 10, tzinfo=timezone.utc)
    assert read_shadow_log(tmp_path / "missing.jsonl") == []


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------

def run_command(*args: str) -> str:
    out = StringIO()
    call_command("compare_shadow", *args, stdout=out)
    return out.getvalue()


def test_compare_shadow_prints_recall_per_site_and_per_query_and_lists_the_miss(shadow_log):
    a, b = make_query("thinkpad", "bazos"), make_query("rtx", "sbazar")
    delivered(a, 1, 5)
    delivered(a, 2, 5)
    delivered(a, 5, 5)
    delivered(b, 9, 5, marketplace="sbazar")
    recorder = ShadowRecorder(shadow_log)
    for site, query, minutes, ids in (("bazos", a, 10, [1, 2]), ("bazos", a, 40, [2]), ("sbazar", b, 12, [9]), ("sbazar", b, 42, [])):
        run(recorder.record(site, query.pk, at(minutes), ids))

    output = run_command("--since", T0.isoformat())

    assert re.search(r"^bazos +recall 66\.7%   2 seen, 1 missed, 0 pending, 0 out of reach$", output, re.M)
    assert re.search(r"^sbazar +recall 100\.0%   1 seen, 0 missed, 0 pending, 0 out of reach$", output, re.M)
    assert f"query {a.pk}" in output and "thinkpad" in output and f"query {b.pk}" in output
    assert "Missed" in output and f"bazos query {a.pk} ad 5, stored" in output
    assert "ad 1," not in output and "ad 9," not in output, "only the miss is listed"

    only_sbazar = run_command("--since", T0.isoformat(), "--site", "sbazar")
    assert "bazos " not in only_sbazar.split("\n", 2)[2] and "Missed" not in only_sbazar


def test_compare_shadow_reads_a_time_with_no_zone_as_utc_and_refuses_one_that_is_not_a_time(shadow_log):
    q = make_query("a", "bazos")
    delivered(q, 1, 5)
    run(ShadowRecorder(shadow_log).record("bazos", q.pk, at(10), [1]))

    assert "1 seen" in run_command("--since", "2026-12-22T00:00:00")
    with pytest.raises(CommandError, match="ISO datetime"):
        run_command("--since", "yesterday")


def test_compare_shadow_says_so_when_there_is_nothing_to_compare(tmp_path):
    output = run_command("--since", T0.isoformat(), "--path", str(tmp_path / "none.jsonl"))

    assert "No shadow passes" in output and "run_scraper_async --shadow" in output


def test_compare_shadow_changes_nothing(shadow_log):
    q = make_query("a", "bazos")
    delivered(q, 1, 5)
    run(ShadowRecorder(shadow_log).record("bazos", q.pk, at(10), [1]))
    before = table_sizes()

    run_command("--since", T0.isoformat())

    assert table_sizes() == before
