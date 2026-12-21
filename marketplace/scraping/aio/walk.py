"""The async walk of one query: the fetcher half, which owns the network and the stop rules.

The fetcher decides what each listing is (new, known, repriced, past a cap) and what to fetch for it,
then puts commands on the writer's queue; it never writes. The stop rules live here and not in the
writer because a queue in front of the old walk would only stop at the end of the result set.

The writer may lag behind, so the fetcher keeps its own view of what this walk has already emitted
(`emitted`, `price`, `described`, `geocoded`) and reads the database once per page. That keeps the
streak, the first-run counter and the flood cap identical to the synchronous walk, where the first
occurrence of an ad has always been written by the time the second one is read.
"""
import logging
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, replace

from marketplace.const import BAZOS_ZIP_API_URL, MAX_NEW_ADS_NOTIFIED_PER_PASS, NEW_PRODUCT_LOAD_MAX
from marketplace.geo import _parse_zip_response, parse_postal_code
from marketplace.models import PostalCode, Query
from marketplace.scraping.aio.shadow import NullWriter
from marketplace.scraping.aio.sites import Listing, Site
from marketplace.scraping.aio.transport import AsyncClient, Pacer
from marketplace.scraping.aio.writer import (
    DB,
    EnsurePublishers,
    Geocode,
    MarkNotNew,
    PriceSeen,
    StoreNew,
    StoreSuppressed,
    Writer,
    WriteTracker,
)
from marketplace.scraping.bazos.user_agent import default_user_agent
from marketplace.scraping.walk import ExistingWalkRule, FirstRunRule, existing_ads, is_flooding, known_deliveries

logger = logging.getLogger(__name__)


class Interrupted(Exception):
    """The walk was stopped between pages because the runner is shutting down."""


async def fetch_postal_code(client: AsyncClient, code: str) -> Geocode | None:
    """`geocode_postal_code`'s policy: one unpaced attempt, and no failure ever raises.

    The query already succeeded and its caller guards only `DatabaseError`; a blocked or failed
    coordinate lookup is not worth losing a walk for, and the next pass gets it free. The request
    is the Android app's, as the synchronous geocoder's is.
    """
    try:
        response = await client.get_once(
            BAZOS_ZIP_API_URL, params={"query": code}, headers={"User-Agent": default_user_agent()}
        )
        if response.status_code == 403:
            logger.warning("Geocoding %s: this circuit's exit IP is blocked", code)
            return None
        if response.status_code != 200:
            logger.warning("Geocoding %s returned HTTP %s", code, response.status_code)
            return None
        parsed = _parse_zip_response(response.text, code)
        if parsed is None:
            logger.info("zip.php knows no postal code %s", code)
            return None
        return Geocode(code, parsed["latitude"], parsed["longitude"], parsed["city"])
    except Exception as e:
        logger.warning("Geocoding %s failed: %s", code, e)
        return None


@dataclass(frozen=True)
class WalkOutcome:
    rows_seen: int
    new_ads: int  # deliveries the writer created: what `QueryRun.new_ads_count` counts
    emitted_new: int = 0  # the fetcher's own count of the same thing, which decides the flood cap
    flood_suppressed: int = 0


@dataclass(frozen=True)
class _StoredAd:
    price_raw: str
    has_description: bool
    url: str


@dataclass(frozen=True)
class _PageLookup:
    known_price: dict[int, str]  # this query's deliveries: external id -> the ad's stored price
    ads: dict[int, _StoredAd]  # stored ads, whichever query found them
    cached_codes: frozenset[str]  # postal codes of this page already in the PostalCode cache


def _lookup_page(query: Query, marketplace: str, listings: list[Listing]) -> _PageLookup:
    """The page's one read: three indexed queries, run on the database thread."""
    ids = [listing.external_id for listing in listings]
    known = known_deliveries(query, marketplace, ids)
    ads = existing_ads(marketplace, ids)
    codes = {code for code in (parse_postal_code(listing.fields["location"]) for listing in listings) if code}
    cached = set(PostalCode.objects.filter(code__in=codes).values_list("code", flat=True)) if codes else set()
    return _PageLookup(
        known_price={external_id: delivery.ad.price_raw for external_id, delivery in known.items()},
        ads={
            external_id: _StoredAd(ad.price_raw, ad.full_description is not None, ad.url)
            for external_id, ad in ads.items()
        },
        cached_codes=frozenset(cached),
    )


class _Walk:
    def __init__(
        self, query: Query, site: Site, client: AsyncClient, db: DB, writer: Writer | NullWriter, pacer: Pacer,
        stop: Callable[[], bool] | None, shadow: bool, observe: Callable[[list[Listing]], None] | None,
    ):
        self.query, self.site, self.client, self.db, self.writer, self.pacer = query, site, client, db, writer, pacer
        self.stop, self.shadow, self.observe = stop, shadow, observe
        self.tracker = WriteTracker()
        self.is_new_query = query.new_query
        # Read from this module's namespace at call time, so a test can patch the cap here.
        self.first_run = FirstRunRule(query.ignore_first_run, NEW_PRODUCT_LOAD_MAX) if self.is_new_query else None
        self.dedup = None if self.is_new_query else ExistingWalkRule(site.dedup_break_streak)
        self.rows_seen = 0
        self.new_count = 0
        self.flood_count = 0
        self.emitted: set[int] = set()  # ads this walk has already queued a write for
        self.price: dict[int, str] = {}  # the stored price of those, and of ads this walk repriced
        self.url: dict[int, str] = {}  # the stored URL of those, which a detail fetch goes to
        self.described: dict[int, bool] = {}  # whether this walk's detail fetches left an ad described
        self.geocoded: set[str] = set()  # postal codes this walk fetched, whose rows may not be written yet

    async def fetch(self) -> None:
        async with aclosing(self.site.pages(self.client, self.query, self.pacer)) as pages:
            async for page in pages:
                if await self._handle_page(page):
                    break
                if self.stop is not None and self.stop():
                    raise Interrupted("shutdown")

    async def _handle_page(self, page: list[Listing]) -> bool:
        """Handle one page; True when the walk must stop."""
        if self.observe is not None:
            self.observe(page)
        if self.site.resolves_publishers_on_pages:
            # Parsing a Bazos page creates the publisher rows of every ad on it, including the ones
            # after a stop, and before any of them is handled.
            await self.writer.submit(
                EnsurePublishers(self.tracker, [(listing.email_id, listing.phone_id) for listing in page])
            )
        lookup = await self.db.run(_lookup_page, self.query, self.site.marketplace, page)
        for listing in page:
            if self.tracker.error is not None:
                return True  # a failed write ends the walk, as it would end the synchronous one
            self.rows_seen += 1
            if await self._handle_listing(listing, lookup):
                return True
        return False

    async def _handle_listing(self, listing: Listing, lookup: _PageLookup) -> bool:
        external_id = listing.external_id
        if self.first_run is not None:
            if self.first_run.should_stop_before(listing.topped):
                return True
            if self.query.ignore_first_run:
                geocode = await self._geocode_if_new(listing, lookup)
                await self.writer.submit(StoreSuppressed(self.tracker, self.query, listing, geocode))
                self._note_emitted(listing, lookup)
            else:
                await self._handle_new(listing, lookup)
            return False

        assert self.dedup is not None
        if not self._known(external_id, lookup):
            self.dedup.observe(listing.topped, known=False)
            await self._handle_new(listing, lookup)
            return False
        if self.price.get(external_id, lookup.known_price.get(external_id)) != listing.price_raw:
            await self.writer.submit(PriceSeen(self.tracker, listing))
            self.price[external_id] = listing.price_raw
        return self.dedup.observe(listing.topped, known=True)

    async def _handle_new(self, listing: Listing, lookup: _PageLookup) -> None:
        """The async `_handle_new_product`: geocode, decide the cap, fetch the detail, queue the write."""
        external_id = listing.external_id
        delivery_exists = self._known(external_id, lookup)
        globally_new = external_id not in self.emitted and external_id not in lookup.ads
        geocode = await self._geocode_if_new(listing, lookup) if globally_new else None

        flooding = is_flooding(self.new_count, MAX_NEW_ADS_NOTIFIED_PER_PASS)
        detail = None
        wants_detail = self.query.load_full_description and not flooding and not self._has_description(external_id, lookup)
        if wants_detail and not self.shadow:
            detail = await self.site.detail(self.client, self._as_stored(listing, lookup), self.pacer)
            self.described[external_id] = self._has_description(external_id, lookup) or detail.sets_description

        await self.writer.submit(StoreNew(self.tracker, self.query, listing, detail, flooding, geocode))
        self._note_emitted(listing, lookup)
        if not delivery_exists:
            self.new_count += 1
            if flooding:
                self.flood_count += 1
                if self.flood_count == 1:
                    logger.warning(
                        "Query %s found more than %d new ads this pass - the rest are being "
                        "suppressed rather than sent", self.query, MAX_NEW_ADS_NOTIFIED_PER_PASS,
                    )

    def _known(self, external_id: int, lookup: _PageLookup) -> bool:
        """Does this query already have a delivery for the ad, counting the ones this walk queued?"""
        return external_id in self.emitted or external_id in lookup.known_price

    def _has_description(self, external_id: int, lookup: _PageLookup) -> bool:
        if external_id in self.described:
            return self.described[external_id]
        stored = lookup.ads.get(external_id)
        return stored is not None and stored.has_description

    def _as_stored(self, listing: Listing, lookup: _PageLookup) -> Listing:
        """The listing with the URL of the ad row it resolves to, which is what a detail fetch reads.

        The synchronous walk fetches the resolved ad's own URL, and the same ad can be stored with
        another host than this page gave it (a category page and a search page link `pc.bazos.cz`
        and `bazos.cz`), which Tor routes over different circuits.
        """
        stored_url = self.url.get(listing.external_id)
        if stored_url is None and listing.external_id in lookup.ads:
            stored_url = lookup.ads[listing.external_id].url
        if stored_url is None or stored_url == listing.fields["url"]:
            return listing
        return replace(listing, fields={**listing.fields, "url": stored_url})

    def _note_emitted(self, listing: Listing, lookup: _PageLookup) -> None:
        external_id = listing.external_id
        self.emitted.add(external_id)
        stored = lookup.ads.get(external_id)
        self.price.setdefault(external_id, stored.price_raw if stored is not None else listing.price_raw)
        self.url.setdefault(external_id, stored.url if stored is not None else listing.fields["url"])

    async def _geocode_if_new(self, listing: Listing, lookup: _PageLookup) -> Geocode | None:
        """Only for an ad this walk is about to create, and only for a code nobody has resolved."""
        external_id = listing.external_id
        if self.shadow or external_id in self.emitted or external_id in lookup.ads:
            return None
        code = parse_postal_code(listing.fields["location"])
        if not code or code in lookup.cached_codes or code in self.geocoded:
            return None
        geocode = await fetch_postal_code(self.client, code)
        if geocode is not None:
            self.geocoded.add(code)
        return geocode


async def walk_query(
    query: Query, site: Site, client: AsyncClient, db: DB, writer: Writer | NullWriter, pacer: Pacer,
    *, stop: Callable[[], bool] | None = None, shadow: bool = False,
    observe: Callable[[list[Listing]], None] | None = None,
) -> WalkOutcome:
    """Walk one query and return once every write it queued has been applied.

    The barrier at the end is what keeps two queries of one site consistent: the next query's page
    lookups run after this one's rows exist, so an ad the first query just stored is existing to the
    second, not globally new (no second geocode, no second detail fetch). It is awaited on failure
    too, so a walk that raises has still written what it wrote before failing, as the synchronous one
    has, and a retry never races its own previous attempt.

    A failed write (anything but a `DatabaseError`, which skips one row) is raised here after the
    barrier, so the caller records the query as failed. The passed `query` is left alone until the
    walk succeeds: a new query is then marked not new in the database and in memory, which is what
    the synchronous runner's `query.save()` does.

    `stop` is asked between pages; once it is true the walk raises `Interrupted` after the barrier,
    so a shutdown leaves every row the pages before it produced.

    `shadow` is for a walk whose writer discards its commands: it fetches the listing pages and reads
    the database for the stop rules, and nothing else (no geocoding, no detail fetches, and the query
    is not marked not-new). `observe` is handed every page as it is parsed, before it is handled.
    """
    walk = _Walk(query, site, client, db, writer, pacer, stop, shadow, observe)
    failure: Exception | None = None
    try:
        await walk.fetch()
    except Exception as e:
        failure = e
    await writer.flush(walk.tracker)

    if failure is not None:
        if walk.tracker.error is not None:
            logger.warning("A write failed as well as the fetch: %r", walk.tracker.error)
        raise failure
    if walk.tracker.error is not None:
        raise walk.tracker.error

    if walk.is_new_query and not shadow:
        await writer.submit(MarkNotNew(walk.tracker, query))
        await writer.flush(walk.tracker)
        if walk.tracker.error is not None:
            raise walk.tracker.error
        query.new_query = False
    return WalkOutcome(
        rows_seen=walk.rows_seen,
        new_ads=walk.tracker.created_deliveries,
        emitted_new=walk.new_count,
        flood_suppressed=walk.flood_count,
    )
