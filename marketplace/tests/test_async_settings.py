"""`ASYNC_SCRAPER_SITES`: which marketplaces the async runner owns, and the old runner staying out of them.

A marketplace is scraped by exactly one runner. The setting is the whole switch. It is parsed
leniently at settings import and validated only by the two scraper commands: every process reads the
same `.env`, so a typo that raised at import would take the filter, the sender, the server and the job
cluster down with the scrapers, and notifications would stop.
"""
import importlib
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from marketplace.models import Marketplace, Query
from marketplace.scraping.aio import sites
from marketplace.scraping.aio.sites import validate_async_sites
from marketplace.scraping.query_runner import QueryRunner
from marketplace.scraping.runner import ScrapeRunner
from scraper import settings as project_settings
from scraper.settings import ASYNC_SCRAPER_SITE_CHOICES, parse_async_scraper_sites

REPO = Path(__file__).resolve().parents[2]
INVALID = "vinted,bazoss"


@pytest.mark.parametrize(("raw", "expected"), [
    ("", frozenset()),
    ("   ", frozenset()),
    ("sbazar", frozenset({"sbazar"})),
    ("bazos,sbazar", frozenset({"bazos", "sbazar"})),
    (" bazos_api , sbazar ,", frozenset({"bazos_api", "sbazar"})),
    ("sbazar,sbazar,bazos", frozenset({"sbazar", "bazos"})),
    ("vinted", frozenset({"vinted"})),
    ("bazos, Sbazar ,typo", frozenset({"bazos", "Sbazar", "typo"})),
])
def test_the_setting_is_parsed_into_a_set_of_names_and_never_refused(raw, expected):
    """Lenient on purpose: whatever is in `.env` must not stop a process that has nothing to do with it."""
    assert parse_async_scraper_sites(raw) == expected


def test_importing_settings_with_a_value_nothing_can_take_does_not_raise(monkeypatch):
    monkeypatch.setenv("ASYNC_SCRAPER_SITES", INVALID)
    try:
        reloaded = importlib.reload(project_settings)
        assert reloaded.ASYNC_SCRAPER_SITES == frozenset({"vinted", "bazoss"})
    finally:
        monkeypatch.undo()
        importlib.reload(project_settings)
    assert project_settings.ASYNC_SCRAPER_SITES == frozenset()


@pytest.mark.parametrize("names", [frozenset(), frozenset({"sbazar"}), frozenset({"bazos", "bazos_api", "sbazar"})])
def test_validation_passes_what_the_async_runner_can_take_through_unchanged(names):
    assert validate_async_sites(names) == names


@pytest.mark.parametrize("names", [{"vinted"}, {"bazos", "vinted"}, {"Sbazar"}, {"bazoss", "typo"}, {"all"}])
def test_validation_refuses_anything_else_naming_it_and_what_is_allowed(names):
    with pytest.raises(CommandError) as raised:
        validate_async_sites(frozenset(names))

    message = str(raised.value)
    assert all(name in message for name in names - ASYNC_SCRAPER_SITE_CHOICES)
    assert all(choice in message for choice in sorted(ASYNC_SCRAPER_SITE_CHOICES)), "what would have been accepted"
    assert "Vinted has no async adapter" in message


def test_the_allowed_values_are_the_marketplaces_that_have_an_adapter():
    """Adding an adapter without allowing it here (or the reverse) would be a switch that does nothing."""
    assert ASYNC_SCRAPER_SITE_CHOICES == set(sites._SITES)
    assert ASYNC_SCRAPER_SITE_CHOICES <= {m.value for m in Marketplace}
    assert Marketplace.VINTED.value not in ASYNC_SCRAPER_SITE_CHOICES


def test_by_default_the_async_runner_owns_nothing_and_logs_to_a_file_under_logs():
    assert project_settings.ASYNC_SCRAPER_SITES == frozenset()
    assert isinstance(project_settings.ASYNC_SCRAPER_SITES, frozenset)
    assert project_settings.ASYNC_SHADOW_LOG_PATH == "logs/async_shadow.jsonl"


# ---------------------------------------------------------------------------
# The old runner skips what the new one owns
# ---------------------------------------------------------------------------

def old_runner() -> ScrapeRunner:
    runner = ScrapeRunner.__new__(ScrapeRunner)
    runner.unsafe = False
    runner.discord_loggers = []
    runner.summary_senders = []
    runner.interval_multiplier = MagicMock()
    runner.ip_changer = MagicMock()
    runner.ip_changer.check_ip_local.return_value = False
    runner.zero_rows_passes = 0
    runner.zero_new_ads_passes = 0
    runner.query_failure_streaks = {}
    return runner


def make_queries(category) -> dict[str, list[Query]]:
    """Several enabled queries per marketplace, plus a disabled one, so a count can not hide a swap."""
    queries: dict[str, list[Query]] = {}
    for marketplace, count in ((Marketplace.BAZOS, 3), (Marketplace.BAZOS_API, 2), (Marketplace.SBAZAR, 2), (Marketplace.VINTED, 1)):
        queries[marketplace.value] = [
            Query.objects.create(
                text=f"{marketplace.value} {i}", marketplace=marketplace, category=category if marketplace == Marketplace.BAZOS else None,
                location_center="", location_radius=25, price_lower=0, price_upper=0, new_query=False, enabled=True,
            )
            for i in range(count)
        ]
    Query.objects.create(text="switched off", marketplace=Marketplace.SBAZAR, location_center="", location_radius=25,
                         price_lower=0, price_upper=0, new_query=False, enabled=False)
    return queries


def marketplaces_run_in_one_pass() -> list[str]:
    ran: list[tuple[str, str]] = []

    def fake_run(self):
        ran.append((self.query.marketplace, self.query.text))
        return 0

    runner = old_runner()
    with patch.object(QueryRunner, "run", fake_run), patch.object(runner, "_sleep_between_queries"):
        runner._run_pass()
    return sorted(marketplace for marketplace, _ in ran)


@pytest.mark.django_db
@pytest.mark.parametrize(("owned", "still_old"), [
    (frozenset(), ["bazos"] * 3 + ["bazos_api"] * 2 + ["sbazar"] * 2 + ["vinted"]),
    (frozenset({"sbazar"}), ["bazos"] * 3 + ["bazos_api"] * 2 + ["vinted"]),
    (frozenset({"bazos_api", "sbazar"}), ["bazos"] * 3 + ["vinted"]),
    (frozenset({"bazos", "bazos_api", "sbazar"}), ["vinted"]),
])
def test_the_old_runner_runs_only_the_queries_the_async_runner_does_not_own(category, owned, still_old):
    make_queries(category)

    with override_settings(ASYNC_SCRAPER_SITES=owned):
        assert marketplaces_run_in_one_pass() == sorted(still_old)


@pytest.mark.django_db
def test_the_old_runner_still_disables_generated_queries_of_a_marketplace_it_no_longer_runs(category):
    generated = Query.objects.create(
        text="generated", marketplace=Marketplace.SBAZAR, location_center="", location_radius=25, price_lower=0,
        price_upper=0, new_query=False, enabled=True, randomly_generated=True,
    )

    with override_settings(ASYNC_SCRAPER_SITES=frozenset({"sbazar"})):
        marketplaces_run_in_one_pass()

    generated.refresh_from_db()
    assert generated.enabled is False


# ---------------------------------------------------------------------------
# A bad value stops the two scrapers and nothing else
# ---------------------------------------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize("command", [("run_filter", "--once"), ("run_sender", "--once"), ("check",)])
def test_the_other_commands_do_not_care_what_the_setting_says(command):
    with override_settings(ASYNC_SCRAPER_SITES=frozenset({"vinted", "bazoss"})):
        call_command(*command)


class ReachedTheLoop(BaseException):
    """Not an `Exception`, so the command's restart loop cannot swallow it and sleep for a minute."""


def test_run_scraper_refuses_to_start_on_a_configuration_the_async_runner_would_refuse():
    with override_settings(ASYNC_SCRAPER_SITES=frozenset({"vinted", "bazoss"})):
        with patch("marketplace.management.commands.run_scraper.ScrapeRunner", side_effect=ReachedTheLoop):
            with pytest.raises(CommandError, match="vinted"):
                call_command("run_scraper")


@pytest.mark.parametrize("owned", [frozenset(), frozenset({"sbazar"}), frozenset({"bazos", "bazos_api", "sbazar"})])
def test_run_scraper_starts_as_before_on_an_empty_or_valid_value(owned):
    with override_settings(ASYNC_SCRAPER_SITES=owned):
        with patch("marketplace.management.commands.run_scraper.ScrapeRunner", side_effect=ReachedTheLoop):
            with pytest.raises(ReachedTheLoop):
                call_command("run_scraper")


def test_the_error_is_not_swallowed_by_the_restart_loop_so_the_process_exits_non_zero():
    """Run for real: a `CommandError` before the loop is what makes `manage.py` exit 1, and a
    container that exits is a container whose logs show why."""
    environment = {**os.environ, "ASYNC_SCRAPER_SITES": INVALID}

    finished = subprocess.run(
        [sys.executable, "manage.py", "run_scraper"], cwd=REPO, env=environment,
        capture_output=True, text=True, timeout=30,
    )

    assert finished.returncode != 0
    assert "vinted" in finished.stderr and "bazoss" in finished.stderr
    assert "Traceback" not in finished.stderr, "a configuration error, not a crash"


def test_the_same_invalid_value_leaves_a_process_that_is_not_a_scraper_able_to_start():
    environment = {**os.environ, "ASYNC_SCRAPER_SITES": INVALID}

    finished = subprocess.run(
        [sys.executable, "manage.py", "check"], cwd=REPO, env=environment, capture_output=True, text=True, timeout=120,
    )

    assert finished.returncode == 0, finished.stderr
