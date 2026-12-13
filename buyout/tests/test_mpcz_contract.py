"""mp.cz's live buyout API still has the shape `buyout/providers/mpcz.py` reads.

Weekly, through `contract-check.yml`'s `-m live` glob. The unit tests prove the parsers
handle the responses recorded on 2026-12-13; this proves mp.cz still sends that shape. It
is an unsupported private API, so drift is the expected failure.

Not skipped on a refusal, unlike the Vinted contract tests: the daily job runs from the same
Pi, so "mp.cz refuses the Pi" is itself the finding this test exists to surface.
"""
import pytest

from buyout.providers.mpcz import MpczClient, UnknownDevice

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def client():
    return MpczClient()


def test_the_tree_still_reaches_prices(client):
    assert "notebooky" in client.device_types()
    assert "apple" in client.manufacturers("notebooky")

    models = client.models("notebooky", "apple")
    air = next(m for m in models if "Air" in m.name and m.max_bid)
    variants = client.variants(air.seo_name)
    assert variants, "attr-choices returned no variants"

    product = client.first_product(variants[0].seo_name)
    assert product, "color-choices returned no product"
    quotes = client.quotes(product)
    assert quotes and all(q.bid > 10 for q in quotes)


def test_the_model_list_is_still_a_top_bid_index(client):
    """The daily index rests on this: a model's top bid bounds every variant's bids."""
    models = client.models("notebooky", "apple")
    air = next(m for m in models if "Air" in m.name and m.max_bid)
    best = 0
    for variant in client.variants(air.seo_name)[:3]:
        product = client.first_product(variant.seo_name)
        if product:
            best = max([best, *(q.bid for q in client.quotes(product))])
    assert 0 < best <= air.max_bid


def test_a_stale_product_id_still_answers_422(client):
    with pytest.raises(UnknownDevice):
        client.quotes("no-such-device-p-1")
