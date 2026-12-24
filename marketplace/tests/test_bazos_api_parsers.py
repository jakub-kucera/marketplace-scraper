"""The Bazos API scraper's response handling, split from its HTTP and its database writes.

The first two groups go through `BazosApiScraper._fetch_page` and `load_full_description`, which
existed before the split, and were run against the unsplit code: they pin what a response becomes.
The third and fourth group test the pure pieces extracted from them. `apply_detail_payload` cannot
touch the database, so none of its tests carry a `django_db` mark: the publisher rows are still
written by `load_full_description`, from the ids it returns.
"""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from marketplace.exceptions import MarketplaceBlockedError
from marketplace.models import Ad, EmailPublisher, Marketplace, PhonePublisher, PriceType
from marketplace.scraping.bazos import bazos_api_scraper as api
from marketplace.scraping.bazos.bazos_api_scraper import BazosApiScraper

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "bazos_api"
JSON_BLOCK_BODY = '{"error_code":"403","message":"You don\'t have permission to access this server. IP: 86.54.28.49"}'
HTML_BLOCK_BODY = "<H1>Forbidden</H1>You don't have permission to access this server. IP: 37.114.63.5"


def detail_fixture(**overrides) -> dict:
    return {**json.loads((FIXTURES_DIR / "ad_detail.json").read_text()), **overrides}


class _Response:
    """A response whose `.json()` fails unless the body really is JSON, like `requests`' does."""

    def __init__(self, status_code=200, payload=None, headers=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload


class _TextIsNeverRead(_Response):
    """`.text` on a real response decodes the whole body, and a 200 listing page is about to be
    decoded again by `.json()`. Only a block needs the text, for the IP it names."""

    @property
    def text(self):
        raise AssertionError("the body text was read on a 200")

    @text.setter
    def text(self, _value):
        pass


def fetch_page(response: _Response | None, offset: int = 0):
    scraper = BazosApiScraper(MagicMock())
    with patch.object(scraper, "run_request", return_value=response):
        return scraper._fetch_page({"sort": "date"}, offset)


def load_detail(response: _Response | None, product: Ad):
    scraper = BazosApiScraper(MagicMock())
    with patch.object(scraper, "run_request", return_value=response), \
         patch("marketplace.scraping.bazos.bazos_api_scraper.sleep"):
        return scraper.load_full_description(product)


def unsaved_ad(**overrides) -> Ad:
    fields = dict(external_id=221354384, marketplace=Marketplace.BAZOS_API, url="https://x.test/1", name="x",
                  price_raw="1 Kč", price=1, price_type=PriceType.EXACT, location="Praha", short_description="",
                  publisher_name="")
    return Ad(**{**fields, **overrides})


# ---------------------------------------------------------------------------
# _fetch_page: the behaviour that must not change
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("status", "body"), [(403, JSON_BLOCK_BODY), (429, HTML_BLOCK_BODY)])
def test_a_block_raises_from_a_body_that_is_not_json_without_trying_to_parse_it(status, body):
    """Only a 200 is ever decoded. A block body is not guaranteed to be JSON, and decoding it first
    would raise ValueError in place of the block."""
    with pytest.raises(MarketplaceBlockedError) as excinfo:
        fetch_page(_Response(status_code=status, payload=None, text=body))

    assert excinfo.value.exit_ip == ("86.54.28.49" if status == 403 else "37.114.63.5")


@pytest.mark.parametrize("status", [404, 500, 502, 204])
def test_any_other_status_ends_the_query_quietly_with_a_warning(status):
    """The app loggers do not propagate, so caplog sees nothing here; the logger is patched."""
    with patch.object(api.logger, "warning") as warning:
        result = fetch_page(_Response(status_code=status, payload=None, text="Server Error"), offset=420)

    assert result == ([], None)
    assert [call.args[1:] for call in warning.call_args_list] == [(status, 420)]
    assert "status=%d fetching offset=%d" in warning.call_args.args[0]


def test_no_response_at_all_ends_the_query_quietly():
    assert fetch_page(None, offset=30) == ([], None)


@pytest.mark.parametrize(("headers", "total"), [
    ({"x-total-count": "1043"}, 1043),
    ({"x-total-count": "0"}, 0),
    ({}, None),
    ({"x-other": "7"}, None),
])
def test_a_200_returns_the_payload_untouched_with_the_total_from_the_header(headers, total):
    items = [{"id": "5"}, {"id": "9"}, {"id": "2"}]

    assert fetch_page(_Response(payload=items, headers=headers)) == (items, total)


def test_a_200_page_is_decoded_once_as_json_and_its_text_is_never_read():
    items = [{"id": "3"}]

    assert fetch_page(_TextIsNeverRead(payload=items, headers={"x-total-count": "1"})) == (items, 1)


# ---------------------------------------------------------------------------
# load_full_description: the behaviour that must not change
# ---------------------------------------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize(("email_id", "phone_id", "expected"), [
    ("4788860", "9384", (4788860, 9384)),
    ("0", "9384", (None, 9384)),
    ("4788860", "", (4788860, None)),
    (None, None, (None, None)),
    (31, 41, (31, 41)),
])
def test_the_detail_payloads_ids_become_publisher_rows_and_zero_or_missing_means_none(email_id, phone_id, expected):
    ad = load_detail(_Response(payload=detail_fixture(email_id=email_id, phone_id=phone_id)), unsaved_ad())

    assert (ad.email_publisher and ad.email_publisher.bazos_id, ad.phone_publisher and ad.phone_publisher.bazos_id) == expected
    assert EmailPublisher.objects.count() == (1 if expected[0] else 0)
    assert PhonePublisher.objects.count() == (1 if expected[1] else 0)


@pytest.mark.django_db
def test_a_missing_description_is_stored_as_none_not_as_an_empty_string():
    payload = detail_fixture()
    del payload["description"]

    assert load_detail(_Response(payload=payload), unsaved_ad(full_description="old")).full_description is None


@pytest.mark.django_db
@pytest.mark.parametrize(("api_type", "price_value", "expected_price", "expected_type"), [
    ("EXACT", "15000", 15000, PriceType.EXACT),
    ("EXACT", 8800, 8800, PriceType.EXACT),
    ("EXACT", None, 1, PriceType.EXACT),
    ("EXACT", "1 500", 1, PriceType.EXACT),
    ("NEGOTIATED", "Dohodou", None, PriceType.NEGOTIABLE),
    ("OFFERED", "Nabídněte", None, PriceType.MAKE_OFFER),
    ("IN_TEXT", "V textu", None, PriceType.IN_TEXT),
    ("FREE_FOR_ALL", "Zdarma", 1, PriceType.EXACT),
    ("", "5", 1, PriceType.EXACT),
])
def test_the_detail_payloads_price_overrides_the_listing_parse_only_where_it_can_be_trusted(
    api_type, price_value, expected_price, expected_type,
):
    payload = detail_fixture(price_type=api_type, price=price_value)

    ad = load_detail(_Response(payload=payload), unsaved_ad(price=1, price_type=PriceType.EXACT))

    assert (ad.price, ad.price_type) == (expected_price, expected_type)


@pytest.mark.django_db
def test_a_410_leaves_the_ad_exactly_as_it_was():
    ad = unsaved_ad(price=77, full_description=None)

    result = load_detail(_Response(status_code=410, payload={"status": "deleted"}), ad)

    assert result is ad
    assert (ad.price, ad.full_description, ad.email_publisher_id) == (77, None, None)


# ---------------------------------------------------------------------------
# parse_listing_response: pure
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("status", "body", "exit_ip"), [(403, JSON_BLOCK_BODY, "86.54.28.49"), (429, HTML_BLOCK_BODY, "37.114.63.5")])
def test_parse_listing_response_raises_the_block_with_the_exit_ip_the_body_names(status, body, exit_ip):
    parse = api.parse_listing_response

    with pytest.raises(MarketplaceBlockedError) as excinfo:
        parse(status, {}, None, body)

    assert excinfo.value.exit_ip == exit_ip


@pytest.mark.parametrize("status", [201, 204, 301, 404, 500, 503])
def test_parse_listing_response_returns_nothing_for_any_other_status(status):
    assert api.parse_listing_response(status, {"x-total-count": "50"}, [{"id": "1"}], "") == ([], None)


def test_parse_listing_response_returns_the_items_and_the_total_on_a_200():
    items = [{"id": "11"}, {"id": "7"}]

    assert api.parse_listing_response(200, {"x-total-count": "212"}, items, "[...]") == (items, 212)


def test_parse_listing_response_has_no_total_without_the_header():
    items: list[dict] = []

    assert api.parse_listing_response(200, {}, items, "[]") == ([], None)


# ---------------------------------------------------------------------------
# apply_detail_payload: pure, no database
# ---------------------------------------------------------------------------

def test_apply_detail_payload_sets_the_description_and_returns_the_publisher_ids():
    ad = unsaved_ad()
    payload = detail_fixture(description="Prodam ThinkPad, plne funkcni.", email_id="12", phone_id="34")

    ids = api.apply_detail_payload(ad, payload)

    assert ids == (12, 34)
    assert ad.full_description == "Prodam ThinkPad, plne funkcni."
    assert (ad.price, ad.price_type) == (429000, PriceType.EXACT)
    assert ad.email_publisher_id is None, "resolving the publishers is load_full_description's job"


@pytest.mark.parametrize(("email_id", "phone_id", "expected"), [
    (None, None, (0, 0)), ("", "", (0, 0)), (0, "0", (0, 0)), ("7", None, (7, 0)),
])
def test_apply_detail_payload_reads_a_missing_or_zero_id_as_zero(email_id, phone_id, expected):
    ids = api.apply_detail_payload(unsaved_ad(), detail_fixture(email_id=email_id, phone_id=phone_id))

    assert ids == expected


@pytest.mark.parametrize(("api_type", "price_value", "expected_price", "expected_type"), [
    ("EXACT", "15000", 15000, PriceType.EXACT),
    ("EXACT", "15 000", 70, PriceType.NEGOTIABLE),
    ("EXACT", None, 70, PriceType.NEGOTIABLE),
    ("NEGOTIATED", "Dohodou", None, PriceType.NEGOTIABLE),
    ("OFFERED", "Nabídněte", None, PriceType.MAKE_OFFER),
    ("IN_TEXT", "V textu", None, PriceType.IN_TEXT),
    ("NOT_A_TYPE", "x", 70, PriceType.NEGOTIABLE),
    (None, "x", 70, PriceType.NEGOTIABLE),
])
def test_apply_detail_payload_overrides_the_price_only_where_it_can_be_trusted(
    api_type, price_value, expected_price, expected_type,
):
    ad = unsaved_ad(price=70, price_type=PriceType.NEGOTIABLE)

    api.apply_detail_payload(ad, detail_fixture(price_type=api_type, price=price_value))

    assert (ad.price, ad.price_type) == (expected_price, expected_type)


def test_apply_detail_payload_warns_about_a_malformed_exact_price_and_an_unknown_type():
    with patch.object(api.logger, "warning") as warning:
        api.apply_detail_payload(unsaved_ad(), detail_fixture(price_type="EXACT", price="1 5"))
        api.apply_detail_payload(unsaved_ad(), detail_fixture(price_type="BARTER", price="x"))

    messages = [call.args[0] for call in warning.call_args_list]
    assert len(messages) == 2
    assert "isn't a plain int" in messages[0]
    assert "Unrecognised Bazos API price_type" in messages[1]
    assert warning.call_args_list[1].args[1] == "BARTER"


def test_apply_detail_payload_stores_a_missing_description_as_none():
    ad = unsaved_ad(full_description="old text")
    payload = detail_fixture()
    del payload["description"]

    api.apply_detail_payload(ad, payload)

    assert ad.full_description is None
