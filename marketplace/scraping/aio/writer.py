"""The single database writer of the async walk, and the one door the async code reaches the ORM by.

Fetchers never write. They put commands on a bounded queue and one task applies them in order, so
there is one writer, one connection, and one place where a bad row is skipped. Every ORM call in the
async package goes through `DB.run`, reads included: `thread_sensitive` calls share a single thread,
and with it a single database connection.

Each command carries its query's `WriteTracker`, and a `Barrier` is how a fetcher learns that
everything it enqueued for that query has been applied.
"""
import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from asgiref.sync import sync_to_async
from django.db import DatabaseError

from marketplace import const
from marketplace.models import Ad, PostalCode, Query
from marketplace.scraping.aio.sites import Detail, Listing
from marketplace.scraping.bazos.bazos_api_scraper import apply_detail_payload as apply_api_detail
from marketplace.scraping.bazos.bazos_scraper import BazosScraper
from marketplace.scraping.sbazar.sbazar_scraper import SbazarScraper
from marketplace.scraping.walk import (
    create_delivery,
    create_suppressed_delivery,
    record_price_change,
    resolve_ad,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")


class DB:
    """Runs a sync function on the one thread every ORM call of the async code shares."""

    async def run(self, fn: Callable[..., T], *args: Any) -> T:
        return await sync_to_async(fn, thread_sensitive=True)(*args)


@dataclass
class WriteTracker:
    """What the writer did for one query's walk, read by the fetcher after its barrier."""

    created_deliveries: int = 0  # what `QueryRun.new_ads_count` counts
    skipped: int = 0  # commands dropped because of a `DatabaseError`
    error: Exception | None = None  # the first failure that was not a `DatabaseError`


@dataclass(frozen=True)
class Geocode:
    code: str
    latitude: float
    longitude: float
    city: str


@dataclass
class EnsurePublishers:
    tracker: WriteTracker
    pairs: list[tuple[int, int]]  # (email_id, phone_id) of every listing on a fetched page


@dataclass
class StoreNew:
    tracker: WriteTracker
    query: Query  # used for its primary key only
    listing: Listing
    detail: Detail | None  # None: no detail fetch was attempted
    flooding: bool
    geocode: Geocode | None


@dataclass
class StoreSuppressed:
    tracker: WriteTracker
    query: Query
    listing: Listing
    geocode: Geocode | None


@dataclass
class PriceSeen:
    tracker: WriteTracker
    listing: Listing


@dataclass
class MarkNotNew:
    tracker: WriteTracker
    query: Query


@dataclass
class Barrier:
    tracker: WriteTracker
    done: asyncio.Event = field(default_factory=asyncio.Event)


Command = EnsurePublishers | StoreNew | StoreSuppressed | PriceSeen | MarkNotNew


def _build_ad(listing: Listing) -> Ad:
    email_publisher, phone_publisher = BazosScraper._resolve_publishers(listing.email_id, listing.phone_id)
    return Ad(**listing.fields, email_publisher=email_publisher, phone_publisher=phone_publisher)


def _upsert_postal_code(geocode: Geocode) -> None:
    PostalCode.objects.update_or_create(
        code=geocode.code,
        defaults={"latitude": geocode.latitude, "longitude": geocode.longitude, "city": geocode.city},
    )


def _apply_detail(ad: Ad, detail: Detail) -> None:
    if detail.kind == "html":
        ad.full_description = detail.description
    elif detail.kind == "api":
        assert detail.payload is not None
        email_id, phone_id = apply_api_detail(ad, detail.payload)
        ad.email_publisher, ad.phone_publisher = BazosScraper._resolve_publishers(email_id, phone_id)
    elif detail.kind == "sbazar":
        assert detail.payload is not None
        SbazarScraper.apply_detail_payload(ad, detail.payload)


def _store_new(command: StoreNew) -> None:
    ad, created = resolve_ad(_build_ad(command.listing))
    if created and command.geocode is not None:
        _upsert_postal_code(command.geocode)
    # Checked against the resolved row, as the synchronous walk checks it before fetching: another
    # query may have stored a description since the fetcher looked.
    if command.detail is not None and ad.full_description is None:
        _apply_detail(ad, command.detail)
        ad.save()
    if create_delivery(ad, command.query, command.flooding):
        command.tracker.created_deliveries += 1
        if not command.flooding:
            logger.info("New product %s", ad)


def _store_suppressed(command: StoreSuppressed) -> None:
    ad, created = resolve_ad(_build_ad(command.listing))
    if created and command.geocode is not None:
        _upsert_postal_code(command.geocode)
    create_suppressed_delivery(ad, command.query)


def _price_seen(command: PriceSeen) -> None:
    listing = command.listing
    known = Ad.objects.filter(marketplace=listing.marketplace, external_id=listing.external_id).first()
    if known is None:
        logger.warning("Price seen for ad %s, which is not stored", listing.external_id)
        return
    # Compared again here, against the row as it is now: the fetcher compared against the page lookup.
    if known.price_raw != listing.price_raw:
        record_price_change(known, Ad(**listing.fields))


def _apply(command: Command) -> None:
    if isinstance(command, EnsurePublishers):
        for email_id, phone_id in command.pairs:
            BazosScraper._resolve_publishers(email_id, phone_id)
    elif isinstance(command, StoreNew):
        _store_new(command)
    elif isinstance(command, StoreSuppressed):
        _store_suppressed(command)
    elif isinstance(command, PriceSeen):
        _price_seen(command)
    elif isinstance(command, MarkNotNew):
        Query.objects.filter(pk=command.query.pk).update(new_query=False)


class Writer:
    """One consumer over a bounded queue of commands. Use as `async with Writer(db) as writer`."""

    def __init__(self, db: DB, maxsize: int | None = None):
        self._db = db
        self._queue: asyncio.Queue[Command | Barrier | None] = asyncio.Queue(
            maxsize=const.WRITE_QUEUE_MAXSIZE if maxsize is None else maxsize
        )
        self._task: asyncio.Task[None] | None = None
        self._max_depth = 0

    async def __aenter__(self) -> "Writer":
        self._task = asyncio.create_task(self._consume())
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._queue.put(None)
        assert self._task is not None
        await self._task

    async def submit(self, command: Command | Barrier) -> None:
        """Queue a command; waits while the queue is full, which is the backpressure."""
        await self._queue.put(command)
        self._max_depth = max(self._max_depth, self._queue.qsize())

    def pop_max_depth(self) -> int:
        """The deepest the queue has been since the last call, for the per-pass log line."""
        depth, self._max_depth = self._max_depth, self._queue.qsize()
        return depth

    async def flush(self, tracker: WriteTracker) -> None:
        """Return once every command submitted before this call has been applied."""
        assert self._task is not None
        barrier = Barrier(tracker)
        await self.submit(barrier)
        waiter = asyncio.ensure_future(barrier.done.wait())
        await asyncio.wait({waiter, self._task}, return_when=asyncio.FIRST_COMPLETED)
        if not barrier.done.is_set():
            waiter.cancel()
            raise RuntimeError("the writer stopped before applying its queue")

    async def _consume(self) -> None:
        """Never lets one command end it: a failure is recorded on that command's tracker."""
        while True:
            command = await self._queue.get()
            if command is None:
                self._queue.task_done()
                return
            try:
                if isinstance(command, Barrier):
                    command.done.set()
                elif command.tracker.error is None:
                    await self._db.run(_apply, command)
            except DatabaseError:
                # `_tolerating_one_bad_ad`'s rule: an unusable row is skipped, so the marketplace
                # serving it again next pass cannot wedge the query.
                logger.exception("Skipping unusable command %s", type(command).__name__)
                command.tracker.skipped += 1
            except Exception as e:
                logger.exception("Write failed: %s", type(command).__name__)
                if command.tracker.error is None:
                    command.tracker.error = e
            finally:
                self._queue.task_done()
