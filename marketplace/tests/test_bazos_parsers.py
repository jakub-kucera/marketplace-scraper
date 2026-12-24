"""The Bazos HTML scraper's parsing, split from its HTTP and its database writes.

Two kinds of test live here, and the order they were written in matters. The first group goes
through `BazosScraper.get_page_products`, the public entry point that existed before the split,
and was run against the unsplit code: it pins what a page of listings turns into, including the
database rows it writes on the way. The second group tests the pure pieces extracted from it
(`parse_listing_page`, `build_ad`, `parse_detail_page`, `page_urls`), which could not exist before.
If the first group passes on both sides of the refactor and the second agrees with it, nothing
changed.

Page bodies are read from the recorded cassettes rather than restated here, so the fixtures cannot
drift from what Bazos really served: `interactions[i].response.body.string` of a vcrpy YAML file,
a plain `str` in every file in that directory (no content-encoding, no bytes).
"""
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from marketplace.models import EmailPublisher, Marketplace, PhonePublisher, PriceType
from marketplace.scraping.bazos import bazos_scraper as bazos
from marketplace.scraping.bazos.bazos_scraper import BazosScraper
from marketplace.tests.test_parse_product import make_product_html

CASSETTES = Path(__file__).parent / "cassettes" / "test_bazos_scraper_transport"

NOTEBOOK_CASSETTE = "test_run_query_parses_ads_from_a_real_page.yaml"
TOPPED_CASSETTE = "test_general_search_returns_ads.yaml"
EMPTY_PAGE_CASSETTE = "test_run_query_stops_after_a_page_with_no_ads.yaml"
DETAIL_CASSETTE = "test_load_full_description_populates_the_field.yaml"

#: What the notebook page holds, in page order: (external_id, price, topped, absolute url).
NOTEBOOK_ADS = [
    ("222611649", 3000, "https://pc.bazos.cz/inzerat/222611649/predam-lenovo-thinkpad-x230-ips.php"),
    ("222270617", 2500, "https://pc.bazos.cz/inzerat/222270617/lenovo-thinkpad-x230-jako-novy-ciste-windows-10.php"),
    ("221958931", 999, "https://pc.bazos.cz/inzerat/221958931/koupim-lenovo-thinkpad-x230-i7.php"),
    ("221873404", 800, "https://pc.bazos.cz/inzerat/221873404/thinkpad-x230-displej.php"),
    ("221857023", 3700, "https://pc.bazos.cz/inzerat/221857023/lenovo-thinkpad-x230.php"),
    ("221345668", 2000, "https://pc.bazos.cz/inzerat/221345668/lenovo-thinkpad-x230.php"),
    ("221189192", 7000, "https://pc.bazos.cz/inzerat/221189192/x230-16gb-max-3s-100-kapacita-baterie.php"),
]
NOTEBOOK_PUBLISHERS = {
    "222611649": (4907278, 5609471),
    "222270617": (14619640, 13241395),
    "221345668": (8535555, 6930613),
}
PARSED_KEYS = {
    "external_id", "name", "price_raw", "price", "price_type", "url", "location", "publish_date",
    "topped", "short_description", "view_count", "publisher_email", "publisher_phone", "publisher_name",
}


def recorded(cassette: str, interaction: int = 0) -> tuple[str, str]:
    """The response body and the request URL of one recorded interaction."""
    data = yaml.safe_load((CASSETTES / cassette).read_text(encoding="utf-8"))
    entry = data["interactions"][interaction]
    body = entry["response"]["body"]["string"]
    assert isinstance(body, str), "cassette body is no longer a plain str; re-check the loader"
    return body, entry["request"]["uri"]


def page_of(*elements: str) -> str:
    return "<html><body>" + "".join(elements) + "</body></html>"


@pytest.fixture
def scraper() -> BazosScraper:
    return BazosScraper(SimpleNamespace())  # type: ignore[arg-type]


def served(body: str, url: str) -> SimpleNamespace:
    return SimpleNamespace(text=body, url=url)


# ---------------------------------------------------------------------------
# Through get_page_products: the behaviour that must not change
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_a_recorded_page_becomes_these_ads_in_page_order(scraper):
    body, url = recorded(NOTEBOOK_CASSETTE)

    ads = list(scraper.get_page_products(served(body, url)))

    assert [(a.external_id, a.price, a.url) for a in ads] == NOTEBOOK_ADS
    assert {a.marketplace for a in ads} == {Marketplace.BAZOS}
    assert {a.price_type for a in ads} == {PriceType.EXACT}
    assert not any(a.topped for a in ads)
    assert all(a.pk is None for a in ads), "get_page_products must hand back unsaved Ads"


@pytest.mark.django_db
def test_a_page_of_topped_ads_is_all_topped(scraper):
    body, url = recorded(TOPPED_CASSETTE)

    ads = list(scraper.get_page_products(served(body, url)))

    assert len(ads) == 20
    assert all(a.topped for a in ads)
    assert [a.external_id for a in ads][:3] == ["221578637", "222795120", "222707246"]
    assert [a.external_id for a in ads][-2:] == ["222315678", "222608745"]


@pytest.mark.django_db
def test_a_mixed_page_keeps_topped_flags_price_types_and_resolves_relative_links(scraper):
    html = page_of(
        make_product_html(bazos_id=5001, price="12 000 Kč", topped=True, publisher_email_id=31, publisher_phone_id=41),
        make_product_html(bazos_id=5002, price="Dohodou", publisher_email_id=32, publisher_phone_id=42),
        make_product_html(bazos_id=5003, price="V textu", topped=True, publisher_email_id=0, publisher_phone_id=43),
        make_product_html(bazos_id=5004, price="950 Kč", publisher_email_id=34, publisher_phone_id=0),
    )

    ads = list(scraper.get_page_products(served(html, "https://elektro.bazos.cz/search.php?hledat=x&crz=20")))

    assert [(a.external_id, a.topped, a.price, a.price_type) for a in ads] == [
        ("5001", True, 12000, PriceType.EXACT),
        ("5002", False, None, PriceType.NEGOTIABLE),
        ("5003", True, None, PriceType.IN_TEXT),
        ("5004", False, 950, PriceType.EXACT),
    ]
    assert [a.url for a in ads] == [
        f"https://elektro.bazos.cz/inzerat/{i}/macbook-pro-15.php" for i in (5001, 5002, 5003, 5004)
    ]
    assert [(a.email_publisher and a.email_publisher.bazos_id, a.phone_publisher and a.phone_publisher.bazos_id)
            for a in ads] == [(31, 41), (32, 42), (None, 43), (34, None)]


@pytest.mark.django_db
def test_every_ad_on_the_page_gets_its_publisher_rows_written(scraper):
    body, url = recorded(NOTEBOOK_CASSETTE)

    list(scraper.get_page_products(served(body, url)))

    assert EmailPublisher.objects.count() == 7
    assert PhonePublisher.objects.count() == 7
    for external_id, (email_id, phone_id) in NOTEBOOK_PUBLISHERS.items():
        assert EmailPublisher.objects.filter(bazos_id=email_id).exists(), external_id
        assert PhonePublisher.objects.filter(bazos_id=phone_id).exists(), external_id


@pytest.mark.django_db
def test_no_response_yields_nothing(scraper):
    assert list(scraper.get_page_products(None)) == []


@pytest.mark.django_db
def test_a_page_that_fails_midway_has_already_written_the_publishers_before_the_bad_ad(scraper):
    """The walk used to resolve each ad's publishers as it parsed that ad, so a page whose fourth
    element does not parse (the mobile layout has no `inzeratycena`) left three ads' publisher rows
    behind when the AttributeError propagated. Parsing the whole page first would leave none."""
    broken = make_product_html(bazos_id=6004, publisher_email_id=74, publisher_phone_id=84)
    broken = broken.replace('<div class="inzeratycena">35 000 Kč</div>', "")
    html = page_of(
        make_product_html(bazos_id=6001, publisher_email_id=71, publisher_phone_id=81),
        make_product_html(bazos_id=6002, publisher_email_id=72, publisher_phone_id=82),
        make_product_html(bazos_id=6003, publisher_email_id=73, publisher_phone_id=83),
        broken,
    )

    with pytest.raises(AttributeError):
        list(scraper.get_page_products(served(html, "https://elektro.bazos.cz/search.php")))

    assert sorted(EmailPublisher.objects.values_list("bazos_id", flat=True)) == [71, 72, 73]


# ---------------------------------------------------------------------------
# parse_listing_page: pure, no database
# ---------------------------------------------------------------------------

def test_parse_listing_page_reads_the_notebook_page_without_touching_the_database():
    """No `django_db` mark: pytest-django fails the test on the first query, so this also proves
    that parsing writes no publisher rows."""
    body, url = recorded(NOTEBOOK_CASSETTE)

    parsed = bazos.parse_listing_page(body, url)

    assert [(p["external_id"], p["price"], p["url"]) for p in parsed] == NOTEBOOK_ADS
    assert all(set(p) == PARSED_KEYS for p in parsed)
    assert not any(p["topped"] for p in parsed)
    assert parsed[0]["publisher_email"] == 4907278
    assert parsed[0]["publisher_phone"] == 5609471


def test_parse_listing_page_reads_a_page_of_topped_ads():
    body, url = recorded(TOPPED_CASSETTE)

    parsed = bazos.parse_listing_page(body, url)

    assert len(parsed) == 20
    assert all(p["topped"] for p in parsed)


def test_parse_listing_page_makes_relative_links_absolute_against_the_page_url():
    html = page_of(make_product_html(bazos_id=7001), make_product_html(bazos_id=7002, topped=True))

    parsed = bazos.parse_listing_page(html, "https://pc.bazos.cz/notebook/20/?hledat=x")

    assert [p["url"] for p in parsed] == [
        "https://pc.bazos.cz/inzerat/7001/macbook-pro-15.php",
        "https://pc.bazos.cz/inzerat/7002/macbook-pro-15.php",
    ]


def test_parse_listing_page_of_a_page_with_no_ads_is_an_empty_list():
    body, url = recorded(EMPTY_PAGE_CASSETTE, interaction=1)

    assert bazos.parse_listing_page(body, url) == []


def test_parse_listing_page_lets_a_malformed_element_raise():
    html = page_of(make_product_html(bazos_id=8001).replace('<div class="inzeratycena">35 000 Kč</div>', ""))
    parse = bazos.parse_listing_page  # looked up outside `raises`, which would also accept the missing name

    with pytest.raises(AttributeError):
        parse(html, "https://pc.bazos.cz/notebook/0/")


# ---------------------------------------------------------------------------
# build_ad: the database half
# ---------------------------------------------------------------------------

def _parsed(**kwargs) -> dict:
    html = page_of(make_product_html(**kwargs))
    return bazos.parse_listing_page(html, "https://pc.bazos.cz/search.php")[0]


@pytest.mark.django_db
def test_build_ad_returns_an_unsaved_ad_with_its_publishers_resolved():
    ad = BazosScraper.build_ad(_parsed(
        bazos_id=9001, name="ThinkPad T14", price="15 500 Kč", topped=True,
        publisher_email_id=91, publisher_phone_id=92, publisher_name="Seller",
    ))

    assert ad.pk is None
    assert (ad.external_id, ad.name, ad.price, ad.topped, ad.publisher_name) == ("9001", "ThinkPad T14", 15500, True, "Seller")
    assert ad.marketplace == Marketplace.BAZOS
    assert (ad.email_publisher.bazos_id, ad.phone_publisher.bazos_id) == (91, 92)
    assert ad.url == "https://pc.bazos.cz/inzerat/9001/macbook-pro-15.php"


@pytest.mark.django_db
def test_build_ad_stores_a_zero_publisher_id_as_null():
    ad = BazosScraper.build_ad(_parsed(bazos_id=9002, publisher_email_id=0, publisher_phone_id=93))

    assert ad.email_publisher is None
    assert ad.phone_publisher.bazos_id == 93


@pytest.mark.django_db
def test_extract_product_is_build_ad_over_the_parsed_element_and_keeps_the_relative_url():
    """`extract_product` keeps its signature, and still does not promote the link: only the page
    methods know which page the element came from."""
    from marketplace.tests.test_parse_product import parse_element

    html = make_product_html(bazos_id=9003, price="2 100 Kč", publisher_email_id=94, publisher_phone_id=95)

    extracted = BazosScraper.extract_product(parse_element(html))
    built = BazosScraper.build_ad(BazosScraper._parse_product(parse_element(html)))

    for field in ("external_id", "name", "price", "price_raw", "price_type", "url", "location", "topped",
                  "short_description", "publisher_name", "view_count", "publish_date"):
        assert getattr(extracted, field) == getattr(built, field), field
    assert extracted.email_publisher == built.email_publisher
    assert extracted.url == "/inzerat/9003/macbook-pro-15.php"


# ---------------------------------------------------------------------------
# parse_detail_page
# ---------------------------------------------------------------------------

def test_parse_detail_page_returns_the_description_text():
    body, _ = recorded(DETAIL_CASSETTE, interaction=1)

    text = bazos.parse_detail_page(body)

    assert text is not None
    assert text.startswith("Dobry den. Predam legendarny Lenovo Thinkpad x230.")
    assert len(text) == 176


def test_parse_detail_page_is_none_when_the_page_has_no_description_block():
    listing, _ = recorded(NOTEBOOK_CASSETTE)

    assert bazos.parse_detail_page(listing) is None
    assert bazos.parse_detail_page("<html><body>Forbidden</body></html>") is None


def test_parse_detail_page_keeps_an_empty_description_distinct_from_a_missing_one():
    """`load_full_description` only warns and returns early on None; an ad whose description is
    present but blank is stored as the empty string, as it always was."""
    assert bazos.parse_detail_page('<div class="popisdetail"></div>') == ""
    assert bazos.parse_detail_page('<div class="popisdetail">Prodam <br/>levne</div>') == "Prodam levne"


# ---------------------------------------------------------------------------
# page_urls
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_page_urls_uses_the_category_walk_for_a_query_with_a_category(query):
    assert query.category is not None

    urls = list(zip(range(3), BazosScraper.page_urls(query)))
    expected = list(zip(range(3), BazosScraper.create_url_category(query)))

    assert urls == expected


@pytest.mark.django_db
def test_page_urls_uses_the_category_walk_for_a_query_with_only_a_section(query, section):
    query.category = None
    query.section = section

    assert next(BazosScraper.page_urls(query)) == next(BazosScraper.create_url_category(query))


@pytest.mark.django_db
def test_page_urls_uses_the_whole_site_search_for_a_query_with_neither(query):
    query.category = None
    query.section = None

    urls = list(zip(range(3), BazosScraper.page_urls(query)))

    assert urls == list(zip(range(3), BazosScraper.create_url_general(query)))
    assert "search.php" in urls[0][1]
