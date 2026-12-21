"""The Sbazar scraper's request building and response handling, split from its HTTP.

The first group goes through `run_query` and `load_full_description`, which existed before the
split, and was run against the unsplit code: it pins the control flow around the new pieces,
including what a page that fails midway leaves behind. The second group tests the pure pieces
(`search_request`, `parse_search_payload`, `apply_detail_payload`), none of which touch the
database or a session, so none of these tests carry a `django_db` mark.
"""
from unittest.mock import MagicMock

import pytest
import requests

from marketplace.const import SBAZAR_BASE_URL, SBAZAR_MAX_PAGES, SBAZAR_PAGE_SIZE
from marketplace.models import Ad, Marketplace, PriceType, Query
from marketplace.scraping.sbazar.sbazar_scraper import SbazarScraper
from marketplace.tests.test_sbazar_scraper import fake_response, make_ad_stub, make_row

STAGING = "https://staging.sbazar.cz"


def page(first_id: int, size: int, **extra) -> dict:
    return {"results": [make_row(id=first_id + i, seo_name=f"{first_id + i}-x") for i in range(size)], **extra}


def sbazar_query(**overrides) -> Query:
    fields = dict(text="rtx 4070", marketplace=Marketplace.SBAZAR, price_lower=0, price_upper=0, extra_params={})
    return Query(**{**fields, **overrides})


def scraper_serving(*payloads: dict) -> tuple[SbazarScraper, MagicMock]:
    session = MagicMock()
    session.get.side_effect = [fake_response(p) for p in payloads]
    return SbazarScraper(session), session


# ---------------------------------------------------------------------------
# run_query and load_full_description: the behaviour that must not change
# ---------------------------------------------------------------------------

def test_a_row_that_cannot_be_mapped_costs_the_page_only_from_that_row_on():
    """Rows are mapped as the walk consumes them, so the ads before a malformed row are handed over
    before the KeyError. Mapping the whole page first would hand over none of them."""
    payload = page(500, 6)
    del payload["results"][3]["seo_name"]
    scraper, _ = scraper_serving(payload)
    seen = []

    with pytest.raises(KeyError):
        for ad in scraper.run_query(sbazar_query()):
            seen.append(ad.external_id)

    assert seen == [500, 501, 502]


def test_a_non_2xx_search_response_raises_instead_of_ending_the_query_quietly():
    session = MagicMock()
    response = fake_response({})
    response.raise_for_status.side_effect = requests.HTTPError("503 Server Error")
    session.get.return_value = response

    with pytest.raises(requests.HTTPError):
        list(SbazarScraper(session).run_query(sbazar_query()))


def test_a_non_2xx_detail_response_is_swallowed_and_the_ad_comes_back_unchanged():
    session = MagicMock()
    response = fake_response({"description": "never read"})
    response.raise_for_status.side_effect = requests.HTTPError("404 Client Error")
    session.get.return_value = response
    ad = make_ad_stub(233341956)

    result = SbazarScraper(session).load_full_description(ad)

    assert result is ad
    assert result.full_description is None
    assert result.short_description == ""


@pytest.mark.parametrize("pagination", [None, {}, {"total": None}])
def test_a_full_page_without_a_total_asks_for_the_next_page(pagination):
    first = page(100, SBAZAR_PAGE_SIZE, **({} if pagination is None else {"pagination": pagination}))
    scraper, session = scraper_serving(first, page(900, 2))

    ads = list(scraper.run_query(sbazar_query()))

    assert session.get.call_count == 2
    assert len(ads) == SBAZAR_PAGE_SIZE + 2


def test_a_null_pagination_object_and_a_missing_results_key_end_the_query():
    scraper, session = scraper_serving({"pagination": None})

    assert list(scraper.run_query(sbazar_query())) == []
    assert session.get.call_count == 1


def test_the_offset_sent_for_each_page_is_the_number_of_rows_received_so_far():
    """The params dict is one object reused across requests, so the offsets are recorded as they are sent."""
    pages = iter([page(1, SBAZAR_PAGE_SIZE), page(2000, SBAZAR_PAGE_SIZE), page(4000, 3)])
    offsets = []

    def get(url, params=None, **kwargs):
        offsets.append(params["offset"])
        return fake_response(next(pages))

    session = MagicMock()
    session.get.side_effect = get

    list(SbazarScraper(session).run_query(sbazar_query()))

    assert offsets == [0, SBAZAR_PAGE_SIZE, SBAZAR_PAGE_SIZE * 2]


def test_the_page_cap_is_still_the_only_stop_when_every_page_is_full_and_the_total_is_unknown():
    scraper, session = scraper_serving(*[page(i * 1000, SBAZAR_PAGE_SIZE) for i in range(SBAZAR_MAX_PAGES + 3)])

    ads = list(scraper.run_query(sbazar_query()))

    assert session.get.call_count == SBAZAR_MAX_PAGES
    assert len(ads) == SBAZAR_MAX_PAGES * SBAZAR_PAGE_SIZE


# ---------------------------------------------------------------------------
# search_request
# ---------------------------------------------------------------------------

def test_search_request_returns_the_default_base_url_and_the_params_without_an_offset():
    base_url, params = SbazarScraper.search_request(sbazar_query(text="thinkpad t14", price_lower=4000, price_upper=15000))

    assert base_url == SBAZAR_BASE_URL
    assert params == {"limit": SBAZAR_PAGE_SIZE, "phrase": "thinkpad t14", "price_from": 4000, "price_to": 15000}


def test_search_request_leaves_out_what_the_query_does_not_set():
    _, params = SbazarScraper.search_request(sbazar_query(text="", price_lower=0, price_upper=0))

    assert params == {"limit": SBAZAR_PAGE_SIZE}


def test_search_request_takes_the_base_url_out_of_the_params_and_passes_the_rest_through():
    query = sbazar_query(extra_params={"base_url": STAGING, "category_id": 22, "region_id": 7})

    base_url, params = SbazarScraper.search_request(query)

    assert base_url == STAGING
    assert params["category_id"] == 22 and params["region_id"] == 7
    assert "base_url" not in params


def test_search_request_does_not_modify_the_query_or_share_its_params_between_calls():
    query = sbazar_query(extra_params={"base_url": STAGING, "category_id": 22})

    _, first = SbazarScraper.search_request(query)
    first["offset"] = 999
    _, second = SbazarScraper.search_request(query)

    assert query.extra_params == {"base_url": STAGING, "category_id": 22}
    assert "offset" not in second


def test_extra_params_may_override_the_params_built_from_the_query():
    """`params.update(extra_params)` runs last, so a query can pin its own `limit`."""
    _, params = SbazarScraper.search_request(sbazar_query(extra_params={"limit": 10}))

    assert params["limit"] == 10


# ---------------------------------------------------------------------------
# parse_search_payload
# ---------------------------------------------------------------------------

def test_parse_search_payload_maps_every_row_in_order_with_the_total():
    payload = page(700, 3, pagination={"total": 412})
    payload["results"][1]["price_by_agreement"] = True
    payload["results"][2]["price"] = 0

    ads, total = SbazarScraper.parse_search_payload(payload, STAGING)

    assert total == 412
    assert [ad.external_id for ad in ads] == [700, 701, 702]
    assert all(isinstance(ad, Ad) and ad.pk is None for ad in ads)
    assert [(ad.price, ad.price_type) for ad in ads] == [
        (11990, PriceType.EXACT), (None, PriceType.NEGOTIABLE), (0, PriceType.FREE),
    ]
    assert ads[0].url == f"{STAGING}/inzerat/700-x"


@pytest.mark.parametrize("payload", [
    {"results": [], "pagination": {"total": 0}},
    {"results": None, "pagination": {"total": 0}},
    {"pagination": {"total": 0}},
])
def test_parse_search_payload_of_an_empty_page_has_no_ads_and_keeps_the_total(payload):
    assert SbazarScraper.parse_search_payload(payload, STAGING) == ([], 0)


@pytest.mark.parametrize("pagination", [None, {}, {"total": None}, {"other": 5}])
def test_parse_search_payload_has_no_total_when_the_payload_does_not_give_one(pagination):
    payload = page(10, 2, pagination=pagination)

    ads, total = SbazarScraper.parse_search_payload(payload, STAGING)

    assert len(ads) == 2
    assert total is None


def test_parse_search_payload_lets_a_malformed_row_raise():
    payload = page(10, 3)
    del payload["results"][1]["id"]
    parse = SbazarScraper.parse_search_payload  # looked up outside `raises`, which would also accept a missing name

    with pytest.raises(KeyError):
        parse(payload, STAGING)


# ---------------------------------------------------------------------------
# apply_detail_payload
# ---------------------------------------------------------------------------

def test_apply_detail_payload_stores_the_description_and_a_300_character_short_form():
    ad = make_ad_stub(233341956)
    description = "Prodám " + "x" * 700

    result = SbazarScraper.apply_detail_payload(ad, {"description": description})

    assert result is ad
    assert ad.full_description == description
    assert ad.short_description == description[:300]
    assert len(ad.short_description) == 300


def test_apply_detail_payload_keeps_a_short_description_whole():
    ad = make_ad_stub(1)

    SbazarScraper.apply_detail_payload(ad, {"description": "Kus."})

    assert (ad.full_description, ad.short_description) == ("Kus.", "Kus.")


@pytest.mark.parametrize("payload", [{"description": ""}, {"description": None}, {}, {"name": "no text here"}])
def test_apply_detail_payload_without_a_description_returns_the_ad_untouched(payload):
    ad = make_ad_stub(2)
    ad.short_description = "from the search row"

    result = SbazarScraper.apply_detail_payload(ad, payload)

    assert result is ad
    assert ad.full_description is None
    assert ad.short_description == "from the search row"
