"""The below-the-bid floor: the check, the opt-in rule, the digest section and the report."""
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from buyout import floor
from buyout.models import BuyoutLink
from buyout.rules import BuyoutFloorRule
from marketplace.filters import FilterResult
from marketplace.models import Ad, AdDelivery, AdStatus, Category, Query, Section

IP15P = "Apple iPhone 15 Pro, 128GB"
IP14 = "Apple iPhone 14, 128GB"


@pytest.fixture
def iphone_bids(catalog_variant):
    catalog_variant("telefony", IP15P, {"A": (10400, 14290), "B": (9200, 12690)})
    catalog_variant("telefony", IP14, {"A": (7700, 9990), "B": (6000, 8790)})


@pytest.fixture
def query(db):
    section = Section.objects.create(name="Mobil", bazos_id="MO", url="mobil")
    category = Category.objects.create(name="Telefony", url="telefony", bazos_id=11, section=section)
    return Query.objects.create(text="iphone", category=category, price_lower=0, price_upper=0,
                                filter_rule_names=["buyout_floor"])


def deliver(ad, query, status=AdStatus.PENDING):
    return AdDelivery.objects.create(ad=ad, query=query, status=status)


# ---------------------------------------------------------------------------
# the check
# ---------------------------------------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize("price,under", [
    (8200, True),     # exactly bid - margin
    (8201, False),    # one crown short of the margin
    (7000, True),
    (9500, False),    # above the bid
])
def test_under_means_at_least_the_margin_below_the_bid(iphone_bids, make_ad, price, under):
    check = floor.check_floor(make_ad("iPhone 15 Pro 128GB", price))
    assert (check.bid, check.margin, check.under) == (9200, 1000, under)
    assert check.gap == 9200 - price


@pytest.mark.django_db
@override_settings(BUYOUT_FLOOR_GRADE="A", BUYOUT_FLOOR_MARGIN_CZK=0)
def test_grade_and_margin_come_from_settings(iphone_bids, make_ad):
    check = floor.check_floor(make_ad("iPhone 15 Pro 128GB", 10000))
    assert (check.grade, check.bid, check.under) == ("A", 10400, True)


@pytest.mark.django_db
@pytest.mark.parametrize("title,price", [
    ("iPhone 15 Pro 128GB", None),            # "Dohodou" - no number to compare
    ("iPhone 13 mini 128GB", 3000),           # nothing in the catalogue fits
    ("Kolo Author 29", 3000),                 # not a device
    ("iPhone 15 Pro 128GB rozbitý", 3000),    # damaged: the bid is for working units
])
def test_no_verdict_when_there_is_nothing_to_compare(iphone_bids, make_ad, title, price):
    assert floor.check_floor(make_ad(title, price)) is None


@pytest.mark.django_db
def test_checking_can_leave_a_link_or_stay_read_only(iphone_bids, make_ad):
    ad = make_ad("iPhone 15 Pro 128GB", 8000)
    floor.check_floor(ad, persist=False)
    assert not BuyoutLink.objects.exists()
    floor.check_floor(ad)
    assert BuyoutLink.objects.get().ad == ad


# ---------------------------------------------------------------------------
# the rule
# ---------------------------------------------------------------------------

def test_the_rule_is_registered_opt_in_like_price_model():
    from marketplace.filters import DEFAULT_RULE_NAMES, OPT_IN_RULE_NAMES, RULE_REGISTRY

    assert "buyout_floor" in RULE_REGISTRY
    assert "buyout_floor" in OPT_IN_RULE_NAMES and "buyout_floor" not in DEFAULT_RULE_NAMES


@pytest.mark.django_db
def test_in_shadow_mode_the_rule_has_no_opinion(iphone_bids, make_ad, query):
    """The default. It still links the ad, so the digest has something to read."""
    delivery = deliver(make_ad("iPhone 15 Pro 128GB", 9900), query)
    assert BuyoutFloorRule().apply(delivery) == (FilterResult.PASS, None)
    assert BuyoutLink.objects.filter(ad=delivery.ad).exists()


@pytest.mark.django_db
@override_settings(BUYOUT_FLOOR_SHADOW_MODE=False)
def test_live_it_rejects_what_is_not_under_the_bid_and_says_by_how_much(iphone_bids, make_ad, query):
    result, reason = BuyoutFloorRule().apply(deliver(make_ad("iPhone 15 Pro 128GB", 9900), query))
    assert result == FilterResult.REJECT and reason is not None
    assert "9 900 Kč" in reason and "B bid 9 200 Kč" in reason and "8 200 Kč" in reason


@pytest.mark.django_db
@override_settings(BUYOUT_FLOOR_SHADOW_MODE=False)
def test_live_it_lets_an_under_the_bid_ad_through(iphone_bids, make_ad, query):
    assert BuyoutFloorRule().apply(deliver(make_ad("iPhone 15 Pro 128GB", 8000), query)) == (FilterResult.PASS, None)


@pytest.mark.django_db
@override_settings(BUYOUT_FLOOR_SHADOW_MODE=False)
def test_live_it_is_neutral_when_it_cannot_judge(iphone_bids, make_ad, query):
    """Every uncertain path is PASS, as with price_model - and, as with price_model, that
    means an alert query using it alone would pass everything it cannot judge."""
    for title, price in (("Kolo Author 29", 3000), ("iPhone 13 mini 128GB", 3000), ("iPhone 15 Pro 128GB", None)):
        assert BuyoutFloorRule().apply(deliver(make_ad(title, price), query)) == (FilterResult.PASS, None)


@pytest.mark.django_db
@override_settings(BUYOUT_FLOOR_SHADOW_MODE=False)
def test_a_failure_inside_the_rule_is_neutral(iphone_bids, make_ad, query, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr("buyout.rules.check_floor", boom)
    assert BuyoutFloorRule().apply(deliver(make_ad("iPhone 15 Pro 128GB", 9900), query)) == (FilterResult.PASS, None)


@pytest.mark.django_db
def test_a_query_naming_the_rule_builds_an_engine(query):
    from marketplace.filters import build_rule_engine

    assert [r.name for r in build_rule_engine(query).rules] == ["buyout_floor"]


# ---------------------------------------------------------------------------
# the digest section
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_the_section_lists_under_the_bid_ads_biggest_gap_first(iphone_bids, make_ad, query):
    small = make_ad("iPhone 15 Pro 128GB", 8100)          # 1 100 under
    big = make_ad("iPhone 14 128GB", 4000)                # 2 000 under
    make_ad("iPhone 15 Pro 128GB", 9900)                  # over: not listed
    deliver(big, query, AdStatus.SENT)
    now = timezone.now()   # after the ads, as in production: the digest runs after they exist

    section = floor.digest_section(since=now - timedelta(hours=24), now=now)

    assert section.title == "Under the mp.cz bid · 2 in 24 h"
    assert "2 000 Kč under" in section.lines[0] and "notified anyway" in section.lines[0]
    assert "1 100 Kč under" in section.lines[1] and "never surfaced" in section.lines[1]
    assert big.url in section.lines[0] and small.url in section.lines[1]


@pytest.mark.django_db
def test_the_section_keeps_the_top_five(iphone_bids, make_ad):
    for price in (2000, 2500, 3000, 3500, 4000, 4500, 5000):   # all at least 1 000 under the 6 000 bid
        make_ad("iPhone 14 128GB", price)
    now = timezone.now()

    section = floor.digest_section(since=now - timedelta(hours=24), now=now)

    assert section.title.endswith("7 in 24 h") and len(section.lines) == floor.MAX_DIGEST_ROWS


@pytest.mark.django_db
def test_the_section_is_absent_on_a_day_with_nothing_under_the_bid(iphone_bids, make_ad):
    now = timezone.now()
    make_ad("iPhone 15 Pro 128GB", 9900)
    assert floor.digest_section(since=now - timedelta(hours=24), now=now) is None


@pytest.mark.django_db
def test_the_section_only_reads_the_window(iphone_bids, make_ad):
    now = timezone.now()
    old = make_ad("iPhone 14 128GB", 3000)
    Ad.objects.filter(pk=old.pk).update(created=now - timedelta(days=3))
    assert floor.digest_section(since=now - timedelta(hours=24), now=now) is None


@pytest.mark.django_db
def test_the_installed_app_contributes_the_section_to_the_digest(iphone_bids, make_ad):
    from marketplace.digest.collect import collect
    from marketplace.digest.render import render

    make_ad("iPhone 14 128GB", 4000)
    titles = [e["title"] for e in render(collect(), charts=False)]
    assert titles[-1].startswith("Under the mp.cz bid")


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_the_report_lists_every_under_the_bid_ad_and_the_margin_spread(iphone_bids, make_ad):
    make_ad("iPhone 14 128GB", 4000)
    make_ad("iPhone 15 Pro 128GB", 8900)       # 300 under: below the margin, counted in the spread only
    out = StringIO()

    call_command("buyout_floor_report", "--days", "14", stdout=out)
    text = out.getvalue()

    assert "1 ad(s) at least 1 000 Kč under" in text
    assert "2 000 Kč" in text and "iPhone 14 128GB" in text
    assert "under by ≥0 Kč: 2" in text and "under by ≥2 000 Kč: 1" in text
    assert not BuyoutLink.objects.exists()   # a readout, not a writer


# ---------------------------------------------------------------------------
# which marketplaces the floor reads
# ---------------------------------------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize("marketplace,compared", [
    ("bazos", True), ("bazos_api", True), ("sbazar", True),
    # Measured on production 2026-12-15: 11 of the 12 widest "under the bid" gaps were Vinted
    # listings - cross-border, priced through a currency conversion, scam-level asks, and
    # damage written in languages the extractors do not read.
    ("vinted", False),
])
def test_the_floor_only_reads_czech_marketplaces(iphone_bids, make_ad, marketplace, compared):
    ad = make_ad("iPhone 15 Pro 128GB", 7000, marketplace=marketplace)
    assert (floor.check_floor(ad) is not None) is compared


@pytest.mark.django_db
@override_settings(BUYOUT_FLOOR_MARKETPLACES=("bazos",))
def test_the_marketplaces_come_from_settings(iphone_bids, make_ad):
    assert floor.check_floor(make_ad("iPhone 15 Pro 128GB", 7000, marketplace="sbazar")) is None


@pytest.mark.django_db
@override_settings(BUYOUT_FLOOR_SHADOW_MODE=False)
def test_live_the_rule_is_neutral_on_a_vinted_ad(iphone_bids, make_ad, query):
    delivery = deliver(make_ad("iPhone 15 Pro 128GB", 9900, marketplace="vinted"), query)
    assert BuyoutFloorRule().apply(delivery) == (FilterResult.PASS, None)


@pytest.mark.django_db
def test_the_digest_section_and_report_leave_vinted_out(iphone_bids, make_ad):
    make_ad("iPhone 14 128GB", 1500, marketplace="vinted")
    bazos = make_ad("iPhone 14 128GB", 4000)
    now = timezone.now()

    section = floor.digest_section(since=now - timedelta(hours=24), now=now)
    out = StringIO()
    call_command("buyout_floor_report", "--days", "1", stdout=out)

    assert section.title.endswith("1 in 24 h") and bazos.url in section.lines[0]
    assert "vinted" not in out.getvalue().lower() and "1 ad(s) at least" in out.getvalue()
