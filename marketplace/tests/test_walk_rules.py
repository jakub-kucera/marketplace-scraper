"""The walk's stop rules and writes, extracted from `QueryRunner` into `marketplace/scraping/walk.py`.

These test the pieces on their own, with varied sequences rather than one repeated case.
`test_walk_characterisation.py` is the other half: the same behaviour observed through `QueryRunner`,
written and run before the extraction.
"""
from unittest.mock import patch

import pytest

from marketplace.const import MAX_NEW_ADS_NOTIFIED_PER_PASS, NEW_PRODUCT_LOAD_MAX
from marketplace.models import Ad, AdDelivery, AdStatus, Marketplace, PriceChange, PriceType, Query
from marketplace.scraping import query_runner
from marketplace.scraping import walk


def outputs(rule, steps):
    """What `observe` says for each `(topped, known)` step."""
    return [rule.observe(topped, known) for topped, known in steps]


# ---------------------------------------------------------------------------
# ExistingWalkRule
# ---------------------------------------------------------------------------

KNOWN, KNOWN_TOP, NEW, NEW_TOP = (False, True), (True, True), (False, False), (True, False)


@pytest.mark.parametrize(("streak", "steps", "expected"), [
    (1, [NEW, KNOWN], [False, True]),
    (1, [KNOWN_TOP, KNOWN_TOP, NEW_TOP, KNOWN], [False, False, False, True]),
    (3, [KNOWN, KNOWN, KNOWN], [False, False, True]),
    (3, [KNOWN, KNOWN, NEW, KNOWN, KNOWN, KNOWN], [False, False, False, False, False, True]),
    (3, [KNOWN, KNOWN, NEW_TOP, KNOWN, KNOWN, KNOWN], [False, False, False, False, False, True]),
    (3, [KNOWN, KNOWN_TOP, KNOWN, KNOWN_TOP, KNOWN], [False, False, False, False, True]),
    (2, [KNOWN_TOP, KNOWN_TOP, KNOWN_TOP, KNOWN, KNOWN], [False, False, False, False, True]),
    (5, [NEW] * 7 + [KNOWN] * 4 + [NEW] + [KNOWN] * 5, [False] * 7 + [False] * 4 + [False] + [False] * 4 + [True]),
])
def test_observe_stops_after_the_streak_of_known_non_topped_ads(streak, steps, expected):
    assert outputs(walk.ExistingWalkRule(streak), steps) == expected


def test_a_streak_of_forty_needs_forty_known_non_topped_ads_in_a_row():
    rule = walk.ExistingWalkRule(40)

    assert not any(outputs(rule, [KNOWN] * 39 + [NEW] + [KNOWN] * 39)), "an unknown ad in the middle restarts the count"
    assert rule.known_streak == 39
    assert outputs(rule, [KNOWN]) == [True], "the fortieth in a row"


def test_the_streak_is_visible_for_logging_and_resets_on_an_unknown_ad():
    rule = walk.ExistingWalkRule(9)

    outputs(rule, [KNOWN, KNOWN_TOP, KNOWN])
    assert rule.known_streak == 2
    rule.observe(False, False)

    assert rule.known_streak == 0


def test_each_walk_gets_its_own_streak():
    one, two = walk.ExistingWalkRule(2), walk.ExistingWalkRule(2)

    one.observe(False, True)

    assert two.observe(False, True) is False


# ---------------------------------------------------------------------------
# FirstRunRule
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("limit", "topped", "expected"), [
    (3, [False, False, False, False], [False, False, True, True]),
    (2, [True, True, False, False, True, False], [False, False, False, True, False, True]),
    (1, [True, False, False], [False, True, True]),
    (4, [False, True, False, True, False, False, True], [False, False, False, False, False, True, False]),
])
def test_the_first_run_stops_before_the_limit_th_non_topped_ad(limit, topped, expected):
    rule = walk.FirstRunRule(ignore_first_run=False, limit=limit)

    assert [rule.should_stop_before(t) for t in topped] == expected


def test_the_default_limit_is_the_first_run_cap_and_the_last_ad_stored_is_the_one_before_it():
    rule = walk.FirstRunRule(ignore_first_run=False)

    answers = [rule.should_stop_before(False) for _ in range(NEW_PRODUCT_LOAD_MAX)]

    assert answers == [False] * (NEW_PRODUCT_LOAD_MAX - 1) + [True]


@pytest.mark.parametrize("topped", [True, False])
def test_a_suppressed_first_run_never_stops(topped):
    rule = walk.FirstRunRule(ignore_first_run=True, limit=2)

    assert not any(rule.should_stop_before(topped) for _ in range(20))


def test_topped_ads_are_not_counted_even_when_they_far_outnumber_the_cap():
    rule = walk.FirstRunRule(ignore_first_run=False, limit=2)

    assert not any(rule.should_stop_before(True) for _ in range(500))
    assert rule.should_stop_before(False) is False
    assert rule.should_stop_before(False) is True


# ---------------------------------------------------------------------------
# is_flooding
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("so_far", "flooding"), [
    (0, False),
    (MAX_NEW_ADS_NOTIFIED_PER_PASS - 1, False),
    (MAX_NEW_ADS_NOTIFIED_PER_PASS, True),
    (MAX_NEW_ADS_NOTIFIED_PER_PASS + 1, True),
    (MAX_NEW_ADS_NOTIFIED_PER_PASS * 10, True),
])
def test_is_flooding_from_the_per_pass_cap(so_far, flooding):
    assert walk.is_flooding(so_far) is flooding


def test_the_cap_is_twenty_five_notifications():
    assert (MAX_NEW_ADS_NOTIFIED_PER_PASS - 1, MAX_NEW_ADS_NOTIFIED_PER_PASS, MAX_NEW_ADS_NOTIFIED_PER_PASS + 1) == (24, 25, 26)


# ---------------------------------------------------------------------------
# known_deliveries and existing_ads: one query, however many ids
# ---------------------------------------------------------------------------

@pytest.fixture
def other_query(query):
    return Query.objects.create(
        text="something else", marketplace=query.marketplace, location_center="", location_radius=25,
        price_lower=0, price_upper=0, new_query=False,
    )


@pytest.fixture
def shelf(query, other_query, make_ad, make_delivery):
    """Ads 101-105 known to `query`; 103 and 104 also to `other_query`; 106 only to `other_query`;
    201 is a Vinted ad whose external id collides with nothing but must never match a Bazos lookup."""
    ads = {}
    for external_id in (101, 102, 103, 104, 105, 106):
        ads[external_id] = make_ad(query, external_id)
        ads[external_id].save()
    for external_id in (101, 102, 103, 104, 105):
        make_delivery(ads[external_id], query)
    for external_id in (103, 104, 106):
        make_delivery(ads[external_id], other_query)
    vinted = make_ad(query, 105)
    vinted.marketplace = Marketplace.VINTED
    vinted.save()
    make_delivery(vinted, query)
    return ads


@pytest.mark.django_db
def test_known_deliveries_is_one_query_for_any_number_of_ids_and_carries_the_ad(query, shelf, django_assert_num_queries):
    with django_assert_num_queries(1):
        found = walk.known_deliveries(query, Marketplace.BAZOS, [101, 103, 105, 106, 999])

    with django_assert_num_queries(0):
        assert {k: v.ad.external_id for k, v in found.items()} == {101: 101, 103: 103, 105: 105}
    assert all(isinstance(key, int) for key in found)
    assert all(delivery.query_id == query.pk for delivery in found.values())


@pytest.mark.django_db
def test_known_deliveries_is_scoped_to_the_query_and_the_marketplace(query, other_query, shelf):
    mine = walk.known_deliveries(query, Marketplace.BAZOS, [103, 106])
    theirs = walk.known_deliveries(other_query, Marketplace.BAZOS, [103, 106])
    vinted = walk.known_deliveries(query, Marketplace.VINTED, [105, 101])

    assert (sorted(mine), sorted(theirs), sorted(vinted)) == ([103], [103, 106], [105])
    assert vinted[105].ad.marketplace == Marketplace.VINTED


@pytest.mark.django_db
def test_known_deliveries_accepts_any_collection_and_an_empty_one(query, shelf):
    assert sorted(walk.known_deliveries(query, Marketplace.BAZOS, {102, 104})) == [102, 104]
    assert sorted(walk.known_deliveries(query, Marketplace.BAZOS, (105,))) == [105]
    assert walk.known_deliveries(query, Marketplace.BAZOS, []) == {}


@pytest.mark.django_db
def test_known_deliveries_matches_a_string_id_the_way_the_database_column_does(query, shelf):
    assert sorted(walk.known_deliveries(query, Marketplace.BAZOS, ["101", "102"])) == [101, 102]  # type: ignore[list-item]


@pytest.mark.django_db
def test_existing_ads_is_one_query_keyed_by_external_id_across_every_query(shelf, django_assert_num_queries):
    with django_assert_num_queries(1):
        found = walk.existing_ads(Marketplace.BAZOS, [106, 101, 999, 104])

    assert sorted(found) == [101, 104, 106]
    assert found[106].pk == shelf[106].pk
    assert all(ad.marketplace == Marketplace.BAZOS for ad in found.values())
    assert walk.existing_ads(Marketplace.VINTED, [105, 106]).keys() == {105}


@pytest.mark.django_db
def test_existing_ads_of_nothing_is_empty(shelf):
    assert walk.existing_ads(Marketplace.BAZOS, []) == {}


# ---------------------------------------------------------------------------
# resolve_ad
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_resolve_ad_returns_the_stored_row_unchanged_and_says_it_was_not_created(query, make_ad):
    stored = make_ad(query, 31)
    stored.name, stored.price_raw = "Stored", "3 000 Kč"
    stored.save()
    again = make_ad(query, 31)
    again.name, again.price_raw = "Seen again", "2 000 Kč"

    ad, created = walk.resolve_ad(again)

    assert created is False
    assert ad.pk == stored.pk and ad is not again
    ad.refresh_from_db()
    assert (ad.name, ad.price_raw) == ("Stored", "3 000 Kč")
    assert Ad.objects.count() == 1


@pytest.mark.django_db
def test_resolve_ad_saves_a_new_product_and_returns_it(query, make_ad):
    product = make_ad(query, 32)

    ad, created = walk.resolve_ad(product)

    assert created is True
    assert ad is product and product.pk is not None
    assert Ad.objects.filter(external_id=32).count() == 1


@pytest.mark.django_db
def test_resolve_ad_distinguishes_marketplaces(query, make_ad):
    bazos = make_ad(query, 33)
    bazos.save()
    vinted = make_ad(query, 33)
    vinted.marketplace = Marketplace.VINTED

    ad, created = walk.resolve_ad(vinted)

    assert created is True and ad.pk != bazos.pk


def test_the_walk_module_does_no_geocoding_and_does_not_depend_on_the_runner():
    assert not hasattr(walk, "ensure_postal_code") and not hasattr(walk, "QueryRunner")


# ---------------------------------------------------------------------------
# create_delivery
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_create_delivery_makes_a_pending_one_with_no_reason(query, make_ad):
    ad = make_ad(query, 41)
    ad.save()

    created = walk.create_delivery(ad, query, flooding=False)

    delivery = AdDelivery.objects.get(ad=ad, query=query)
    assert created is True
    assert (delivery.status, delivery.filter_reason) == (AdStatus.PENDING, "")


@pytest.mark.django_db
def test_create_delivery_while_flooding_records_it_suppressed_with_the_reason(query, make_ad):
    ad = make_ad(query, 42)
    ad.save()

    created = walk.create_delivery(ad, query, flooding=True)

    delivery = AdDelivery.objects.get(ad=ad, query=query)
    assert created is True
    assert delivery.status == AdStatus.SUPPRESSED
    assert delivery.filter_reason == walk.FLOOD_SUPPRESSED_REASON
    assert "25 new ads" in walk.FLOOD_SUPPRESSED_REASON


@pytest.mark.django_db
@pytest.mark.parametrize("flooding", [True, False])
def test_create_delivery_leaves_an_existing_delivery_alone_and_says_so(query, make_ad, make_delivery, flooding):
    ad = make_ad(query, 43)
    ad.save()
    make_delivery(ad, query, status=AdStatus.SENT)

    created = walk.create_delivery(ad, query, flooding=flooding)

    assert created is False
    assert AdDelivery.objects.get(ad=ad, query=query).status == AdStatus.SENT
    assert AdDelivery.objects.filter(ad=ad, query=query).count() == 1


def test_the_flood_reason_is_still_importable_from_the_runner_module():
    assert query_runner.FLOOD_SUPPRESSED_REASON is walk.FLOOD_SUPPRESSED_REASON


# ---------------------------------------------------------------------------
# record_price_change
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_record_price_change_writes_the_row_updates_the_price_fields_and_flips_every_delivery(
    query, other_query, make_ad, make_delivery,
):
    known = make_ad(query, 51)
    known.price_raw, known.price, known.price_type, known.name = "12 000 Kč", 12000, PriceType.EXACT, "Kept"
    known.save()
    mine = make_delivery(known, query, status=AdStatus.SUPPRESSED)
    theirs = make_delivery(known, other_query, status=AdStatus.REJECTED)
    seen = make_ad(query, 51)
    seen.price_raw, seen.price, seen.price_type, seen.name = "Zdarma", 0, PriceType.FREE, "Not applied"

    walk.record_price_change(known, seen)

    change = PriceChange.objects.get(ad=known)
    assert (change.old_price, change.new_price, change.old_price_amount, change.new_price_amount) == (
        "12 000 Kč", "Zdarma", 12000, 0,
    )
    for delivery in (mine, theirs):
        delivery.refresh_from_db()
        assert delivery.status == AdStatus.PRICE_CHANGED
    known.refresh_from_db()
    assert (known.price_raw, known.price, known.price_type, known.name) == ("Zdarma", 0, PriceType.FREE, "Kept")


@pytest.mark.django_db
def test_record_price_change_logs_the_old_and_new_price_at_info(query, make_ad, make_delivery):
    known = make_ad(query, 52)
    known.price_raw = "900 Kč"
    known.save()
    make_delivery(known, query)
    seen = make_ad(query, 52)
    seen.price_raw = "800 Kč"

    with patch.object(walk.logger, "info") as info:
        walk.record_price_change(known, seen)

    assert info.call_args.args == ("Price changed for ad %d: %s -> %s", known.pk, "900 Kč", "800 Kč")


# ---------------------------------------------------------------------------
# What the async walk needed from this module
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("so_far", "limit", "flooding"), [(2, 3, False), (3, 3, True), (4, 3, True), (0, 1, False), (1, 1, True)])
def test_is_flooding_takes_the_cap_from_its_caller_when_given_one(so_far, limit, flooding):
    assert walk.is_flooding(so_far, limit) is flooding


@pytest.mark.django_db
def test_create_suppressed_delivery_makes_a_suppressed_one_with_no_reason_and_says_it_was_new(query, make_ad):
    ad = make_ad(query, 61)
    ad.save()

    created = walk.create_suppressed_delivery(ad, query)

    delivery = AdDelivery.objects.get(ad=ad, query=query)
    assert created is True
    assert (delivery.status, delivery.filter_reason) == (AdStatus.SUPPRESSED, None)


@pytest.mark.django_db
def test_create_suppressed_delivery_leaves_an_existing_delivery_alone(query, make_ad, make_delivery):
    ad = make_ad(query, 62)
    ad.save()
    make_delivery(ad, query, status=AdStatus.SENT)

    created = walk.create_suppressed_delivery(ad, query)

    assert created is False
    assert AdDelivery.objects.get(ad=ad, query=query).status == AdStatus.SENT
