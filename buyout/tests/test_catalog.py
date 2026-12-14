"""The daily index and the per-model re-price."""
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from buyout import catalog
from buyout.models import BuyoutModel, BuyoutQuote, BuyoutVariant, FlagReason, QuoteTrigger
from buyout.tests.fakes import FakeClient

MBA = "macbook-air-13-2022-m2-mm-123"
WATCHED = ("notebooky/apple", "gaming/*")


def mpcz_with_a_macbook():
    client = FakeClient()
    client.add_model("notebooky", "apple", MBA, 'MacBook Air 13" 2022, M2', 14000, variants=[
        ("mba-8-256-m-1", "M2 8-Core 8GB/256GB", "mba-8-256-p-1", [("A", 14000, 17390), ("B", 13300, 16590), ("C", 9300, 14090)]),
        ("mba-16-512-m-2", "M2 8-Core 16GB/512GB", "mba-16-512-p-2", [("A", 15800, 19490), ("B", 15000, 18590)]),
    ])
    client.add_model("notebooky", "lenovo", "lenovo-x1-mm-9", "Lenovo X1", 9000, variants=[
        ("x1-m-9", "i7", "x1-p-9", [("A", 9000, 11990)]),
    ])
    client.add_model("gaming", "sony", "ps5-mm-5", "PlayStation 5", 14500, variants=[
        ("ps5-slim-m-5", "5 (Slim)", "ps5-slim-p-5", [("B", 14500, 16990)]),
    ])
    return client


# ---------------------------------------------------------------------------
# watched scope
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("device_type,manufacturer,expected", [
    ("notebooky", "apple", True),
    ("notebooky", "lenovo", False),
    ("gaming", "sony", True),
    ("gaming", "nintendo", True),
    ("telefony", "apple", False),
])
def test_watched_scope_matches_pairs_and_wildcards(device_type, manufacturer, expected):
    assert catalog.is_watched(device_type, manufacturer, WATCHED) is expected


# ---------------------------------------------------------------------------
# the index
# ---------------------------------------------------------------------------

@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_first_index_creates_every_model_and_flags_only_watched_ones():
    result = catalog.refresh_index(mpcz_with_a_macbook())

    assert result.seen == 3 and result.new == 3
    flagged = set(BuyoutModel.objects.filter(needs_pricing=True).values_list("seo_name", flat=True))
    assert flagged == {MBA, "ps5-mm-5"}
    assert BuyoutModel.objects.get(seo_name=MBA).flag_reason == FlagReason.NEW
    assert BuyoutModel.objects.get(seo_name="lenovo-x1-mm-9").max_bid_czk == 9000


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED, BUYOUT_REPRICE_MAX_AGE_DAYS=7)
def test_an_unchanged_recently_priced_model_is_left_alone():
    client = mpcz_with_a_macbook()
    catalog.refresh_index(client)
    BuyoutModel.objects.update(needs_pricing=False, flag_reason="", priced_at=timezone.now())

    result = catalog.refresh_index(client)

    assert result.moved == 0 and result.flagged == 0
    assert not BuyoutModel.objects.filter(needs_pricing=True).exists()


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED, BUYOUT_REPRICE_MAX_AGE_DAYS=7)
def test_a_moved_top_bid_flags_the_model_as_index():
    client = mpcz_with_a_macbook()
    catalog.refresh_index(client)
    BuyoutModel.objects.update(needs_pricing=False, flag_reason="", priced_at=timezone.now())
    client.set_max_bid(MBA, 13600)

    result = catalog.refresh_index(client)

    model = BuyoutModel.objects.get(seo_name=MBA)
    assert result.moved == 1
    assert (model.needs_pricing, model.flag_reason, model.max_bid_czk) == (True, FlagReason.INDEX, 13600)


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED, BUYOUT_REPRICE_MAX_AGE_DAYS=7)
def test_a_moved_top_bid_on_an_unwatched_model_is_recorded_but_not_flagged():
    client = mpcz_with_a_macbook()
    catalog.refresh_index(client)
    client.set_max_bid("lenovo-x1-mm-9", 8500)

    catalog.refresh_index(client)

    lenovo = BuyoutModel.objects.get(seo_name="lenovo-x1-mm-9")
    assert (lenovo.max_bid_czk, lenovo.needs_pricing) == (8500, False)


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED, BUYOUT_REPRICE_MAX_AGE_DAYS=7)
def test_a_model_not_priced_for_longer_than_the_max_age_is_flagged_as_age():
    client = mpcz_with_a_macbook()
    catalog.refresh_index(client)
    BuyoutModel.objects.update(needs_pricing=False, flag_reason="", priced_at=timezone.now() - timedelta(days=8))

    catalog.refresh_index(client)

    assert BuyoutModel.objects.get(seo_name=MBA).flag_reason == FlagReason.AGE


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_a_model_missing_from_the_index_is_kept_and_counted_as_withdrawn():
    client = mpcz_with_a_macbook()
    catalog.refresh_index(client)
    client.remove_model("ps5-mm-5")

    result = catalog.refresh_index(client)

    assert result.withdrawn == 1
    ps5 = BuyoutModel.objects.get(seo_name="ps5-mm-5")
    assert ps5.last_seen < BuyoutModel.objects.get(seo_name=MBA).last_seen


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_the_index_costs_one_request_per_brand_plus_the_tree_walk():
    client = mpcz_with_a_macbook()
    catalog.refresh_index(client)
    kinds = [kind for kind, _ in client.calls]
    assert kinds.count("models") == 3          # notebooky/apple, notebooky/lenovo, gaming/sony
    assert "variants" not in kinds and "quotes" not in kinds


# ---------------------------------------------------------------------------
# pricing one model
# ---------------------------------------------------------------------------

def _indexed(client):
    catalog.refresh_index(client)
    return BuyoutModel.objects.get(seo_name=MBA)


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_pricing_a_new_model_discovers_variants_caches_ids_and_writes_first_quotes():
    client = mpcz_with_a_macbook()
    model = _indexed(client)

    result = catalog.price_model(client, model)

    model.refresh_from_db()
    assert (model.needs_pricing, model.flag_reason) == (False, "")
    assert model.priced_at is not None
    variant = BuyoutVariant.objects.get(seo_name="mba-8-256-m-1")
    assert variant.price_seo_name == "mba-8-256-p-1"
    assert {g: q.bid_czk for g, q in variant.current_quotes().items()} == {"A": 14000, "B": 13300, "C": 9300}
    assert set(BuyoutQuote.objects.values_list("trigger", flat=True)) == {QuoteTrigger.FIRST}
    assert result.written == 5


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_re_pricing_unchanged_prices_writes_nothing_and_uses_cached_ids():
    client = mpcz_with_a_macbook()
    model = _indexed(client)
    catalog.price_model(client, model)
    client.calls.clear()

    result = catalog.price_model(client, model)

    assert result.written == 0
    assert BuyoutQuote.objects.count() == 5
    assert not [c for c in client.calls if c[0] == "first_product"]


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_a_change_found_on_a_model_the_index_did_not_flag_is_written_as_age():
    client = mpcz_with_a_macbook()
    model = _indexed(client)
    catalog.price_model(client, model)
    client.prices["mba-16-512-p-2"][1] = client.prices["mba-16-512-p-2"][1].__class__("B", 14700, 18290, "mba-16-512-p-2")
    BuyoutModel.objects.filter(pk=model.pk).update(needs_pricing=True, flag_reason=FlagReason.AGE)
    model.refresh_from_db()

    result = catalog.price_model(client, model)

    assert result.written == 1 and result.missed_by_index == 1
    change = BuyoutQuote.objects.get(trigger=QuoteTrigger.AGE)
    assert (change.grade, change.bid_czk, change.ask_czk) == ("B", 14700, 18290)


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_a_change_on_a_model_the_index_flagged_is_written_as_index():
    client = mpcz_with_a_macbook()
    model = _indexed(client)
    catalog.price_model(client, model)
    client.prices["mba-8-256-p-1"][0] = client.prices["mba-8-256-p-1"][0].__class__("A", 13600, 16490, "mba-8-256-p-1")
    BuyoutModel.objects.filter(pk=model.pk).update(needs_pricing=True, flag_reason=FlagReason.INDEX)
    model.refresh_from_db()

    result = catalog.price_model(client, model)

    assert result.missed_by_index == 0
    assert BuyoutQuote.objects.filter(trigger=QuoteTrigger.INDEX).count() == 1


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_a_grade_that_disappears_gets_a_no_longer_offered_row():
    client = mpcz_with_a_macbook()
    model = _indexed(client)
    catalog.price_model(client, model)
    client.prices["mba-8-256-p-1"] = [q for q in client.prices["mba-8-256-p-1"] if q.grade != "C"]

    catalog.price_model(client, model)

    variant = BuyoutVariant.objects.get(seo_name="mba-8-256-m-1")
    assert "C" not in variant.current_quotes()
    assert variant.latest_quotes()["C"].bid_czk is None


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_a_stale_product_id_is_rediscovered_once():
    client = mpcz_with_a_macbook()
    model = _indexed(client)
    catalog.price_model(client, model)
    client.prices["mba-8-256-p-NEW"] = client.prices.pop("mba-8-256-p-1")
    client.products["mba-8-256-m-1"] = "mba-8-256-p-NEW"

    catalog.price_model(client, model)

    assert BuyoutVariant.objects.get(seo_name="mba-8-256-m-1").price_seo_name == "mba-8-256-p-NEW"


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_a_variant_mp_cz_stopped_listing_stops_being_a_bid_but_keeps_its_history():
    """Dropped from attr-choices means mp.cz no longer buys that configuration - today, not
    after STALE_AFTER runs out. Its real-bid rows stay as history."""
    from buyout.matching import best_match

    client = mpcz_with_a_macbook()
    model = _indexed(client)
    catalog.price_model(client, model)
    client.variant_map[MBA] = client.variant_map[MBA][:1]

    catalog.price_model(client, model)

    gone = BuyoutVariant.objects.get(seo_name="mba-16-512-m-2")
    kept = BuyoutVariant.objects.get(seo_name="mba-8-256-m-1")
    assert gone.last_seen < kept.last_seen
    assert gone.current_quotes() == {}
    assert gone.quotes.filter(bid_czk__isnull=False).count() == 2   # history is not deleted
    assert best_match("mac|air|m2_base|13|16|512") is None
    assert kept.current_quotes()


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_pricing_keys_each_variant_with_the_ad_extractors():
    """Recomputed on every re-price, so a change to the key format reaches the catalogue
    within a day instead of needing a migration."""
    client = mpcz_with_a_macbook()
    catalog.price_model(client, _indexed(client))

    assert BuyoutVariant.objects.get(seo_name="mba-8-256-m-1").spec_key == "mac|air|m2_base|13|8|256"
    assert BuyoutVariant.objects.get(seo_name="mba-16-512-m-2").spec_key == "mac|air|m2_base|13|16|512"


@pytest.mark.django_db
@override_settings(BUYOUT_WATCHED=WATCHED)
def test_a_listed_variant_mp_cz_can_no_longer_price_stops_being_a_bid():
    """Still listed in attr-choices, but no colour product and a 422 on the old id: its last
    real bids must not stay "current", or every reader compares asks against a bid mp.cz no
    longer offers - a confident wrong number instead of a neutral PASS."""
    from buyout.matching import best_match

    client = mpcz_with_a_macbook()
    model = _indexed(client)
    catalog.price_model(client, model)
    del client.prices["mba-8-256-p-1"]
    client.products["mba-8-256-m-1"] = None

    catalog.price_model(client, model)

    variant = BuyoutVariant.objects.get(seo_name="mba-8-256-m-1")
    assert variant.current_quotes() == {}
    assert {q.bid_czk for q in variant.latest_quotes().values()} == {None}
    assert best_match("mac|air|m2_base|13|8|256") is None
