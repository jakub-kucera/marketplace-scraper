"""`manage.py run_scraper_async` and the compose service that runs it.

The runner itself is tested in `test_aio_runner.py`; here it is replaced where possible, and what is
checked is the wiring: which sites it is given, which flags reach it, what happens when it crashes and
that, with nothing assigned to it, it stays up instead of exiting into a restart loop.
"""
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from marketplace.management.commands import run_scraper_async as command_module

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def runner_class():
    """A stand-in `AsyncScrapeRunner` whose `run` can be scripted: an exception to raise, or a return."""
    outcomes: list = []
    built: list[MagicMock] = []

    async def run():
        outcome = outcomes.pop(0) if outcomes else None
        if isinstance(outcome, Exception):
            raise outcome

    def make(sites, **flags):
        instance = MagicMock()
        instance.sites, instance.flags = sorted(sites), flags
        instance.run = run
        built.append(instance)
        return instance

    with patch.object(command_module, "AsyncScrapeRunner", side_effect=make) as cls:
        cls.outcomes, cls.built = outcomes, built
        yield cls


@pytest.fixture(autouse=True)
def logs(tmp_path):
    with override_settings(LOG_DIRECTORY_PATH=f"{tmp_path}/"):
        yield tmp_path


# ---------------------------------------------------------------------------
# Which sites, which flags
# ---------------------------------------------------------------------------

@override_settings(ASYNC_SCRAPER_SITES=frozenset({"sbazar", "bazos"}))
def test_the_sites_default_to_the_setting_and_the_flags_default_off(runner_class):
    call_command("run_scraper_async")

    (runner,) = runner_class.built
    assert runner.sites == ["bazos", "sbazar"]
    assert runner.flags == {"unsafe": False, "once": False, "shadow": False}


@override_settings(ASYNC_SCRAPER_SITES=frozenset({"sbazar"}))
def test_sites_on_the_command_line_replace_the_setting(runner_class):
    call_command("run_scraper_async", "--sites", "bazos_api,bazos", "--once", "--shadow")

    (runner,) = runner_class.built
    assert runner.sites == ["bazos", "bazos_api"]
    assert runner.flags == {"unsafe": False, "once": True, "shadow": True}


@pytest.mark.parametrize("sites", ["vinted", "bazos,vinted", "bazoss"])
def test_a_marketplace_the_async_runner_cannot_take_is_refused_before_anything_starts(runner_class, sites):
    with pytest.raises(CommandError, match="async runner cannot take"):
        call_command("run_scraper_async", "--sites", sites)

    assert runner_class.built == []


@override_settings(ASYNC_SCRAPER_SITES=frozenset({"sbazar", "bazoss"}))
def test_a_bad_value_in_the_setting_is_refused_too_not_only_one_on_the_command_line(runner_class):
    with pytest.raises(CommandError, match="bazoss"):
        call_command("run_scraper_async")

    assert runner_class.built == []


@pytest.mark.parametrize("arguments", [[], ["--sites", "vinted,bazoss"], ["--once"], ["--unsafe"], ["--shadow"]])
def test_a_bad_value_exits_the_process_non_zero_with_the_reason_whatever_the_flags(arguments):
    """Run for real, so that nothing between `manage.py` and the check can swallow the error, the
    restart loop included, and so that the container's log shows why it stopped."""
    environment = {**os.environ, "ASYNC_SCRAPER_SITES": "bazos,vinted"}

    finished = subprocess.run(
        [sys.executable, "manage.py", "run_scraper_async", *arguments], cwd=REPO, env=environment,
        capture_output=True, text=True, timeout=30,
    )

    assert finished.returncode != 0
    assert "vinted" in finished.stderr and "Traceback" not in finished.stderr


@override_settings(ASYNC_SCRAPER_SITES=frozenset({"sbazar"}))
def test_an_empty_sites_option_means_no_sites_not_the_setting(runner_class):
    call_command("run_scraper_async", "--sites", "")

    assert runner_class.built[0].sites == []


# ---------------------------------------------------------------------------
# Crashes
# ---------------------------------------------------------------------------

def test_a_crashed_runner_is_restarted_after_a_minute_with_the_crash_written_down(runner_class, logs):
    runner_class.outcomes.extend([RuntimeError("the group fell over"), None])

    with patch.object(command_module, "sleep") as slept:
        call_command("run_scraper_async", "--sites", "sbazar")

    assert len(runner_class.built) == 2, "a fresh runner, so no half-reset state survives"
    slept.assert_called_once_with(60)
    (crash,) = [p for p in logs.iterdir() if p.is_file()]
    assert crash.read_text().startswith("RuntimeError: the group fell over")


def test_a_runner_that_returns_because_it_was_stopped_is_not_restarted(runner_class):
    with patch.object(command_module, "sleep") as slept:
        call_command("run_scraper_async", "--sites", "sbazar")

    assert len(runner_class.built) == 1
    slept.assert_not_called()


@pytest.mark.parametrize("flag", ["--unsafe", "--once"])
def test_crash_fast_and_one_pass_runs_do_not_restart(runner_class, flag):
    runner_class.outcomes.append(RuntimeError("boom"))

    with patch.object(command_module, "sleep") as slept:
        with pytest.raises(RuntimeError, match="boom"):
            call_command("run_scraper_async", "--sites", "sbazar", flag)

    slept.assert_not_called()
    assert len(runner_class.built) == 1


# ---------------------------------------------------------------------------
# Idling, with the real runner
# ---------------------------------------------------------------------------

@override_settings(ASYNC_SCRAPER_SITES=frozenset())
def test_with_no_sites_assigned_the_service_stays_up_until_it_is_told_to_stop():
    """The compose service is always started, and one that exited would restart forever."""
    started = time.monotonic()
    timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGTERM))
    timer.start()
    try:
        call_command("run_scraper_async")
    finally:
        timer.cancel()

    assert time.monotonic() - started >= 0.25, "it returned before it was stopped"


@override_settings(ASYNC_SCRAPER_SITES=frozenset())
def test_with_no_sites_and_once_it_returns_at_once():
    started = time.monotonic()

    call_command("run_scraper_async", "--once")

    assert time.monotonic() - started < 2


# ---------------------------------------------------------------------------
# The compose service
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def services():
    return yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))["services"]


def test_the_async_service_is_one_of_the_app_services_with_the_tor_environment_and_a_long_grace_period(services):
    service = services["marketplace_scraper_async"]
    scraper = services["marketplace_scraper"]

    assert service["command"] == ["python", "manage.py", "run_scraper_async"]
    assert service["stop_grace_period"] == "120s"
    assert service["init"] is True and service["restart"] == "always"
    assert service["image"] == scraper["image"] and service["env_file"] == scraper["env_file"]
    assert service["environment"] == scraper["environment"], "the same Tor and Postgres wiring as the old scraper"
    assert set(service["depends_on"]) == {"postgres", "tor_proxy"}


def test_the_site_assignment_lives_in_dot_env_not_in_the_compose_file(services):
    """One edit of `.env` and `docker compose up -d` moves a site; a value pinned here would make the
    old scraper and the new one read different answers."""
    for name in ("marketplace_scraper", "marketplace_scraper_async"):
        assert "ASYNC_SCRAPER_SITES" not in services[name]["environment"]
