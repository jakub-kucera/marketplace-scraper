"""The buyout admin: changelists, the history inline, the re-price action and the Buyout page."""
import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from buyout import catalog
from buyout.models import BuyoutModel, BuyoutQuote, BuyoutVariant, FlagReason, QuoteTrigger
from buyout.tests.test_catalog import MBA, WATCHED, mpcz_with_a_macbook


@pytest.fixture
def staff_client(client, db):
    user = get_user_model().objects.create_superuser("admin", "admin@example.invalid", "pw")
    client.force_login(user)
    return client


@pytest.fixture
def priced(db):
    fake = mpcz_with_a_macbook()
    with override_settings(BUYOUT_WATCHED=WATCHED):
        catalog.refresh_index(fake)
        model = BuyoutModel.objects.get(seo_name=MBA)
        catalog.price_model(fake, model)
        # One change the index flagged and one it missed, so the page has both kinds.
        fake.prices["mba-8-256-p-1"][1] = fake.prices["mba-8-256-p-1"][1].__class__("B", 13000, 15690, "mba-8-256-p-1")
        BuyoutModel.objects.filter(pk=model.pk).update(flag_reason=FlagReason.AGE)
        model.refresh_from_db()
        catalog.price_model(fake, model)
    return model


@pytest.mark.django_db
def test_the_variant_changelist_shows_current_bids_in_one_query_per_page(staff_client, priced, django_assert_max_num_queries):
    with django_assert_max_num_queries(12):
        response = staff_client.get(reverse("admin:buyout_buyoutvariant_changelist"))
    assert response.status_code == 200
    assert "13 000 Kč" in response.content.decode()


@pytest.mark.django_db
def test_the_variant_page_shows_the_price_history(staff_client, priced):
    variant = BuyoutVariant.objects.get(seo_name="mba-8-256-m-1")
    body = staff_client.get(reverse("admin:buyout_buyoutvariant_change", args=[variant.pk])).content.decode()
    assert "13 300 Kč" in body and "13 000 Kč" in body


@pytest.mark.django_db
def test_the_model_changelist_and_page_render(staff_client, priced):
    assert staff_client.get(reverse("admin:buyout_buyoutmodel_changelist")).status_code == 200
    assert staff_client.get(reverse("admin:buyout_buyoutmodel_change", args=[priced.pk])).status_code == 200


@pytest.mark.django_db
def test_the_buyout_page_reports_changes_the_index_missed(staff_client, priced):
    response = staff_client.get(reverse("admin:buyout_buyoutmodel_buyout_page"))
    body = response.content.decode()

    assert response.status_code == 200
    assert BuyoutQuote.objects.filter(trigger=QuoteTrigger.AGE).count() == 1
    assert "Missed by the index" in body
    assert "13 300 Kč → 13 000 Kč" in body


@pytest.mark.django_db
def test_the_buyout_page_renders_on_an_empty_catalogue(staff_client):
    response = staff_client.get(reverse("admin:buyout_buyoutmodel_buyout_page"))
    assert response.status_code == 200
    assert "never" in response.content.decode()


@pytest.mark.django_db
def test_reprice_now_flags_and_queues_but_does_not_price(staff_client, priced, monkeypatch):
    queued = []
    monkeypatch.setattr("buyout.admin.async_task", lambda func, **kw: queued.append(func))

    staff_client.post(reverse("admin:buyout_buyoutmodel_changelist"),
                      {"action": "reprice_now", "_selected_action": [priced.pk]})

    priced.refresh_from_db()
    assert (priced.needs_pricing, priced.flag_reason) == (True, FlagReason.MANUAL)
    assert queued == ["buyout.jobs.price_buyout_models"]
