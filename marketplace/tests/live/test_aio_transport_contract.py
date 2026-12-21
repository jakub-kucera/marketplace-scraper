"""Live check that the async transport reaches Bazos through Tor. Deselected by default.

Every other test of the async transport serves its responses from `httpx.MockTransport`. This is
the one that opens a real SOCKS connection: a fresh circuit, `with_rotation` over Bazos's block
rate, and the page parsed with the pure listing parser. It asserts on shape, never on values.

It needs a Tor proxy the process can reach. `TOR_PROXY_IP` is empty in the weekly contract-check
container, which has none, so the test skips there rather than failing the job.

    TOR_PROXY_IP=127.0.0.1 pytest -m live marketplace/tests/live/test_aio_transport_contract.py
"""
import httpx
import pytest
from django.conf import settings

from marketplace.const import BAZOS_URL
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.scraping.aio.transport import AsyncClient, with_rotation
from marketplace.scraping.bazos.bazos_scraper import parse_listing_page

pytestmark = pytest.mark.live

PAGE = f"{BAZOS_URL}?hledat=iphone&hlokalita=&humkreis=25&cenaod=&cenado=&Submit=Hledat&crz=0"


async def fetch_a_listing_page() -> httpx.Response:
    async def operation(client: AsyncClient) -> httpx.Response:
        response = await client.get(PAGE)
        assert response is not None, "every attempt failed at the transport"
        if response.status_code == 403:
            raise MarketplaceBlockedError.from_response(response)
        return response

    client = AsyncClient(use_tor=True)
    try:
        return await with_rotation(client, operation, what="live listing page")
    finally:
        await client.aclose()


def test_a_bazos_listing_page_loads_through_tor_and_parses():
    if not settings.TOR_PROXY_IP:
        pytest.skip("TOR_PROXY_IP is not set: no Tor proxy to go through")
    from marketplace.tests.aio_support import run

    response = run(fetch_a_listing_page())

    assert response.status_code == 200
    listings = parse_listing_page(response.text, str(response.url))
    assert listings, "a live search page parsed to zero ads: parser drift, or a mobile User-Agent"
    assert all(item["external_id"] and item["price_raw"] and item["url"].startswith("https://") for item in listings)
