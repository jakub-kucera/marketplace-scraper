"""Which mp.cz variant an ad is, and what mp.cz bids for it.

**Both sides are parsed by the same extractors** - `marketplace/pricing/features.py` for
MacBooks and `features_iphone.py` for iPhones - so "what the price model thinks this is" and
"what the bid is for" cannot disagree. They are called directly rather than through the price
model registry, because both models claim only HTML-Bazos ads and a dealer's bid does not
depend on which scraper found the listing.

A key is the identity of a configuration, nothing more: `mac|air|m2_base|13|8|256`,
`iphone|15|pro|128`. Year, colour and CPU core count are left out on purpose - mp.cz prices
them (a 2022 and a 2024 MacBook Air M2 are two variants) but sellers rarely state them, so
every ambiguity is resolved the same way: **the lowest bid among the variants that fit**.
That keeps every "asking below the bid" claim downstream conservative. The one component an
ad may leave out is a MacBook's screen size, written as `*`.

Nothing here touches the network; a match is a dictionary lookup over the stored catalogue,
which is what makes it safe inside `run_filter` and `run_sender`.
"""
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db.models import Prefetch
from django.utils import timezone

from buyout.const import BUYOUT_FLOOR_MARKETPLACES
from buyout.formatting import czk
from buyout.models import BuyoutLink, BuyoutQuote, BuyoutVariant
from marketplace.models import PriceType
from marketplace.pricing import features as mac_features
from marketplace.pricing import features_iphone as iphone_features

#: Bump whenever a change here would parse any ad differently; stored links from an older
#: version are recomputed when next read.
MATCHER_VERSION = 1

NOT_A_DEVICE = "not a MacBook or iPhone"
INCOMPLETE = "specs incomplete"
NOT_A_PLAIN_SALE = "damaged, locked or not a plain sale"

#: Variants mp.cz has not listed for this long no longer stand behind a bid. The watched
#: set is re-priced at least weekly, so two weeks is a missed refresh plus margin. A variant
#: that drops out of a re-price is closed the same day by "no longer offered" rows; this is
#: only the backstop for one that is never re-priced at all.
STALE_AFTER = timedelta(days=14)

#: A model the daily index has not listed for this long no longer stands behind any bid.
#: Unlike a variant's `last_seen` (refreshed only when the model is re-priced, which may be
#: weekly), a model's is refreshed by every daily index, so a short window is safe. If the
#: index itself is broken for that long, every bid disappears and every reader goes
#: neutral - the right direction to fail in.
MODEL_GONE_AFTER = timedelta(days=3)

WILDCARD = "*"
MAC_SCREENS = ("13", "14", "15", "16")
_IPHONE_NOT_A_PLAIN_SALE = ("damage", "locked", "reservation", "swap", "multipack", "marked_sold", "bundle_other")


@dataclass(frozen=True)
class AdSpec:
    key: str
    declined_reason: str


@dataclass
class Match:
    variant: BuyoutVariant
    candidates: int
    quotes: dict[str, BuyoutQuote] = field(default_factory=dict)

    def bid(self, grade: str) -> int | None:
        quote = self.quotes.get(grade)
        return quote.bid_czk if quote else None

    def ask(self, grade: str) -> int | None:
        quote = self.quotes.get(grade)
        return quote.ask_czk if quote else None


def _screen_bucket(family: str, screen: float | None) -> str | None:
    if screen is None:
        return None
    if family == "air":
        return "15" if screen >= 14.5 else "13"
    return "16" if screen >= 15.5 else "14" if screen >= 13.8 else "13"


def _mac_key(feats: dict, *, allow_wildcard: bool) -> str | None:
    if feats.get("family") not in ("air", "pro") or feats.get("chip_brand") != "apple":
        return None
    gen, variant, ram, ssd = feats.get("chip_gen"), feats.get("chip_variant"), feats.get("ram_gb"), feats.get("ssd_gb")
    if gen is None or variant is None or ram is None or ssd is None:
        return None
    screen = _screen_bucket(feats["family"], feats.get("screen"))
    if screen is None and not allow_wildcard:
        return None
    return f"mac|{feats['family']}|m{gen}_{variant}|{screen or WILDCARD}|{int(ram)}|{int(ssd)}"


def _iphone_key(feats: dict) -> str | None:
    if feats.get("kind") != "iphone":
        return None
    gen, tier, storage = feats.get("gen_label"), feats.get("tier"), feats.get("storage_gb")
    if gen is None or tier is None or storage is None:
        return None
    return f"iphone|{gen}|{str(tier).replace(' ', '')}|{int(storage)}"


def variant_spec_key(name: str, device_type: str) -> str:
    """The key for one of mp.cz's own variant names, or "" when the extractors cannot read it."""
    if device_type == "notebooky":
        return _mac_key(mac_features.extract(name, ""), allow_wildcard=False) or ""
    if device_type == "telefony":
        return _iphone_key(iphone_features.extract(name)) or ""
    return ""


def ad_spec(ad) -> AdSpec:
    """The key for an ad, or why there is none. Pure: no database, no network."""
    title, description = ad.name or "", ad.short_description or ""
    iphone = iphone_features.extract(title, description)
    if iphone["kind"] == "iphone":
        if any(iphone.get(flag) for flag in _IPHONE_NOT_A_PLAIN_SALE):
            return AdSpec("", NOT_A_PLAIN_SALE)
        key = _iphone_key(iphone)
        return AdSpec(key, "") if key else AdSpec("", INCOMPLETE)
    if iphone["kind"] == "parts":
        return AdSpec("", NOT_A_PLAIN_SALE)
    if iphone["kind"] in ("wtb", "accessory"):
        return AdSpec("", NOT_A_DEVICE)

    mac = mac_features.extract(title, description)
    if mac["kind"] != "macbook" or iphone_features.WTB.search(iphone_features.norm(title)):
        return AdSpec("", NOT_A_DEVICE)
    if mac.get("defect"):
        return AdSpec("", NOT_A_PLAIN_SALE)
    key = _mac_key(mac, allow_wildcard=True)
    return AdSpec(key, "") if key else AdSpec("", INCOMPLETE)


def _expand(key: str) -> list[str]:
    if WILDCARD not in key.split("|"):
        return [key]
    return [key.replace(f"|{WILDCARD}|", f"|{screen}|") for screen in MAC_SCREENS]


def _sort_bid(quotes: dict[str, BuyoutQuote]) -> int:
    for grade in ("B", "A", "C", "A+", "D"):
        bid = quotes[grade].bid_czk if grade in quotes else None
        if bid is not None:
            return bid
    return 10**9


def best_match(key: str) -> Match | None:
    """The variant with the lowest bid among those `key` fits, with its current quotes.

    Two queries when anything fits (the variants, then their quotes), one when nothing does.
    """
    if not key:
        return None
    now = timezone.now()
    variants = list(
        BuyoutVariant.objects.filter(spec_key__in=_expand(key), last_seen__gte=now - STALE_AFTER,
                                     model__last_seen__gte=now - MODEL_GONE_AFTER)
        .prefetch_related(Prefetch("quotes", queryset=BuyoutQuote.objects.order_by("-observed_at", "-pk")))
    )
    priced = [(v, v.current_quotes()) for v in variants]
    priced = [(v, q) for v, q in priced if q]
    if not priced:
        return None
    variant, quotes = min(priced, key=lambda vq: (_sort_bid(vq[1]), vq[0].pk))
    return Match(variant, len(priced), quotes)


def asks_are_comparable(ad) -> bool:
    """Whether this ad's asking price may be set against a bid (`BUYOUT_FLOOR_MARKETPLACES`).

    Matching still covers every marketplace - what a configuration is worth does not depend
    on where it is listed - but a gap is only meaningful against an ask that is a real,
    local, plain CZK price.
    """
    return ad.marketplace in getattr(settings, "BUYOUT_FLOOR_MARKETPLACES", BUYOUT_FLOOR_MARKETPLACES)


def link_ad(ad) -> BuyoutLink:
    """The stored parse for `ad`, computed now if missing or made by an older matcher."""
    existing = BuyoutLink.objects.filter(ad=ad).first()
    if existing is not None and existing.matcher_version == MATCHER_VERSION:
        return existing
    spec = ad_spec(ad)
    link, _ = BuyoutLink.objects.update_or_create(
        ad=ad, defaults={"spec_key": spec.key, "declined_reason": spec.declined_reason,
                         "matcher_version": MATCHER_VERSION},
    )
    return link


def bid_line(ad) -> str:
    """One notification line about what mp.cz pays for this, or "".

    Read-only: it parses the ad itself rather than through `link_ad`, so rendering a message
    never writes. An ad that is not a comparable device costs no query at all.
    """
    spec = ad_spec(ad)
    if not spec.key:
        return ""
    match = best_match(spec.key)
    if match is None:
        return ""
    bids = [(g, match.bid(g)) for g in ("B", "A") if match.bid(g)]
    if not bids:
        return ""
    line = "mp.cz buyout: " + " / ".join(f"{g} {czk(b)}" for g, b in bids)
    if match.candidates > 1:
        line += f" (lowest of {match.candidates} configurations)"
    if match.ask("B"):
        line += f" · resells B {czk(match.ask('B'))}"
    reference_grade, reference = bids[0]
    if ad.price and ad.price_type == PriceType.EXACT and asks_are_comparable(ad):
        gap = ad.price - reference
        if gap < 0:
            line += f" · asking {czk(-gap)} under the {reference_grade} bid"
        elif gap > 0:
            line += f" · asking {czk(gap)} over the {reference_grade} bid"
        else:
            line += f" · asking exactly the {reference_grade} bid"
    return line


def describe_key(key: str) -> str:
    """`mac|air|m2_base|13|8|256` -> `MacBook Air 13" M2 8GB/256GB`."""
    parts = key.split("|")
    if parts[0] == "mac" and len(parts) == 6:
        _, family, chip, screen, ram, ssd = parts
        gen, _, variant = chip.partition("_")
        chip_label = gen.upper() + ("" if variant == "base" else f" {variant.title()}")
        size = "" if screen == WILDCARD else f' {screen}"'
        storage = f"{int(ssd) // 1000}TB" if int(ssd) >= 1000 else f"{ssd}GB"
        return f"MacBook {family.title()}{size} {chip_label} {ram}GB/{storage}"
    if parts[0] == "iphone" and len(parts) == 4:
        _, gen, tier, storage = parts
        tier_label = {"base": "", "promax": " Pro Max"}.get(tier, f" {tier.title()}")
        size = f"{int(storage) // 1000}TB" if int(storage) >= 1000 else f"{storage}GB"
        return f"iPhone {gen}{tier_label} {size}"
    return key
