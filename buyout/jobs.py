"""mp.cz buyout prices as queued tasks.

These live here rather than in `marketplace/jobs.py` for the reason the app is built
around: the dependency points inward. The schedule and the run-a-job entries are
contributed through `marketplace.jobs` at `AppConfig.ready()`.

**mp.cz, not Bazos.** Nothing here touches the Tor session, so `@defers_when_blocked` does
not apply; a refusing mp.cz is an ordinary request error.
"""
import logging

import requests
from django.conf import settings
from django_q.tasks import async_task

from buyout.catalog import price_model, refresh_index
from buyout.const import BUYOUT_MAX_CHUNK_ROUNDS, BUYOUT_PRICING_CHUNK_SIZE
from buyout.models import BuyoutModel
from buyout.providers.mpcz import MpczClient

logger = logging.getLogger(__name__)

#: Dotted paths, because that is what django-q2 persists in a `Schedule` row.
REFRESH_BUYOUT_INDEX = "buyout.jobs.refresh_buyout_index"
PRICE_BUYOUT_MODELS = "buyout.jobs.price_buyout_models"

DISABLED = "disabled: BUYOUT_ENABLED is off, nothing requested from mp.cz"


def refresh_buyout_index() -> str:
    """Record every model's top bid, flag what needs a re-price, and queue that re-price."""
    if not settings.BUYOUT_ENABLED:
        return DISABLED

    result = refresh_index(MpczClient())
    summary = result.summary()
    if result.flagged:
        async_task(PRICE_BUYOUT_MODELS)
        summary += " | pricing queued"
    logger.info("Buyout index: %s", summary)
    return summary


def price_buyout_models(rounds_left: int | None = None) -> str:
    """Re-price one chunk of flagged models, then re-enqueue while any remain flagged.

    Chunked because `Q_CLUSTER["workers"] = 1`: a full re-price of the watched set as one
    task would hold the only worker for ~10 minutes. Same two stops as the delisting sweep,
    for the same reason - a re-enqueueing task that cannot finish is a loop that looks like
    progress: the round budget, and a chunk that priced nothing.

    One model failing is logged and left flagged, so it is retried by the next chunk and
    the next day; a chunk where *every* model failed raises, because an unreachable mp.cz
    reported as a green row would be invisible.
    """
    if not settings.BUYOUT_ENABLED:
        return DISABLED

    chunk = getattr(settings, "BUYOUT_PRICING_CHUNK_SIZE", BUYOUT_PRICING_CHUNK_SIZE)
    rounds_left = getattr(settings, "BUYOUT_MAX_CHUNK_ROUNDS", BUYOUT_MAX_CHUNK_ROUNDS) if rounds_left is None else rounds_left
    due = list(BuyoutModel.objects.filter(needs_pricing=True).order_by("priced_at", "pk")[:chunk])
    if not due:
        return "nothing to price"

    client = MpczClient()
    priced = written = missed = 0
    failures: list[str] = []
    for model in due:
        try:
            result = price_model(client, model)
        except requests.RequestException as exc:
            logger.warning("Could not price %s: %s", model.seo_name, exc)
            failures.append(f"{model.seo_name}: {exc}")
            continue
        priced += 1
        written += result.written
        missed += result.missed_by_index

    if not priced:
        raise RuntimeError(f"no model could be priced ({len(failures)} failed); first: {failures[0]}")

    summary = f"priced {priced} models, {written} quote changes, {missed} missed by the index"
    if failures:
        summary += f", {len(failures)} failed"
    remaining = BuyoutModel.objects.filter(needs_pricing=True).count()
    if remaining == 0:
        return f"{summary} | done"
    if rounds_left <= 1:
        return f"{summary} | {remaining} still flagged, round budget spent - stopping"
    async_task(PRICE_BUYOUT_MODELS, rounds_left=rounds_left - 1)
    return f"{summary} | {remaining} still flagged, next chunk queued"
