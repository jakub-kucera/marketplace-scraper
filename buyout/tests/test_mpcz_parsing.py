"""The mp.cz parsers, against responses recorded from the live API on 2026-12-13."""
import json
import pathlib

import pytest
import requests

from buyout.providers import mpcz

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_device_types_are_the_identifiers_the_tree_is_keyed_on():
    types = mpcz.parse_device_types(load("type_devices.json"))
    assert "notebooky" in types and "telefony" in types
    assert len(types) == len(set(types))


def test_manufacturers_are_seo_names():
    assert "apple" in mpcz.parse_manufacturers(load("manufacturers_notebooky.json"))


def test_models_carry_their_top_bid_as_an_integer():
    models = mpcz.parse_models(load("meta_masters_notebooky_apple.json"), "notebooky", "apple")
    mba = next(m for m in models if m.seo_name == "macbook-air-13-2022-m2-mm-123")
    assert mba.device_type == "notebooky" and mba.manufacturer == "apple"
    assert isinstance(mba.max_bid, int) and mba.max_bid > 0
    assert len({m.seo_name for m in models}) == len(models)


def test_variants_are_read_from_the_single_attribute_block():
    variants = mpcz.parse_variants(load("attr_choices_mba_m2.json"))
    names = {v.attribute for v in variants}
    assert "M2 8-Core 8GB/256GB" in names
    v = next(v for v in variants if v.attribute == "M2 8-Core 8GB/256GB")
    assert v.seo_name.endswith("-m-50872")
    assert v.name.startswith("Apple MacBook Air")


def test_variants_accept_a_list_of_attribute_blocks_too():
    payload = load("attr_choices_iphone_15_pro.json")
    as_list = payload if isinstance(payload, list) else [payload]
    assert mpcz.parse_variants(as_list) == mpcz.parse_variants(payload)
    assert {v.attribute for v in mpcz.parse_variants(payload)} >= {"128 GB", "256 GB"}


def test_the_first_colour_product_is_what_gets_priced():
    seo = mpcz.parse_first_product(load("color_choices_mba_m2_8_256.json"))
    assert seo and seo.startswith("apple-macbook-air-13-2022-m2-8-core-8gb256gb-")
    assert mpcz.parse_first_product([]) is None


def test_quotes_carry_bid_and_ask_per_grade():
    quotes = {q.grade: q for q in mpcz.parse_quotes(load("qualities_mba_m2_8_256.json"))}
    assert set(quotes) == {"A", "B", "C"}
    assert (quotes["A"].bid, quotes["A"].ask) == (13600, 16490)
    assert (quotes["C"].bid, quotes["C"].ask) == (9100, 13290)
    assert quotes["B"].bid > quotes["C"].bid
    assert quotes["B"].product_seo.endswith("-p-147825")


def test_a_real_grade_d_bid_is_kept():
    """On phones D is a defective-but-working grade with a real price."""
    quotes = {q.grade: q for q in mpcz.parse_quotes(load("qualities_iphone_15_pro_128.json"))}
    assert quotes["D"].bid == 3200
    assert quotes["A+"].bid == 18000


def test_the_10_kc_parts_placeholder_is_dropped():
    """On tablets D is bid at 10 Kč with a real resale ask - a placeholder, not a price."""
    grades = {q.grade for q in mpcz.parse_quotes(load("qualities_ipad_pro_placeholder_d.json"))}
    assert grades == {"A+", "A", "B", "C"}


class _Response:
    def __init__(self, status, payload):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


class _Session:
    def __init__(self, response):
        self.response, self.urls, self.headers = response, [], {}

    def get(self, url, timeout=None):
        self.urls.append(url)
        return self.response


def test_a_422_means_the_product_id_no_longer_exists():
    session = _Session(_Response(422, load("qualities_missing_device.json")))
    client = mpcz.MpczClient(session=session, pause=0)
    with pytest.raises(mpcz.UnknownDevice):
        client.quotes("no-such-device-p-1")


def test_any_other_error_status_raises():
    client = mpcz.MpczClient(session=_Session(_Response(503, {})), pause=0)
    with pytest.raises(requests.HTTPError):
        client.device_types()


def test_the_client_builds_paths_under_the_product_selector():
    session = _Session(_Response(200, load("qualities_mba_m2_8_256.json")))
    mpcz.MpczClient(session=session, pause=0).quotes("x-p-1")
    assert session.urls == ["https://www.mp.cz/api/new/buyout/product-selector/qualities/x-p-1/"]
