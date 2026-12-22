"""The scheduled index and the chunked, self-re-enqueueing re-price."""
from datetime import time
from unittest.mock import Mock

import pytest
from django.test import override_settings
from django_q.models import Schedule

from buyout import jobs
from buyout.apps import BuyoutConfig
from buyout.models import BuyoutModel, BuyoutQuote
from buyout.tests.fakes import FakeClient
from buyout.tests.test_catalog import WATCHED, mpcz_with_a_macbook


@pytest.fixture(autouse=True)
def buyout_enabled(settings):
    settings.BUYOUT_ENABLED = True


@pytest.fixture
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(jobs, "async_task", lambda func, **kw: calls.append((func, kw)))
    return calls


@pytest.fixture
def fake(monkeypatch):
    client = mpcz_with_a_macbook()
    monkeypatch.setattr(jobs, "MpczClient", lambda: client)
    return client


@pytest.fixture
def schedules(monkeypatch):
    """`ready()` already ran under whatever the developer's `.env` says, so registration is
    replayed into an empty registry."""
    registry: dict = {}
    monkeypatch.setattr("marketplace.jobs.SCHEDULES", registry)
    return registry


def test_the_index_is_scheduled_daily_at_seven_when_enabled(schedules):
    BuyoutConfig._register_schedule()

    spec = schedules["refresh-buyout-index"]
    assert (spec.func, spec.schedule_type, spec.at) == (jobs.REFRESH_BUYOUT_INDEX, Schedule.DAILY, time(7, 0))


def test_nothing_is_scheduled_when_disabled(schedules, settings):
    settings.BUYOUT_ENABLED = False

    BuyoutConfig._register_schedule()

    assert schedules == {}


@pytest.mark.django_db
@pytest.mark.parametrize("task", [jobs.refresh_buyout_index, jobs.price_buyout_models])
def test_a_disabled_task_sends_and_queues_nothing(task, settings, queued, monkeypatch):
    """A `Schedule` row outlives the setting, and the admin can enqueue both tasks, so the
    tasks themselves have to refuse. A flagged model is what gives the re-price work to do."""
    client = Mock(side_effect=mpcz_with_a_macbook)
    monkeypatch.setattr(jobs, "MpczClient", client)
    settings.BUYOUT_WATCHED = WATCHED
    settings.BUYOUT_PRICING_CHUNK_SIZE = 1
    jobs.refresh_buyout_index()
    assert BuyoutModel.objects.filter(needs_pricing=True).count() == 2
    client.reset_mock()
    queued.clear()
    settings.BUYOUT_ENABLED = False

    result = task()

    assert "disabled" in result
    client.assert_not_called()
    assert queued == []
    assert BuyoutModel.objects.filter(needs_pricing=True).count() == 2


@pytest.mark.parametrize("dotted", [jobs.REFRESH_BUYOUT_INDEX, jobs.PRICE_BUYOUT_MODELS])
def test_task_paths_resolve(dotted):
    """django-q2 stores the path as a string; a rename must fail here, not in a worker."""
    from django.utils.module_loading import import_string

    assert callable(import_string(dotted))


def test_both_jobs_are_offered_on_the_run_a_job_page():
    from marketplace.jobs import JOB_CATALOG

    assert {jobs.REFRESH_BUYOUT_INDEX, jobs.PRICE_BUYOUT_MODELS} <= set(JOB_CATALOG)


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_the_index_queues_pricing_when_it_flagged_something(fake, queued):
    result = jobs.refresh_buyout_index()

    assert "2 flagged" in result
    assert queued == [(jobs.PRICE_BUYOUT_MODELS, {})]


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=())
def test_the_index_queues_nothing_when_nothing_is_watched(fake, queued):
    jobs.refresh_buyout_index()
    assert queued == []


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED, BUYOUT_PRICING_CHUNK_SIZE=1)
def test_pricing_works_one_chunk_and_queues_the_next(fake, queued):
    jobs.refresh_buyout_index()
    queued.clear()

    result = jobs.price_buyout_models(rounds_left=5)

    assert BuyoutModel.objects.filter(needs_pricing=True).count() == 1
    assert queued == [(jobs.PRICE_BUYOUT_MODELS, {"rounds_left": 4})]
    assert "next chunk queued" in result


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_pricing_stops_when_nothing_is_left(fake, queued):
    jobs.refresh_buyout_index()
    queued.clear()

    result = jobs.price_buyout_models()

    assert not BuyoutModel.objects.filter(needs_pricing=True).exists()
    assert BuyoutQuote.objects.exists()
    assert queued == [] and "done" in result


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED, BUYOUT_PRICING_CHUNK_SIZE=1)
def test_pricing_stops_when_the_round_budget_is_spent(fake, queued):
    jobs.refresh_buyout_index()
    queued.clear()

    result = jobs.price_buyout_models(rounds_left=1)

    assert queued == [] and "round budget" in result


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_one_failing_model_does_not_stop_the_rest(fake, queued):
    jobs.refresh_buyout_index()
    fake.fail_models.add("ps5-mm-5")

    result = jobs.price_buyout_models()

    assert "1 failed" in result
    assert BuyoutModel.objects.get(seo_name="ps5-mm-5").needs_pricing is True
    assert BuyoutModel.objects.get(seo_name="macbook-air-13-2022-m2-mm-123").needs_pricing is False


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_a_chunk_where_nothing_could_be_priced_is_a_red_row(fake, queued):
    """Swallowing it would turn an unreachable mp.cz into a green row - the one thing a
    run log must never do."""
    jobs.refresh_buyout_index()
    fake.fail_models.update({"ps5-mm-5", "macbook-air-13-2022-m2-mm-123"})

    with pytest.raises(RuntimeError, match="no model could be priced"):
        jobs.price_buyout_models()


@pytest.mark.django_db
def test_pricing_with_nothing_flagged_is_a_quiet_green_row(queued, monkeypatch):
    monkeypatch.setattr(jobs, "MpczClient", lambda: FakeClient())
    assert jobs.price_buyout_models() == "nothing to price"
    assert queued == []


@pytest.mark.parametrize("module", ["admin.py", "filters.py", "jobs.py", "models.py", "digest/collect.py",
                                    "digest/render.py"])
def test_marketplace_imports_nothing_from_buyout(module):
    """The dependency points inward: deleting this app must break nothing in the pipeline."""
    from refprice.tests.import_direction import modules_imported_by

    assert "buyout" not in modules_imported_by(module)
