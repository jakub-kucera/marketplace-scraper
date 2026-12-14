"""Keeping the buyout catalogue current: a cheap daily index, and a re-price of what moved.

**The index** walks `type-devices -> manufacturers -> meta-masters` (~68 requests for all
~4,100 mp.cz models) and records each model's top bid. A watched model is flagged for
re-pricing when that bid moves, when it is new, or when it has gone longer than
`BUYOUT_REPRICE_MAX_AGE_DAYS` without a re-price. The last reason is the safety net for the
one assumption this design rests on: that a repriced variant always moves its model's top
bid. Changes that only the safety net finds are written with `QuoteTrigger.AGE`, which is
what makes that assumption testable rather than hoped for.

**The re-price** costs `1 + variants` requests per model: one `attr-choices` (which also
discovers new variants) and one `qualities` per variant through its cached product id.
`color-choices` runs only for a variant seen for the first time, or when mp.cz says the
cached id no longer exists.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from buyout.const import BUYOUT_REPRICE_MAX_AGE_DAYS, BUYOUT_WATCHED, PROVIDER_MPCZ
from buyout.matching import variant_spec_key
from buyout.models import BuyoutModel, BuyoutQuote, BuyoutVariant, FlagReason, QuoteTrigger
from buyout.providers.mpcz import GradeQuote, UnknownDevice

logger = logging.getLogger(__name__)

_TRIGGER_FOR_FLAG: dict[str, str] = {
    FlagReason.INDEX: QuoteTrigger.INDEX,
    FlagReason.AGE: QuoteTrigger.AGE,
    FlagReason.MANUAL: QuoteTrigger.MANUAL,
}


@dataclass
class IndexResult:
    seen: int = 0
    new: int = 0
    moved: int = 0
    withdrawn: int = 0
    flagged: int = 0

    def summary(self) -> str:
        return (f"{self.seen} models, {self.new} new, {self.moved} top bids moved, "
                f"{self.withdrawn} withdrawn, {self.flagged} flagged for pricing")


@dataclass
class PricingResult:
    variants: int = 0
    written: int = 0
    #: Quote changes on a model the index had not flagged - see the module docstring.
    missed_by_index: int = 0


def is_watched(device_type: str, manufacturer: str, watched: tuple[str, ...] | None = None) -> bool:
    patterns = watched if watched is not None else getattr(settings, "BUYOUT_WATCHED", BUYOUT_WATCHED)
    return f"{device_type}/{manufacturer}" in patterns or f"{device_type}/*" in patterns


def _flag_for(row: BuyoutModel, moved: bool, now: datetime, max_age: timedelta) -> str:
    """Why a watched, already-known model needs a re-price now, or "" if it does not."""
    if moved:
        return FlagReason.INDEX
    if row.priced_at is None:
        return FlagReason.NEW
    if row.priced_at < now - max_age:
        return FlagReason.AGE
    return ""


def refresh_index(client, *, now: datetime | None = None) -> IndexResult:
    now = now or timezone.now()
    max_age = timedelta(days=getattr(settings, "BUYOUT_REPRICE_MAX_AGE_DAYS", BUYOUT_REPRICE_MAX_AGE_DAYS))
    existing = {m.seo_name: m for m in BuyoutModel.objects.filter(provider=PROVIDER_MPCZ)}
    result = IndexResult()
    to_create: list[BuyoutModel] = []
    to_update: dict[str, BuyoutModel] = {}
    seen: set[str] = set()

    for device_type in client.device_types():
        for manufacturer in client.manufacturers(device_type):
            for listed in client.models(device_type, manufacturer):
                # A model listed under two brands would otherwise be created twice.
                if listed.seo_name in seen:
                    continue
                seen.add(listed.seo_name)
                result.seen += 1
                watched = is_watched(device_type, manufacturer)
                row = existing.get(listed.seo_name)
                if row is None:
                    row = BuyoutModel(
                        provider=PROVIDER_MPCZ, device_type=device_type, manufacturer=manufacturer,
                        seo_name=listed.seo_name, name=listed.name, max_bid_czk=listed.max_bid,
                        first_seen=now, last_seen=now,
                        needs_pricing=watched, flag_reason=FlagReason.NEW if watched else "",
                    )
                    to_create.append(row)
                    result.new += 1
                    continue
                moved = row.max_bid_czk != listed.max_bid
                result.moved += moved
                row.name, row.max_bid_czk, row.last_seen = listed.name, listed.max_bid, now
                row.device_type, row.manufacturer = device_type, manufacturer
                if watched:
                    reason = _flag_for(row, moved, now, max_age)
                    # INDEX outranks a pending AGE/NEW: it is the more informative label for
                    # the validation count, and the re-price is owed either way.
                    if reason and (not row.needs_pricing or reason == FlagReason.INDEX):
                        row.needs_pricing, row.flag_reason = True, reason
                to_update[row.seo_name] = row

    with transaction.atomic():
        BuyoutModel.objects.bulk_create(to_create, batch_size=500)
        BuyoutModel.objects.bulk_update(
            list(to_update.values()),
            ["name", "max_bid_czk", "last_seen", "device_type", "manufacturer", "needs_pricing", "flag_reason"],
            batch_size=500,
        )
    result.withdrawn = len(set(existing) - set(to_update))
    result.flagged = BuyoutModel.objects.filter(provider=PROVIDER_MPCZ, needs_pricing=True).count()
    return result


def _quotes_with_rediscovery(client, variant: BuyoutVariant) -> list[GradeQuote] | None:
    """Price through the cached product id, rediscovering it once if mp.cz no longer knows it."""
    if not variant.price_seo_name:
        variant.price_seo_name = client.first_product(variant.seo_name) or ""
        if not variant.price_seo_name:
            return None
    try:
        return client.quotes(variant.price_seo_name)
    except UnknownDevice:
        fresh = client.first_product(variant.seo_name) or ""
        if not fresh or fresh == variant.price_seo_name:
            logger.warning("mp.cz no longer prices %s", variant.seo_name)
            variant.price_seo_name = ""
            return None
        variant.price_seo_name = fresh
        return client.quotes(fresh)


def _changed_rows(variant: BuyoutVariant, quotes: list[GradeQuote], trigger: str, now: datetime) -> list[BuyoutQuote]:
    """New rows for every grade whose bid or ask differs from its newest row."""
    latest = variant.latest_quotes()
    rows = []
    offered = set()
    for quote in quotes:
        offered.add(quote.grade)
        previous = latest.get(quote.grade)
        if previous is not None and (previous.bid_czk, previous.ask_czk) == (quote.bid, quote.ask):
            continue
        rows.append(BuyoutQuote(
            variant=variant, grade=quote.grade, bid_czk=quote.bid, ask_czk=quote.ask, observed_at=now,
            trigger=QuoteTrigger.FIRST if previous is None else trigger,
        ))
    for grade, previous in latest.items():
        if grade not in offered and previous.bid_czk is not None:
            rows.append(BuyoutQuote(variant=variant, grade=grade, bid_czk=None, ask_czk=None,
                                    observed_at=now, trigger=trigger))
    return rows


def price_model(client, model: BuyoutModel, *, now: datetime | None = None) -> PricingResult:
    now = now or timezone.now()
    trigger = _TRIGGER_FOR_FLAG.get(model.flag_reason, QuoteTrigger.MANUAL)
    listed = client.variants(model.seo_name)
    known = {v.seo_name: v for v in model.variants.prefetch_related("quotes")}
    result = PricingResult()
    new_rows: list[BuyoutQuote] = []

    for item in listed:
        variant = known.get(item.seo_name)
        if variant is None:
            variant = BuyoutVariant(model=model, seo_name=item.seo_name, first_seen=now)
        variant.name, variant.attribute, variant.last_seen = item.name, item.attribute, now
        variant.spec_key = variant_spec_key(item.name, model.device_type)
        quotes = _quotes_with_rediscovery(client, variant)
        variant.save()
        result.variants += 1
        # None means mp.cz itself answered that it cannot price this (no colour product, or
        # a 422 even after rediscovery) - a network failure raises instead. Pricing it as an
        # empty answer writes "no longer offered" rows for every grade it had, so its last
        # real bids stop being current and every reader falls back to neutral rather than
        # comparing asks against a bid mp.cz no longer makes. `last_seen` still advances:
        # the variant IS still listed, which is what that column means.
        rows = _changed_rows(variant, quotes or [], trigger, now)
        result.written += len(rows)
        result.missed_by_index += sum(1 for r in rows if r.trigger == QuoteTrigger.AGE)
        new_rows.extend(rows)

    # A variant missing from attr-choices is a configuration mp.cz no longer buys - as of
    # today, not after `matching.STALE_AFTER` runs out. Its grades get "no longer offered"
    # rows; the real-bid rows before them stay as history, and `last_seen` is left alone,
    # because it is not listed.
    listed_seos = {item.seo_name for item in listed}
    for seo, variant in known.items():
        if seo in listed_seos:
            continue
        rows = _changed_rows(variant, [], trigger, now)
        result.written += len(rows)
        result.missed_by_index += sum(1 for r in rows if r.trigger == QuoteTrigger.AGE)
        new_rows.extend(rows)

    with transaction.atomic():
        BuyoutQuote.objects.bulk_create(new_rows)
        model.needs_pricing, model.flag_reason, model.priced_at = False, "", now
        model.save(update_fields=["needs_pricing", "flag_reason", "priced_at"])
    return result
