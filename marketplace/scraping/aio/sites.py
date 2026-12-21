"""One async adapter per site: its pages of listings, and the detail fetch for one listing.

Each adapter is the async twin of a synchronous scraper and keeps that scraper's specifics: where
the waits sit, what stops the walk, what raises and what quietly ends it. Parsing is the pure code
split out of the scrapers, so the two paths cannot read a page differently.

An adapter fetches and parses and nothing else: it touches no database, which is why a `Listing`
carries publisher ids rather than publisher rows and a `Detail` carries the raw response rather than
an updated ad. The walk decides what to do with them and the writer applies them.
"""
import logging
from collections.abc import AsyncGenerator, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

import httpx
from django.conf import settings
from django.core.management.base import CommandError

from marketplace.const import (
    API_PAGE_SIZE,
    BAZOS_API_BASE_URL,
    BAZOS_DETAIL_WAIT_TIME,
    BAZOS_PAGE_WAIT_TIME,
    MAX_ATTEMPTS,
    PAGINATION_PROGRESS_LOG_INTERVAL,
    SBAZAR_BASE_URL,
    SBAZAR_MAX_PAGES,
    SBAZAR_PAGE_SIZE,
)
from marketplace.exceptions import MarketplaceBlockedError
from marketplace.models import Ad, Marketplace, Query
from marketplace.scraping.aio.transport import AsyncClient, Pacer
from marketplace.scraping.bazos.bazos_api_scraper import (
    BazosApiScraper,
    read_detail_response,
    read_listing_response,
)
from marketplace.scraping.bazos.bazos_scraper import BazosScraper, parse_detail_page, parse_listing_page
from marketplace.scraping.bazos.user_agent import default_user_agent
from marketplace.scraping.sbazar.sbazar_scraper import REQUEST_HEADERS as SBAZAR_HEADERS
from marketplace.scraping.sbazar.sbazar_scraper import SbazarScraper

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: The fields every scraper sets when it builds an `Ad`, before any publisher rows are attached.
AD_FIELDS = (
    "external_id", "marketplace", "name", "price_raw", "price", "price_type", "url", "location",
    "publish_date", "topped", "short_description", "publisher_name", "view_count",
)


@dataclass(frozen=True)
class Listing:
    """One parsed listing: the few things the walk decides on, and everything needed to build the Ad."""

    marketplace: str
    external_id: int
    topped: bool
    price_raw: str
    fields: dict  # the `Ad` constructor arguments in AD_FIELDS, without publisher rows
    email_id: int = 0  # Bazos publisher ids, 0 meaning none as in `_resolve_publishers`
    phone_id: int = 0


@dataclass(frozen=True)
class Detail:
    """The raw result of one detail fetch, for the writer to apply to whichever ad row it resolves."""

    kind: str  # "none", "html" (description), "api" or "sbazar" (payload)
    description: str | None = None
    payload: dict | None = None

    @property
    def sets_description(self) -> bool:
        """Whether applying this leaves the ad with a `full_description`.

        The walk decides whether a later listing of the same ad still needs a detail fetch, and it
        cannot ask the database, which the writer may not have caught up with.
        """
        payload = self.payload or {}
        if self.kind == "html":
            return self.description is not None
        if self.kind == "api":
            return payload.get("description") is not None
        if self.kind == "sbazar":
            return bool(payload.get("description") or "")
        return False


NO_DETAIL = Detail("none")


class Site(Protocol):
    marketplace: str
    dedup_break_streak: int
    resolves_publishers_on_pages: bool

    def pages(self, client: AsyncClient, query: Query, pacer: Pacer) -> AsyncGenerator[list[Listing], None]: ...

    async def detail(self, client: AsyncClient, listing: Listing, pacer: Pacer) -> Detail: ...


def _listing_from_ad(ad: Ad) -> Listing:
    return Listing(
        marketplace=Marketplace(ad.marketplace).value,
        external_id=int(ad.external_id),
        topped=ad.topped,
        price_raw=ad.price_raw,
        fields={name: getattr(ad, name) for name in AD_FIELDS},
    )


def _map_rows(rows: Iterable[Any], mapper: Callable[[Any], T]) -> tuple[list[T], Exception | None]:
    """Map row by row, stopping at the first row that cannot be mapped.

    The synchronous scrapers map as they yield, so the ads before a malformed row are handled and
    only then does the exception end the walk. The page is yielded up to that row, then the error
    raised, to give the walk the same prefix.
    """
    mapped: list[T] = []
    for row in rows:
        try:
            mapped.append(mapper(row))
        except Exception as e:
            return mapped, e
    return mapped, None


# ---------------------------------------------------------------------------
# Bazos HTML
# ---------------------------------------------------------------------------

def _html_listing(parsed: dict) -> Listing:
    return Listing(
        marketplace=Marketplace.BAZOS.value,
        external_id=int(parsed["external_id"]),
        topped=parsed["topped"],
        price_raw=parsed["price_raw"],
        fields={
            "external_id": int(parsed["external_id"]),
            "marketplace": Marketplace.BAZOS,
            "name": parsed["name"],
            "price_raw": parsed["price_raw"],
            "price": parsed["price"],
            "price_type": parsed["price_type"],
            "url": parsed["url"],
            "location": parsed["location"],
            "publish_date": parsed["publish_date"],
            "topped": parsed["topped"],
            "short_description": parsed["short_description"],
            "publisher_name": parsed["publisher_name"],
            "view_count": parsed["view_count"],
        },
        email_id=parsed["publisher_email"],
        phone_id=parsed["publisher_phone"],
    )


class BazosHtmlSite:
    marketplace = Marketplace.BAZOS.value
    dedup_break_streak: int = getattr(BazosScraper, "dedup_break_streak", 1)
    # Parsing a Bazos page writes publisher rows for every ad on it, including the ones after a stop.
    resolves_publishers_on_pages = True

    async def pages(self, client: AsyncClient, query: Query, pacer: Pacer) -> AsyncGenerator[list[Listing], None]:
        page_num = 0
        for url in BazosScraper.page_urls(query):
            page_num += 1
            logger.debug("Fetching page url=%s", url)
            if page_num % PAGINATION_PROGRESS_LOG_INTERVAL == 0:
                logger.info("Query %s: still paginating, page %d, url=%s", query.pk, page_num, url)

            await pacer.wait(BAZOS_PAGE_WAIT_TIME)
            response = await client.get(url)
            if response is None:
                logger.warning("Failed to load %s after %d attempts, stopping query", url, MAX_ATTEMPTS)
                return
            if response.status_code == 403:
                raise MarketplaceBlockedError.from_response(response)

            parsed = parse_listing_page(response.text, str(response.url))
            if not parsed:
                logger.info("Query %s: pagination stopped after %d page(s) (empty page)", query.pk, page_num)
                return
            yield [_html_listing(item) for item in parsed]

    async def detail(self, client: AsyncClient, listing: Listing, pacer: Pacer) -> Detail:
        url = listing.fields["url"]
        logger.debug("Loading full description for %s", url)
        await pacer.wait(BAZOS_DETAIL_WAIT_TIME)
        response = await client.get(url)
        if response is None:
            logger.warning("Failed to load full description for %s after %d attempts", url, MAX_ATTEMPTS)
            return NO_DETAIL
        if response.status_code == 403:
            raise MarketplaceBlockedError.from_response(response)
        description = parse_detail_page(response.text)
        if description is None:
            logger.warning("No description block on %s (removed, or unexpected page)", url)
            return NO_DETAIL
        return Detail("html", description=description)


# ---------------------------------------------------------------------------
# Bazos API
# ---------------------------------------------------------------------------

class BazosApiSite:
    marketplace = Marketplace.BAZOS_API.value
    dedup_break_streak: int = getattr(BazosApiScraper, "dedup_break_streak", 1)
    resolves_publishers_on_pages = False

    def __init__(self) -> None:
        # The hidden API is the Android app's, so every request to it carries the app's User-Agent,
        # not the client's desktop one. Drawn once per adapter, as `BazosApiScraper.__init__` draws
        # it once per instance; `site_for` makes a new adapter for each walk.
        self.user_agent = default_user_agent()

    async def _fetch_page(self, client: AsyncClient, params: dict, offset: int) -> tuple[list[dict], int | None]:
        page_params = {**params, "limit": API_PAGE_SIZE, "offset": offset}
        response = await client.get(
            f"{BAZOS_API_BASE_URL}/ads.php", params=page_params, headers={"User-Agent": self.user_agent}
        )
        if response is None:
            logger.warning("BazosApiScraper: no response fetching offset=%d, stopping query", offset)
            return [], None
        return read_listing_response(response, offset)

    async def pages(self, client: AsyncClient, query: Query, pacer: Pacer) -> AsyncGenerator[list[Listing], None]:
        params = BazosApiScraper._build_query_params(query)
        offset = 0
        page_num = 0
        while True:
            page_num += 1
            if page_num % PAGINATION_PROGRESS_LOG_INTERVAL == 0:
                logger.info("Query %s: still paginating, page %d, offset=%d", query.pk, page_num, offset)

            items, total = await self._fetch_page(client, params, offset)
            if not items:
                logger.info("Query %s: pagination stopped after %d page(s) (empty page)", query.pk, page_num)
                return

            listings, error = _map_rows(items, lambda item: _listing_from_ad(BazosApiScraper.extract_product(item)))
            if listings:
                yield listings
            if error is not None:
                raise error

            offset += len(items)
            if total is not None and offset >= total:
                logger.info("Query %s: pagination stopped after %d page(s) (offset %d >= total %d)",
                            query.pk, page_num, offset, total)
                return
            await pacer.wait(BAZOS_PAGE_WAIT_TIME)

    async def detail(self, client: AsyncClient, listing: Listing, pacer: Pacer) -> Detail:
        logger.debug("Loading full description for ad %s", listing.external_id)
        await pacer.wait(BAZOS_DETAIL_WAIT_TIME)
        response = await client.get(
            f"{BAZOS_API_BASE_URL}/ad-detail-2.php", params={"ad_id": listing.external_id},
            headers={"User-Agent": self.user_agent},
        )
        if response is None:
            logger.warning(
                "Failed to load detail for ad %s after %d attempts", listing.external_id, MAX_ATTEMPTS
            )
            return NO_DETAIL
        data = read_detail_response(response, listing.external_id)
        return NO_DETAIL if data is None else Detail("api", payload=data)


# ---------------------------------------------------------------------------
# Sbazar
# ---------------------------------------------------------------------------

async def _sbazar_get(client: AsyncClient, url: str, params: dict | None) -> dict[str, Any]:
    """One attempt, any non-2xx raising: `SbazarScraper._get`, which does not retry either."""
    response = await client.get_once(url, params=params, headers=SBAZAR_HEADERS, timeout=30)
    response.raise_for_status()
    return response.json()


class SbazarSite:
    marketplace = Marketplace.SBAZAR.value
    dedup_break_streak: int = getattr(SbazarScraper, "dedup_break_streak", 1)
    resolves_publishers_on_pages = False

    async def pages(self, client: AsyncClient, query: Query, pacer: Pacer) -> AsyncGenerator[list[Listing], None]:
        base_url, params = SbazarScraper.search_request(query)

        offset = 0
        for _ in range(SBAZAR_MAX_PAGES):
            params["offset"] = offset
            payload = await _sbazar_get(client, f"{base_url}/api/v1/items/search", params)
            results = payload.get("results") or []
            if not results:
                return

            listings, error = _map_rows(results, lambda row: _listing_from_ad(SbazarScraper._map_item(row, base_url)))
            if listings:
                yield listings
            if error is not None:
                raise error

            offset += len(results)
            total = SbazarScraper._search_total(payload)
            if total is not None and offset >= total:
                return
            if len(results) < SBAZAR_PAGE_SIZE:
                return

    async def detail(self, client: AsyncClient, listing: Listing, pacer: Pacer) -> Detail:
        try:
            payload = await _sbazar_get(client, f"{SBAZAR_BASE_URL}/api/v1/items/{listing.external_id}", None)
        except (httpx.HTTPError, ValueError) as e:
            logger.info("Sbazar detail fetch failed for ad %s: %s", listing.external_id, e)
            return NO_DETAIL
        return Detail("sbazar", payload=payload)


_SITES: dict[str, Callable[[], Site]] = {
    BazosHtmlSite.marketplace: BazosHtmlSite,
    BazosApiSite.marketplace: BazosApiSite,
    SbazarSite.marketplace: SbazarSite,
}


def validate_async_sites(names: Iterable[str]) -> frozenset[str]:
    """The names if the async runner can take every one, else a `CommandError` naming the ones it cannot.

    Called by `run_scraper` and `run_scraper_async` before either does anything, so that neither runs
    on a configuration the other would refuse. It is a command error and not a settings error because
    every process reads the same `.env`: raising at import would stop the filter, the sender, the
    server and the job cluster as well, and notifications with them.
    """
    given = frozenset(names)
    unknown = sorted(given - settings.ASYNC_SCRAPER_SITE_CHOICES)
    if unknown:
        raise CommandError(
            f"ASYNC_SCRAPER_SITES (or --sites) names {unknown}, which the async runner cannot take; "
            f"it can take {sorted(settings.ASYNC_SCRAPER_SITE_CHOICES)} (Vinted has no async adapter)"
        )
    return given


def site_for(marketplace: str) -> Site:
    """A new adapter for a marketplace, one per walk; KeyError for one with no async path (Vinted)."""
    return _SITES[Marketplace(marketplace).value]()
