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


@pytest.mark.django_db
def test_the_ad_page_shows_the_bid_for_a_linked_ad(staff_client, catalog_variant, make_ad):
    from buyout.matching import link_ad

    catalog_variant("telefony", "Apple iPhone 15 Pro, 128GB", {"A": (10400, 14290), "B": (9200, 12690)})
    ad = make_ad("iPhone 15 Pro 128GB", 8700)
    link_ad(ad)

    body = staff_client.get(reverse("admin:bazos_ad_change", args=[ad.pk])).content.decode()

    assert "iPhone 15 Pro 128GB" in body
    assert "B 9 200 Kč" in body and "500 Kč under" in body


@pytest.mark.django_db
def test_the_match_action_links_the_selected_ads(staff_client, make_ad):
    from buyout.models import BuyoutLink

    ads = [make_ad("iPhone 15 Pro 128GB", 8700), make_ad("Kolo Author 29", 5000)]
    staff_client.post(reverse("admin:bazos_ad_changelist"),
                      {"action": "match_to_buyout", "_selected_action": [a.pk for a in ads]})

    links = {link.ad_id: link for link in BuyoutLink.objects.all()}
    assert links[ads[0].pk].spec_key == "iphone|15|pro|128"
    assert links[ads[1].pk].declined_reason
