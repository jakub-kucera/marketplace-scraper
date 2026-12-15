"""Is this ad asking less than a dealer pays for the same thing?

One check, three readers: the `buyout_floor` filter rule, the daily digest's "Under the
mp.cz bid" section, and `manage.py buyout_floor_report`. They share it so the three can never
disagree about what "under" means.

The threshold is an executable price, not a prediction: an ad under it could be sold to mp.cz
the same day, before inspection risk (regrades, battery and charger deductions, none of which
are in the quote - `docs/research/marketplaces/MPCZ.md` §3). That is what makes it
independent of any per-category price model. It does not catch bait: a fake low price passes
this check exactly as it would pass a model's.
"""
import re
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings

from buyout.const import BUYOUT_FLOOR_GRADE, BUYOUT_FLOOR_MARGIN_CZK
from buyout.formatting import czk
from buyout.const import BUYOUT_FLOOR_MARKETPLACES
from buyout.matching import Match, ad_spec, asks_are_comparable, best_match, describe_key, link_ad
from marketplace.models import Ad, AdDelivery, AdStatus, PriceType

MAX_DIGEST_ROWS = 5
MAX_NAME_CHARS = 44

#: A cheap pre-filter before the extractors run on every ad of the day. Both extractors
#: decline anything without one of these words anyway; this only spares them the work.
_DEVICE_WORD = re.compile(r"mac\s*book|i\s*phone|ifon|ajfon|\bmba\b|\bmbp\b", re.IGNORECASE)


@dataclass
class FloorCheck:
    ad: Ad
    key: str
    match: Match
    grade: str
    bid: int
    margin: int

    @property
    def gap(self) -> int:
        """Crowns under the bid; negative when the ask is above it."""
        return self.bid - (self.ad.price or 0)

    @property
    def under(self) -> bool:
        return self.gap >= self.margin


def check_floor(ad: Ad, *, persist: bool = True) -> FloorCheck | None:
    """The comparison, or None when there is nothing to compare.

    `persist` stores the ad's parse as a `BuyoutLink` (which is what puts the bid on the Ad
    page); the report passes False so a readout never writes.
    """
    if not ad.price or ad.price <= 0 or ad.price_type != PriceType.EXACT or not asks_are_comparable(ad):
        return None
    if persist:
        key = link_ad(ad).spec_key
    else:
        key = ad_spec(ad).key
    if not key:
        return None
    match = best_match(key)
    if match is None:
        return None
    grade = getattr(settings, "BUYOUT_FLOOR_GRADE", BUYOUT_FLOOR_GRADE)
    bid = match.bid(grade)
    if not bid:
        return None
    return FloorCheck(ad, key, match, grade, bid,
                      getattr(settings, "BUYOUT_FLOOR_MARGIN_CZK", BUYOUT_FLOOR_MARGIN_CZK))


def checks_since(since: datetime, *, until: datetime | None = None, persist: bool = True) -> list[FloorCheck]:
    """Every comparable ad created in the window, compared, whether under or not."""
    ads = Ad.objects.filter(
        created__gte=since, price__gt=0, price_type=PriceType.EXACT,
        marketplace__in=getattr(settings, "BUYOUT_FLOOR_MARKETPLACES", BUYOUT_FLOOR_MARKETPLACES),
    )
    if until is not None:
        ads = ads.filter(created__lte=until)
    checks = []
    for ad in ads.order_by("pk").iterator():
        if not _DEVICE_WORD.search(ad.name or ""):
            continue
        check = check_floor(ad, persist=persist)
        if check is not None:
            checks.append(check)
    return checks


def _sent(ad_ids: list[int]) -> set[int]:
    return set(AdDelivery.objects.filter(ad_id__in=ad_ids, status=AdStatus.SENT).values_list("ad_id", flat=True))


def digest_section(*, since: datetime, now: datetime):
    """The daily digest's view of the floor: what the rule would have let through.

    Independent of whether any query enables the rule, so in shadow mode it is exactly what
    turning the rule on would add. "Never surfaced" is the shadow-mode decision input, as on
    the price model's section: an ad nobody heard about is what the rule would contribute.
    Links every comparable ad of the day as a side effect, which is what fills the Ad page.
    """
    from marketplace.digest.collect import DigestSection

    under = sorted((c for c in checks_since(since, until=now) if c.under), key=lambda c: -c.gap)
    if not under:
        return None
    shown = under[:MAX_DIGEST_ROWS]
    sent = _sent([c.ad.pk for c in shown])
    lines = []
    for check in shown:
        name = check.ad.name if len(check.ad.name) <= MAX_NAME_CHARS else check.ad.name[: MAX_NAME_CHARS - 1] + "…"
        heard = "notified anyway" if check.ad.pk in sent else "**never surfaced**"
        lines.append(
            f"**{czk(check.gap)} under** · {czk(check.ad.price)} vs {check.grade} bid {czk(check.bid)} · "
            f"[{name}]({check.ad.url}) · {heard}"
        )
    return DigestSection(f"Under the mp.cz bid · {len(under)} in 24 h", lines)


def report_lines(checks: list[FloorCheck]) -> list[str]:
    """What the report prints: the ads under the margin, then how the count moves with it."""
    under = sorted((c for c in checks if c.under), key=lambda c: -c.gap)
    margin = checks[0].margin if checks else getattr(settings, "BUYOUT_FLOOR_MARGIN_CZK", BUYOUT_FLOOR_MARGIN_CZK)
    sent = _sent([c.ad.pk for c in under])
    lines = [f"{len(checks)} comparable ad(s); {len(under)} ad(s) at least {czk(margin)} under the bid", ""]
    for c in under:
        lines.append(
            f"{czk(c.gap):>10} under  {czk(c.ad.price):>10} vs {c.grade} {czk(c.bid):>10}  "
            f"{'sent' if c.ad.pk in sent else '    '}  {describe_key(c.key)} | {c.ad.name} | {c.ad.url}"
        )
    lines += ["", "How the count moves with the margin:"]
    for threshold in (0, 500, 1000, 2000, 3000, 5000):
        lines.append(f"  under by ≥{czk(threshold)}: {sum(1 for c in checks if c.gap >= threshold)}")
    return lines
