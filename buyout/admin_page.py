"""The admin's "Buyout" page: is the catalogue current, and can the daily index be trusted.

Hosted on `BuyoutModelAdmin` rather than as a card on the Market page because the Market
page lives in `marketplace`, which must not import this app.

The number this page exists for is **"changes the index missed"**: quote changes found only
by the periodic re-price, on models whose top bid did not move. While it is zero, the ~68
request daily index is enough on its own; the first non-zero week is the evidence that it
is not (`buyout/const.py`, `BUYOUT_REPRICE_MAX_AGE_DAYS`).
"""
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.db.models import Max
from django.shortcuts import render
from django.utils import timezone

from buyout.catalog import is_watched
from buyout.formatting import czk
from buyout.models import BuyoutModel, BuyoutQuote, BuyoutVariant, QuoteTrigger

RECENT_ROWS = 15


def _recent_changes():
    """The newest real price changes, each with the value it replaced."""
    changes = list(
        BuyoutQuote.objects.exclude(trigger=QuoteTrigger.FIRST)
        .select_related("variant").order_by("-observed_at", "-pk")[:RECENT_ROWS]
    )
    rows = []
    for quote in changes:
        before = (
            BuyoutQuote.objects.filter(variant=quote.variant, grade=quote.grade, observed_at__lt=quote.observed_at)
            .order_by("-observed_at", "-pk").first()
        )
        rows.append({
            "variant": quote.variant,
            "grade": quote.grade,
            "old": czk(before.bid_czk) if before else "—",
            "new": "no longer offered" if quote.bid_czk is None else czk(quote.bid_czk),
            "when": quote.observed_at,
            "missed": quote.trigger == QuoteTrigger.AGE,
        })
    return rows


def buyout_view(request):
    if not request.user.is_staff:
        raise PermissionDenied

    now = timezone.now()
    last_index = BuyoutModel.objects.aggregate(at=Max("last_seen"))["at"]
    pairs = BuyoutModel.objects.values_list("device_type", "manufacturer").distinct()
    watched_pairs = [p for p in pairs if is_watched(*p)]
    models = BuyoutModel.objects.all()
    watched_q = BuyoutModel.objects.none()
    for device_type, manufacturer in watched_pairs:
        watched_q = watched_q | BuyoutModel.objects.filter(device_type=device_type, manufacturer=manufacturer)

    context = {
        "title": "Buyout prices",
        "last_index": last_index,
        "models_total": models.count(),
        "models_watched": watched_q.count(),
        "withdrawn": models.filter(last_seen__lt=last_index).count() if last_index else 0,
        "flagged": models.filter(needs_pricing=True).count(),
        "variants_priced": BuyoutVariant.objects.filter(quotes__isnull=False).distinct().count(),
        "oldest_price": watched_q.exclude(priced_at=None).order_by("priced_at").values_list("priced_at", flat=True).first(),
        "changes_7d": BuyoutQuote.objects.exclude(trigger=QuoteTrigger.FIRST).filter(observed_at__gte=now - timedelta(days=7)).count(),
        "missed_14d": BuyoutQuote.objects.filter(trigger=QuoteTrigger.AGE, observed_at__gte=now - timedelta(days=14)).count(),
        "recent": _recent_changes(),
    }
    return render(request, "admin/buyout.html", context)
