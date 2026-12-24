"""What `QueryRunner`'s two walks do today, pinned before their decisions and writes were moved
into `marketplace/scraping/walk.py`.

Every test here goes through `QueryRunner` with a flat iterator as the scraper's `run_query`, the way
the older tests do, and was run against the unrefactored runner first; it passes on both sides. They
use the real constants (50 first-run ads, 25 notifications per pass) rather than patched ones, so a
boundary that moves with the constant is caught here too. Together with `test_walk_rules.py`, which
tests the extracted pieces on their own, they are the evidence that the refactor changed nothing.
"""
from unittest.mock import MagicMock, patch

import pytest
from django.db import DatabaseError

from marketplace.const import MAX_NEW_ADS_NOTIFIED_PER_PASS, NEW_PRODUCT_LOAD_MAX
from marketplace.models import Ad, AdDelivery, AdStatus, PriceChange, PriceType, Query
from marketplace.scraping.query_runner import QueryRunner

FLOOD_REASON = "not sent: more than %d new ads for this query in one pass" % MAX_NEW_ADS_NOTIFIED_PER_PASS


def runner_for(query, products, streak=None):
    runner = QueryRunner(query, MagicMock())
    if streak is not None:
        runner.scraper.dedup_break_streak = streak
    runner._patch = patch.object(runner.scraper, "run_query", return_value=iter(products))
    return runner


def run(runner, method):
    with runner._patch:
        getattr(runner, method)()


def known(make_ad, make_delivery, query, ids, topped=False):
    """Saved ads this query already has a delivery for, returned as fresh products for the walk."""
    for external_id in ids:
        ad = make_ad(query, external_id)
        ad.save()
        make_delivery(ad, query)
    return [make_ad(query, external_id, topped=topped) for external_id in ids]


def stored_ids():
    return set(Ad.objects.values_list("external_id", flat=True))


# ---------------------------------------------------------------------------
# The first-run walk: where it stops, and what it keeps
# ---------------------------------------------------------------------------

def mixed_catalog(make_ad, query, size, topped_every):
    """`size` products, every `topped_every`-th one topped, so topped ads sit among the others."""
    return [make_ad(query, i, topped=(i % topped_every == 0)) for i in range(1, size + 1)]


@pytest.mark.django_db
def test_the_first_run_stores_one_short_of_the_cap_and_every_topped_ad_before_the_stop(query, make_ad):
    query.ignore_first_run = False
    query.save()
    catalog = mixed_catalog(make_ad, query, size=90, topped_every=7)
    non_topped_seen = 0
    stop_index = None
    for index, product in enumerate(catalog):
        if not product.topped:
            non_topped_seen += 1
            if non_topped_seen == NEW_PRODUCT_LOAD_MAX:
                stop_index = index
                break
    assert stop_index is not None and any(p.topped for p in catalog[:stop_index])
    runner = runner_for(query, catalog)

    run(runner, "run_new_query")

    assert stored_ids() == {p.external_id for p in catalog[:stop_index]}
    assert sum(1 for p in catalog[:stop_index] if not p.topped) == NEW_PRODUCT_LOAD_MAX - 1
    assert catalog[stop_index].external_id not in stored_ids()
    assert runner.rows_seen_counter == stop_index + 1, "the product that stopped the walk was still seen"


@pytest.mark.django_db
@pytest.mark.parametrize(("non_topped", "stored"), [
    (NEW_PRODUCT_LOAD_MAX - 1, NEW_PRODUCT_LOAD_MAX - 1),
    (NEW_PRODUCT_LOAD_MAX, NEW_PRODUCT_LOAD_MAX - 1),
    (NEW_PRODUCT_LOAD_MAX + 1, NEW_PRODUCT_LOAD_MAX - 1),
])
def test_the_cap_is_reached_by_the_fiftieth_non_topped_ad_and_not_before(query, make_ad, non_topped, stored):
    query.ignore_first_run = False
    query.save()
    runner = runner_for(query, [make_ad(query, i) for i in range(1, non_topped + 1)])

    run(runner, "run_new_query")

    assert Ad.objects.count() == stored


@pytest.mark.django_db
def test_topped_ads_alone_never_stop_the_first_run(query, make_ad):
    query.ignore_first_run = False
    query.save()
    runner = runner_for(query, [make_ad(query, i, topped=True) for i in range(1, NEW_PRODUCT_LOAD_MAX * 2 + 1)])

    run(runner, "run_new_query")

    assert Ad.objects.count() == NEW_PRODUCT_LOAD_MAX * 2


@pytest.mark.django_db
def test_a_first_run_that_notifies_marks_the_first_ads_pending_and_the_rest_suppressed_with_the_reason(query, make_ad):
    query.ignore_first_run = False
    query.save()
    runner = runner_for(query, [make_ad(query, i) for i in range(1, NEW_PRODUCT_LOAD_MAX + 11)])

    run(runner, "run_new_query")

    pending = AdDelivery.objects.filter(query=query, status=AdStatus.PENDING)
    suppressed = AdDelivery.objects.filter(query=query, status=AdStatus.SUPPRESSED)
    assert pending.count() == MAX_NEW_ADS_NOTIFIED_PER_PASS
    assert suppressed.count() == NEW_PRODUCT_LOAD_MAX - 1 - MAX_NEW_ADS_NOTIFIED_PER_PASS
    assert set(suppressed.values_list("filter_reason", flat=True)) == {FLOOD_REASON}
    assert set(pending.values_list("filter_reason", flat=True)) == {""}
    assert runner.new_product_counter == NEW_PRODUCT_LOAD_MAX - 1
    assert runner.flood_suppressed_counter == NEW_PRODUCT_LOAD_MAX - 1 - MAX_NEW_ADS_NOTIFIED_PER_PASS
    assert query.new_query is False


@pytest.mark.django_db
def test_a_suppressed_first_run_walks_the_whole_catalog_and_notifies_nobody(query, make_ad):
    query.ignore_first_run = True
    query.save()
    size = NEW_PRODUCT_LOAD_MAX + 25
    runner = runner_for(query, [make_ad(query, i, topped=(i % 9 == 0)) for i in range(1, size + 1)])

    run(runner, "run_new_query")

    assert Ad.objects.count() == size
    deliveries = AdDelivery.objects.filter(query=query)
    assert deliveries.count() == size
    assert set(deliveries.values_list("status", flat=True)) == {AdStatus.SUPPRESSED}
    assert set(deliveries.values_list("filter_reason", flat=True)) == {None}
    assert runner.new_product_counter == 0
    assert runner.rows_seen_counter == size


# ---------------------------------------------------------------------------
# The existing-query walk: the dedup streak
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_a_streak_of_one_stops_at_the_first_known_non_topped_ad_after_handling_what_came_before(query, make_ad, make_delivery):
    products = [make_ad(query, 10), *known(make_ad, make_delivery, query, [11]), make_ad(query, 12)]
    runner = runner_for(query, products)

    run(runner, "run_existing_query")

    assert stored_ids() == {10, 11}
    assert runner.rows_seen_counter == 2


@pytest.mark.django_db
def test_known_topped_ads_neither_stop_the_walk_nor_count_toward_the_streak(query, make_ad, make_delivery):
    topped = known(make_ad, make_delivery, query, [1, 2], topped=True)
    stopper = known(make_ad, make_delivery, query, [21])
    products = [*topped, make_ad(query, 20), *stopper, make_ad(query, 22)]
    runner = runner_for(query, products)

    run(runner, "run_existing_query")

    assert stored_ids() == {1, 2, 20, 21}
    assert runner.rows_seen_counter == 4


@pytest.mark.django_db
def test_an_unknown_ad_resets_the_streak(query, make_ad, make_delivery):
    first = known(make_ad, make_delivery, query, [1, 2])
    middle = known(make_ad, make_delivery, query, [3, 4])
    last = known(make_ad, make_delivery, query, [5, 6, 7])
    products = [*first, make_ad(query, 30), *middle, make_ad(query, 31), *last, make_ad(query, 32)]
    runner = runner_for(query, products, streak=3)

    run(runner, "run_existing_query")

    assert 30 in stored_ids() and 31 in stored_ids()
    assert 32 not in stored_ids()
    assert runner.rows_seen_counter == 9, "stopped at the third known ad after the last unknown one, not before"


@pytest.mark.django_db
def test_known_topped_ads_between_known_ads_do_not_advance_the_streak(query, make_ad, make_delivery):
    plain = known(make_ad, make_delivery, query, [1, 2, 3])
    topped = known(make_ad, make_delivery, query, [4, 5], topped=True)
    products = [plain[0], topped[0], plain[1], topped[1], plain[2], make_ad(query, 40)]
    runner = runner_for(query, products, streak=3)

    run(runner, "run_existing_query")

    assert 40 not in stored_ids()
    assert runner.rows_seen_counter == 5


@pytest.mark.django_db
def test_a_streak_of_forty_needs_forty_consecutive_known_ads(query, make_ad, make_delivery):
    """Sbazar's setting: an old ad resurfacing near the top must not end the walk early."""
    streak = 40
    run_one = known(make_ad, make_delivery, query, range(1, streak))
    run_two = known(make_ad, make_delivery, query, range(100, 100 + streak - 1))
    run_three = known(make_ad, make_delivery, query, range(200, 200 + streak))
    products = [*run_one, make_ad(query, 50), *run_two, make_ad(query, 51), *run_three, make_ad(query, 52)]
    runner = runner_for(query, products, streak=streak)

    run(runner, "run_existing_query")

    assert {50, 51} <= stored_ids()
    assert 52 not in stored_ids()
    assert runner.rows_seen_counter == len(products) - 1


@pytest.mark.django_db
def test_a_price_change_is_recorded_before_the_streak_decides_to_stop(query, make_ad, make_delivery):
    existing = make_ad(query, 1)
    existing.price_raw = "1 000 Kč"
    existing.save()
    make_delivery(existing, query, status=AdStatus.SENT)
    cheaper = make_ad(query, 1)
    cheaper.price_raw = "700 Kč"
    runner = runner_for(query, [cheaper, make_ad(query, 2)])

    run(runner, "run_existing_query")

    assert PriceChange.objects.filter(ad=existing).count() == 1
    assert 2 not in stored_ids()


# ---------------------------------------------------------------------------
# A re-priced ad: exactly what is written, and to whom
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_a_price_change_updates_only_the_price_fields_and_every_delivery_of_the_ad(query, make_ad, make_delivery):
    other_query = Query.objects.create(
        text="other", marketplace=query.marketplace, location_center="", location_radius=25,
        price_lower=0, price_upper=0, new_query=False,
    )
    existing = make_ad(query, 1)
    existing.price_raw, existing.price, existing.price_type = "1 000 Kč", 1000, PriceType.EXACT
    existing.name = "Original name"
    existing.save()
    this_queries = make_delivery(existing, query, status=AdStatus.SUPPRESSED)
    the_others = make_delivery(existing, other_query, status=AdStatus.SENT)
    repriced = make_ad(query, 1)
    repriced.price_raw, repriced.price, repriced.price_type = "Dohodou", None, PriceType.NEGOTIABLE
    repriced.name = "A name the scraper saw today"
    runner = runner_for(query, [repriced])

    run(runner, "run_existing_query")

    existing.refresh_from_db()
    assert (existing.price_raw, existing.price, existing.price_type) == ("Dohodou", None, PriceType.NEGOTIABLE)
    assert existing.name == "Original name"
    change = PriceChange.objects.get(ad=existing)
    assert (change.old_price, change.new_price) == ("1 000 Kč", "Dohodou")
    assert (change.old_price_amount, change.new_price_amount) == (1000, None)
    for delivery in (this_queries, the_others):
        delivery.refresh_from_db()
        assert delivery.status == AdStatus.PRICE_CHANGED, "a SUPPRESSED delivery is un-suppressed on purpose"


@pytest.mark.django_db
def test_an_unchanged_price_writes_nothing(query, make_ad, make_delivery):
    existing = make_ad(query, 1)
    existing.save()
    delivery = make_delivery(existing, query, status=AdStatus.SENT)
    runner = runner_for(query, [make_ad(query, 1)])

    run(runner, "run_existing_query")

    delivery.refresh_from_db()
    assert delivery.status == AdStatus.SENT
    assert not PriceChange.objects.exists()


@pytest.mark.django_db
def test_a_failed_price_write_is_skipped_without_costing_the_walk_its_stopping_condition(query, make_ad, make_delivery):
    existing = make_ad(query, 1)
    existing.price_raw = "1 000 Kč"
    existing.save()
    make_delivery(existing, query)
    repriced = make_ad(query, 1)
    repriced.price_raw = "900 Kč"
    runner = runner_for(query, [repriced, make_ad(query, 2)])

    with patch.object(PriceChange.objects, "create", side_effect=DatabaseError("boom")):
        run(runner, "run_existing_query")

    assert 2 not in stored_ids()
    assert runner.rows_seen_counter == 1


# ---------------------------------------------------------------------------
# One new listing: resolving the ad, the detail fetch, the delivery
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_an_ad_another_query_already_stored_is_reused_not_updated_and_not_geocoded(query, make_ad):
    stored = make_ad(query, 1)
    stored.name, stored.price_raw, stored.location = "Stored name", "5 000 Kč", "Brno, 602 00"
    stored.save()
    again = make_ad(query, 1)
    again.name, again.price_raw, again.location = "Renamed since", "4 000 Kč", "Praha, 110 00"
    runner = QueryRunner(query, MagicMock())

    with patch("marketplace.scraping.query_runner.ensure_postal_code") as geocode:
        resolved = runner._resolve_ad(again)

    assert resolved.pk == stored.pk
    resolved.refresh_from_db()
    assert (resolved.name, resolved.price_raw, resolved.location) == ("Stored name", "5 000 Kč", "Brno, 602 00")
    assert Ad.objects.count() == 1
    geocode.assert_not_called()


@pytest.mark.django_db
def test_a_new_ad_is_saved_and_then_its_postal_code_is_geocoded_with_the_runners_session(query, make_ad):
    product = make_ad(query, 7)
    product.location = "Praha 4, 140 00"
    session = MagicMock()
    runner = QueryRunner(query, session)
    saved_when_geocoded = []

    def geocode(code, passed_session):
        saved_when_geocoded.append(Ad.objects.filter(external_id=7).exists())
        assert (code, passed_session) == ("14000", session)

    with patch("marketplace.scraping.query_runner.ensure_postal_code", side_effect=geocode) as patched:
        resolved = runner._resolve_ad(product)

    assert resolved is product and product.pk is not None
    assert saved_when_geocoded == [True]
    assert patched.call_count == 1


@pytest.mark.django_db
def test_the_detail_fetch_happens_between_saving_the_ad_and_creating_the_delivery(query, make_ad):
    query.load_full_description = True
    query.save()
    runner = QueryRunner(query, MagicMock())
    seen = []

    def load(ad):
        seen.append((Ad.objects.filter(external_id=5).exists(), AdDelivery.objects.filter(query=query).exists()))
        ad.full_description = "the description"
        return ad

    with patch.object(runner.scraper, "load_full_description", side_effect=load) as fetch:
        runner._handle_new_product(make_ad(query, 5))

    assert seen == [(True, False)]
    assert fetch.call_count == 1
    assert Ad.objects.get(external_id=5).full_description == "the description"
    assert AdDelivery.objects.get(query=query).status == AdStatus.PENDING


@pytest.mark.django_db
def test_no_detail_fetch_for_an_ad_that_already_has_a_description(query, make_ad):
    query.load_full_description = True
    query.save()
    stored = make_ad(query, 5)
    stored.full_description = "already fetched by another query"
    stored.save()
    runner = QueryRunner(query, MagicMock())

    with patch.object(runner.scraper, "load_full_description") as fetch:
        runner._handle_new_product(make_ad(query, 5))

    fetch.assert_not_called()
    assert AdDelivery.objects.filter(query=query, ad=stored).exists()


@pytest.mark.django_db
def test_handling_the_same_product_twice_creates_one_delivery_and_counts_it_once(query, make_ad):
    runner = QueryRunner(query, MagicMock())

    runner._handle_new_product(make_ad(query, 9))
    runner._handle_new_product(make_ad(query, 9))

    assert AdDelivery.objects.filter(query=query).count() == 1
    assert runner.new_product_counter == 1


@pytest.mark.django_db
def test_a_string_external_id_is_still_found_as_known(query, make_ad, make_delivery):
    """Bazos HTML hands the runner `external_id` as a string, taken from the URL; the database
    column is a number. The walk must match them, or the dedup stop never fires."""
    stored = make_ad(query, 222611649)
    stored.save()
    delivery = make_delivery(stored, query)
    product = make_ad(query, 222611649)
    product.external_id = "222611649"  # type: ignore[assignment]
    runner = QueryRunner(query, MagicMock())

    assert runner._get_known_delivery(product) == delivery
