"""`buyout_floor`: send only ads asking at least a margin below what mp.cz pays.

**Registered but not in `DEFAULT_RULE_NAMES`**, exactly as `price_model` and
`reference_price` ship, for the same reason: it is inverted relative to the other rules (it
answers "is there a reason to *send* this?"), so defaulting it on would mute every existing
query. A query opts in by naming it in `filter_rule_names`.

**Shadow mode is on by default** (`BUYOUT_FLOOR_SHADOW_MODE`): the rule still links each ad
it sees, but never decides. Read what it would have done in the daily digest, or over a
longer window with `manage.py buyout_floor_report`.

**Every uncertain path is neutral**, as with `price_model`: no comparable configuration, no
bid, no numeric price, or a failure inside the check all PASS. As with `price_model`, that
means a query relying on this rule alone would pass everything it cannot judge - keep the
query's own keywords narrow.

**No network.** `run_filter` holds `select_for_update` locks while rules run; a match is a
lookup over the stored catalogue.
"""
import logging

from django.conf import settings

from buyout.const import BUYOUT_FLOOR_SHADOW_MODE
from buyout.floor import check_floor
from buyout.formatting import czk
from marketplace.filters import FilterResult
from marketplace.models import AdDelivery

logger = logging.getLogger(__name__)


class BuyoutFloorRule:
    name = "buyout_floor"

    def apply(self, delivery: AdDelivery) -> tuple[FilterResult, str | None]:
        try:
            check = check_floor(delivery.ad)
        except Exception:
            # An enhancement, not a gate: a bug here must not stop the filter.
            logger.exception("Buyout floor check failed for ad %s; passing", delivery.ad_id)
            return FilterResult.PASS, None
        if check is None:
            return FilterResult.PASS, None
        if getattr(settings, "BUYOUT_FLOOR_SHADOW_MODE", BUYOUT_FLOOR_SHADOW_MODE):
            return FilterResult.PASS, None
        if check.under:
            return FilterResult.PASS, None
        # The bar is in the reason, not just the numbers: while the margin is being tuned,
        # "by how much did it miss, and against what" is the question, and `filter_reason`
        # is the only place that survives.
        return FilterResult.REJECT, (
            f"not under the mp.cz floor: asks {czk(delivery.ad.price)} vs {check.grade} bid "
            f"{czk(check.bid)} (needs ≤ {czk(check.bid - check.margin)})"
        )
