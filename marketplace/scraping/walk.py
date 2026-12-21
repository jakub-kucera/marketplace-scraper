"""The scrape walk's stop rules and database writes, apart from the network and from `QueryRunner`.

Nothing here fetches anything or knows which runner is calling, so the same pieces serve the
synchronous walk and any other that reads pages from somewhere else. `QueryRunner` keeps the order
of operations - which read, which fetch, which write - and each piece here is one step of it.
"""
import logging
from collections.abc import Collection

from marketplace.const import MAX_NEW_ADS_NOTIFIED_PER_PASS, NEW_PRODUCT_LOAD_MAX
from marketplace.models import Ad, AdDelivery, AdStatus, PriceChange, Query

logger = logging.getLogger(__name__)

#: Written to `AdDelivery.filter_reason` when the per-pass cap suppressed an ad. The filter
#: never saw these — the column is reused because it is the only place a delivery can say
#: why it was not sent, and "suppressed by a cap" is exactly that kind of answer. The prefix
#: keeps them distinguishable from a rule's rejection.
FLOOD_SUPPRESSED_REASON = "not sent: more than %d new ads for this query in one pass" % (
    MAX_NEW_ADS_NOTIFIED_PER_PASS,
)


class ExistingWalkRule:
    """When a walk over a query it already knows has caught up with what it has seen.

    A single known ad is only a safe stopping signal when the site orders by creation time, so
    `dedup_break_streak` consecutive known, non-topped ads are required instead, which is 1 for
    most sites and more where an old ad can resurface near the top (see `QueryRunner`).
    """

    def __init__(self, dedup_break_streak: int):
        self.dedup_break_streak = dedup_break_streak
        self.known_streak = 0

    def observe(self, topped: bool, known: bool) -> bool:
        """True when the walk must stop after this product has been handled."""
        if not known:
            self.known_streak = 0
            return False
        if topped:
            return False
        self.known_streak += 1
        return self.known_streak >= self.dedup_break_streak


class FirstRunRule:
    """Where a first run stops: before the `limit`-th non-topped ad, which is not stored.

    The cap bounds *notifications*, so it does not apply when the first run is suppressed -
    stopping early there is what caused the 2026-09-20 flood: everything past the 50th stayed
    unknown to the query, so the next pass saw the rest of the catalog as new and sent 1 536
    messages in an hour. `limit` is a parameter so that a caller can read the constant from its
    own namespace at call time.
    """

    def __init__(self, ignore_first_run: bool, limit: int | None = None):
        self.ignore_first_run = ignore_first_run
        self.limit = NEW_PRODUCT_LOAD_MAX if limit is None else limit
        self.counter = 0

    def should_stop_before(self, topped: bool) -> bool:
        """Call once per product, before it is handled; True means stop without storing it."""
        if topped:
            return False
        self.counter += 1
        return self.counter >= self.limit and not self.ignore_first_run


def is_flooding(new_deliveries_so_far: int, limit: int | None = None) -> bool:
    """`limit` is a parameter for the same reason as `FirstRunRule`'s: the caller's own name for the cap."""
    return new_deliveries_so_far >= (MAX_NEW_ADS_NOTIFIED_PER_PASS if limit is None else limit)


def known_deliveries(query: Query, marketplace: str, external_ids: Collection[int]) -> dict[int, AdDelivery]:
    """This query's deliveries for those listings, keyed by external id: one query, with the ad.

    Keyed by the database's integer, so a caller holding a scraper's string id (Bazos HTML reads
    it from a URL) has to convert before looking it up.
    """
    deliveries = (
        AdDelivery.objects
        .filter(query=query, ad__marketplace=marketplace, ad__external_id__in=external_ids)
        .select_related("ad")
    )
    return {delivery.ad.external_id: delivery for delivery in deliveries}


def existing_ads(marketplace: str, external_ids: Collection[int]) -> dict[int, Ad]:
    """Stored listings for those ids whichever query found them, keyed by external id: one query."""
    ads = Ad.objects.filter(marketplace=marketplace, external_id__in=external_ids)
    return {ad.external_id: ad for ad in ads}


def resolve_ad(product: Ad) -> tuple[Ad, bool]:
    """The stored listing for `product`, or `product` itself once saved. The bool says it was new.

    An existing row comes back untouched, not refreshed from `product`: the global listing
    belongs to whichever query found it first. No geocoding happens here; the caller does that
    for a new ad.
    """
    existing = Ad.objects.filter(marketplace=product.marketplace, external_id=product.external_id).first()
    if existing is not None:
        return existing, False
    product.save()
    return product, True


def create_delivery(ad: Ad, query: Query, flooding: bool) -> bool:
    """This query's delivery for `ad`; True if it was created.

    `get_or_create` because a pass interrupted mid-walk (a block, a raise from the detail fetch,
    SIGTERM) leaves partial rows with no wrapping transaction, and the next pass replays from
    page 1: a plain create would then violate `unique_delivery_per_ad_query` on every pass.
    """
    _, created = AdDelivery.objects.get_or_create(
        ad=ad, query=query,
        defaults={
            "status": AdStatus.SUPPRESSED if flooding else AdStatus.PENDING,
            "filter_reason": FLOOD_SUPPRESSED_REASON if flooding else "",
        },
    )
    return created


def create_suppressed_delivery(ad: Ad, query: Query) -> bool:
    """A SUPPRESSED delivery with no reason, for a first run that must notify nobody; True if created.

    Not `create_delivery(..., flooding=True)`: that one records the cap as the reason, and this is
    not a cap. `get_or_create` for the same replay hazard.
    """
    _, created = AdDelivery.objects.get_or_create(ad=ad, query=query, defaults={"status": AdStatus.SUPPRESSED})
    return created


def record_price_change(known_ad: Ad, product: Ad) -> None:
    """Write a re-seen ad's new price: the history row, the ad itself, and every query's delivery."""
    logger.info(
        "Price changed for ad %d: %s -> %s",
        known_ad.pk, known_ad.price_raw, product.price_raw,
    )
    PriceChange.objects.create(
        ad=known_ad,
        old_price=known_ad.price_raw,
        new_price=product.price_raw,
        old_price_amount=known_ad.price,
        new_price_amount=product.price,
    )
    known_ad.price_raw = product.price_raw
    known_ad.price = product.price
    known_ad.price_type = product.price_type
    known_ad.save(update_fields=["price_raw", "price", "price_type"])
    # A price change is a fact about the AD — every query watching it
    # re-enters the filter. Unconditional, matching pre-split behaviour
    # (including un-suppressing a SUPPRESSED delivery — see
    # AD_DELIVERY_SPLIT.md §3.2).
    AdDelivery.objects.filter(ad=known_ad).update(status=AdStatus.PRICE_CHANGED)
