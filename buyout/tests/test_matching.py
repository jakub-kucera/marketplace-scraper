"""Which mp.cz variant an ad is, and what mp.cz bids for it."""
import pytest

from buyout import matching
from buyout.models import BuyoutLink

MBA_2022 = 'Apple MacBook Air 13" 2022, M2 8-Core 8GB/256GB'
MBA_2024 = 'Apple MacBook Air 13" 2024, M2 8-Core 8GB/256GB'
MBA_15 = 'Apple MacBook Air 15" 2023, M2 8-Core 8GB/256GB'
MBP_14 = 'Apple MacBook Pro 14" 2021, M1 Pro 8-core 16GB/512GB'
IP15P = "Apple iPhone 15 Pro, 128GB"


# ---------------------------------------------------------------------------
# keys from mp.cz's own names
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,device_type,key", [
    (MBA_2022, "notebooky", "mac|air|m2_base|13|8|256"),
    (MBA_15, "notebooky", "mac|air|m2_base|15|8|256"),
    (MBP_14, "notebooky", "mac|pro|m1_pro|14|16|512"),
    (IP15P, "telefony", "iphone|15|pro|128"),
    ("Apple iPhone 16 Pro Max, 256GB", "telefony", "iphone|16|promax|256"),
    # The extractors cannot parse these from a Bazos title either, so leaving them
    # unkeyed keeps both sides consistent rather than half-matching.
    ('Apple MacBook Neo 13" 2026, A18 Pro 6-Core 8GB/256GB', "notebooky", ""),
    ("Samsung Galaxy S25 12GB/256GB", "telefony", ""),
    ('Apple iPad Pro 11 (2021), 256GB Wi-Fi', "tablety", ""),
])
def test_variant_keys_come_from_the_same_extractors_as_ads(name, device_type, key):
    assert matching.variant_spec_key(name, device_type) == key


# ---------------------------------------------------------------------------
# keys from ads
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("title,key", [
    ('MacBook Air 13" M2 8GB/256GB', "mac|air|m2_base|13|8|256"),
    ("MacBook Air M2 8GB 256GB SSD", "mac|air|m2_base|*|8|256"),     # size not stated
    ("MacBook Pro 14 M1 Pro 16/512", "mac|pro|m1_pro|14|16|512"),
    ("iPhone 15 Pro 128GB", "iphone|15|pro|128"),
])
def test_an_ad_title_becomes_a_spec_key(make_ad, title, key):
    spec = matching.ad_spec(make_ad(title, 12000, save=False))
    assert (spec.key, spec.declined_reason) == (key, "")


@pytest.mark.parametrize("title,reason", [
    ("Kolo Author 29", matching.NOT_A_DEVICE),
    ("MacBook Pro M1", matching.INCOMPLETE),
    ("iPhone 15 Pro 128GB prasklý displej", matching.NOT_A_PLAIN_SALE),
    ("MacBook Air M2 8GB 256GB nefunkční", matching.NOT_A_PLAIN_SALE),
    ("Koupím iPhone 15 Pro 128GB", matching.NOT_A_DEVICE),
])
def test_ads_that_cannot_be_compared_say_why(make_ad, title, reason):
    spec = matching.ad_spec(make_ad(title, 9000, save=False))
    assert (spec.key, spec.declined_reason) == ("", reason)


def test_ads_from_other_marketplaces_are_matched_too(make_ad):
    """The price models claim only HTML Bazos ads; the bid does not depend on that."""
    spec = matching.ad_spec(make_ad("iPhone 15 Pro 128GB", 12000, marketplace="bazos_api", save=False))
    assert spec.key == "iphone|15|pro|128"


# ---------------------------------------------------------------------------
# the bid
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_ambiguity_resolves_to_the_lowest_bid(catalog_variant):
    catalog_variant("notebooky", MBA_2022, {"A": (14000, 17390), "B": (13300, 16590)})
    cheaper = catalog_variant("notebooky", MBA_2024, {"A": (13800, 17000), "B": (12900, 16000)})

    found = matching.best_match("mac|air|m2_base|13|8|256")

    assert found.variant == cheaper and found.candidates == 2
    assert (found.bid("B"), found.bid("A"), found.ask("B")) == (12900, 13800, 16000)


@pytest.mark.django_db
def test_an_unstated_size_matches_every_size_and_keeps_the_lowest(catalog_variant):
    catalog_variant("notebooky", MBA_15, {"B": (15000, 18590)})
    thirteen = catalog_variant("notebooky", MBA_2022, {"B": (13300, 16590)})

    assert matching.best_match("mac|air|m2_base|*|8|256").variant == thirteen


@pytest.mark.django_db
def test_a_variant_mp_cz_stopped_listing_is_not_a_bid(catalog_variant):
    catalog_variant("notebooky", MBA_2022, {"B": (13300, 16590)}, stale_days=30)
    assert matching.best_match("mac|air|m2_base|13|8|256") is None


@pytest.mark.django_db
@pytest.mark.parametrize("model_days,matches", [(0, True), (2, True), (4, False)])
def test_a_model_gone_from_the_daily_index_is_not_a_bid(catalog_variant, model_days, matches):
    """A model mp.cz stopped listing is never re-priced, so its variants' own `last_seen`
    would keep it alive for STALE_AFTER. The model's `last_seen` is refreshed by every daily
    index, so a few days without it means mp.cz no longer buys it - or the index itself is
    broken, in which case going neutral is the safe direction."""
    catalog_variant("notebooky", MBA_2022, {"B": (13300, 16590)}, model_stale_days=model_days)
    assert (matching.best_match("mac|air|m2_base|13|8|256") is not None) is matches


@pytest.mark.django_db
def test_no_variant_means_no_match(catalog_variant):
    catalog_variant("notebooky", MBA_2022, {"B": (13300, 16590)})
    assert matching.best_match("mac|pro|m3_max|16|36|1024") is None


# ---------------------------------------------------------------------------
# the persisted link
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_linking_stores_the_parse_and_reuses_it(make_ad, monkeypatch):
    ad = make_ad("iPhone 15 Pro 128GB", 9000)
    link = matching.link_ad(ad)
    assert (link.spec_key, link.matcher_version) == ("iphone|15|pro|128", matching.MATCHER_VERSION)

    calls = []

    def counting_spec(a):
        calls.append(a)
        return matching.AdSpec("x", "")

    monkeypatch.setattr(matching, "ad_spec", counting_spec)
    assert matching.link_ad(ad).spec_key == "iphone|15|pro|128"
    assert calls == []


@pytest.mark.django_db
def test_a_link_from_an_older_matcher_is_recomputed(make_ad, monkeypatch):
    """Keyed on the matcher's own version, so a code change cannot leave stale links behind -
    the trap `score_ad`'s artifact-version key falls into."""
    ad = make_ad("iPhone 15 Pro 128GB", 9000)
    matching.link_ad(ad)
    monkeypatch.setattr(matching, "MATCHER_VERSION", matching.MATCHER_VERSION + 1)

    link = matching.link_ad(ad)

    assert link.matcher_version == matching.MATCHER_VERSION
    assert BuyoutLink.objects.count() == 1


@pytest.mark.django_db
def test_a_declined_ad_is_still_linked_with_its_reason(make_ad):
    link = matching.link_ad(make_ad("MacBook Pro M1", 9000))
    assert (link.spec_key, link.declined_reason) == ("", matching.INCOMPLETE)


# ---------------------------------------------------------------------------
# the notification line
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_the_line_states_both_bids_the_resale_and_the_gap(make_ad, catalog_variant):
    catalog_variant("telefony", IP15P, {"A": (10400, 14290), "B": (9200, 12690), "C": (8000, 10990)})
    ad = make_ad("iPhone 15 Pro 128GB", 8700)

    line = matching.bid_line(ad)

    assert line == "mp.cz buyout: B 9 200 Kč / A 10 400 Kč · resells B 12 690 Kč · asking 500 Kč under the B bid"


@pytest.mark.django_db
def test_the_line_says_when_it_picked_the_cheapest_of_several(make_ad, catalog_variant):
    catalog_variant("notebooky", MBA_2022, {"B": (13300, 16590)})
    catalog_variant("notebooky", MBA_2024, {"B": (12900, 16000)})

    line = matching.bid_line(make_ad("MacBook Air 13 M2 8GB 256GB", 15000))

    assert "B 12 900 Kč" in line and "lowest of 2 configurations" in line
    assert "asking 2 100 Kč over the B bid" in line


@pytest.mark.django_db
def test_the_line_is_empty_when_nothing_matches(make_ad, catalog_variant):
    catalog_variant("telefony", IP15P, {"B": (9200, 12690)})
    assert matching.bid_line(make_ad("iPhone 13 mini 128GB", 6000)) == ""
    assert matching.bid_line(make_ad("Kolo Author 29", 6000)) == ""


@pytest.mark.django_db
def test_the_line_never_writes(make_ad, catalog_variant):
    catalog_variant("telefony", IP15P, {"B": (9200, 12690)})
    matching.bid_line(make_ad("iPhone 15 Pro 128GB", 8700))
    assert not BuyoutLink.objects.exists()


@pytest.mark.django_db
def test_an_ad_that_is_not_a_device_costs_no_query(make_ad, django_assert_num_queries):
    """Most of `run_sender`'s batch is neither a MacBook nor an iPhone; they must pay nothing."""
    ad = make_ad("Kolo Author 29", 6000)
    with django_assert_num_queries(0):
        assert matching.bid_line(ad) == ""


@pytest.mark.django_db
def test_a_device_ad_costs_two_queries(make_ad, catalog_variant, django_assert_num_queries):
    catalog_variant("telefony", IP15P, {"B": (9200, 12690)})
    ad = make_ad("iPhone 15 Pro 128GB", 8700)
    with django_assert_num_queries(2):   # the variants, and their quotes
        matching.bid_line(ad)


@pytest.mark.parametrize("key,label", [
    ("mac|air|m2_base|13|8|256", 'MacBook Air 13" M2 8GB/256GB'),
    ("mac|pro|m1_pro|*|16|1000", "MacBook Pro M1 Pro 16GB/1TB"),
    ("iphone|16|promax|256", "iPhone 16 Pro Max 256GB"),
    ("iphone|15|base|128", "iPhone 15 128GB"),
])
def test_keys_read_back_as_a_configuration(key, label):
    assert matching.describe_key(key) == label


@pytest.mark.django_db
def test_the_installed_app_adds_its_line_to_every_matching_notification(make_ad, catalog_variant):
    catalog_variant("telefony", IP15P, {"B": (9200, 12690)})
    assert make_ad("iPhone 15 Pro 128GB", 8700).message.endswith("asking 500 Kč under the B bid")


@pytest.mark.django_db
def test_a_vinted_notification_gets_the_bids_but_no_asking_comparison(make_ad, catalog_variant):
    """The bid is still worth knowing; a gap against a converted, often cross-border Vinted
    price is not a comparison anyone should act on."""
    catalog_variant("telefony", IP15P, {"A": (10400, 14290), "B": (9200, 12690)})

    line = matching.bid_line(make_ad("iPhone 15 Pro 128GB", 1665, marketplace="vinted"))

    assert line == "mp.cz buyout: B 9 200 Kč / A 10 400 Kč · resells B 12 690 Kč"
