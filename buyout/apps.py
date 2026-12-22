from datetime import time

from django.apps import AppConfig
from django.conf import settings


class BuyoutConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "buyout"
    verbose_name = "Buyout prices"

    def ready(self) -> None:
        """Everything this app adds to the pipeline is registered from here.

        The dependency points inward, as with `refprice` and `llm`: `marketplace` never
        imports `buyout`, so deleting this app breaks nothing there.
        """
        self._register_schedule()
        self._register_jobs()
        self._register_message_line()
        self._register_floor()

    @staticmethod
    def _register_floor() -> None:
        """The opt-in rule, and the digest section that reads it while it is in shadow mode.

        `opt_in=True` keeps the rule out of `DEFAULT_RULE_NAMES`, as `price_model` and
        `reference_price` are: it is inverted, so on by default it would mute every query.
        """
        from buyout.floor import digest_section
        from buyout.rules import BuyoutFloorRule
        from marketplace.digest.collect import register_digest_section
        from marketplace.filters import register_rule

        register_rule(BuyoutFloorRule(), opt_in=True)
        register_digest_section(digest_section)

    @staticmethod
    def _register_message_line() -> None:
        """The bid under every notification about a device mp.cz buys. Read-only, and free
        for an ad that is not a MacBook or an iPhone."""
        from buyout.matching import bid_line
        from marketplace.models import register_message_line

        register_message_line(bid_line)

    @staticmethod
    def _register_schedule() -> None:
        """Daily at 07:00, so the morning's notifications compare against today's bids.

        One run is ~68 requests and under a minute; it flags what moved and queues the
        chunked re-price itself. Cadence is editable in the admin afterwards - tighten it
        around a launch week if bids start moving intraday.

        Opt-in, so a copy of this public repo does not start requesting mp.cz unasked. The
        tasks check the setting too: `ensure_schedules` never deletes a row, so one created
        while it was on keeps firing.
        """
        if not settings.BUYOUT_ENABLED:
            return

        from django_q.models import Schedule

        from buyout.jobs import REFRESH_BUYOUT_INDEX
        from marketplace.jobs import ScheduleSpec, register_schedule

        register_schedule(
            "refresh-buyout-index",
            ScheduleSpec(REFRESH_BUYOUT_INDEX, Schedule.DAILY, at=time(7, 0)),
        )

    @staticmethod
    def _register_jobs() -> None:
        from buyout.jobs import PRICE_BUYOUT_MODELS, REFRESH_BUYOUT_INDEX
        from marketplace.jobs import JobSpec, register_job

        register_job(JobSpec(REFRESH_BUYOUT_INDEX, "Refresh mp.cz buyout index"))
        register_job(JobSpec(PRICE_BUYOUT_MODELS, "Price flagged mp.cz buyout models"))
