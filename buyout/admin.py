"""The buyout catalogue in the admin: what mp.cz bids today, and how that has moved.

`BuyoutQuote` has no changelist of its own - a quote means nothing without its variant, so
the history is an inline on the variant, and the cross-catalogue view is the Buyout page.

**The wiring onto `AdAdmin` happens here, not in `marketplace/admin.py`**, as `refprice` and
`llm` do it: the dependency points inward.
"""
from django.contrib import admin, messages
from django.db.models import Prefetch
from django.urls import reverse
from django.utils.html import format_html
from django_q.tasks import async_task
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action as unfold_action

from buyout.catalog import is_watched
from buyout.formatting import czk
from buyout.jobs import PRICE_BUYOUT_MODELS
from buyout.matching import Match, best_match, describe_key, link_ad
from buyout.models import BuyoutLink, BuyoutModel, BuyoutQuote, BuyoutVariant, FlagReason, Grade
from marketplace.admin import AdAdmin
from marketplace.models import PriceType

GRADE_ORDER = [g.value for g in Grade]


def _bids(variant: BuyoutVariant) -> str:
    current = variant.current_quotes()
    return " · ".join(f"{g} {czk(current[g].bid_czk)}" for g in GRADE_ORDER if g in current) or "-"


def _with_quotes(queryset):
    return queryset.prefetch_related(Prefetch("quotes", queryset=BuyoutQuote.objects.order_by("-observed_at", "-pk")))


class BuyoutVariantInline(TabularInline):
    model = BuyoutVariant
    extra = 0
    fields = ("name", "bids", "last_seen")
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return _with_quotes(super().get_queryset(request))

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    @admin.display(description="Current bids")
    def bids(self, obj: BuyoutVariant) -> str:
        return _bids(obj)


class BuyoutQuoteInline(TabularInline):
    model = BuyoutQuote
    extra = 0
    fields = ("observed_at", "grade", "bid", "ask", "trigger")
    readonly_fields = fields
    ordering = ("-observed_at", "-pk")
    verbose_name_plural = "Price history (a row only when a price changed)"

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    @admin.display(description="Bid")
    def bid(self, obj: BuyoutQuote) -> str:
        return "no longer offered" if obj.bid_czk is None else czk(obj.bid_czk)

    @admin.display(description="Their resale price")
    def ask(self, obj: BuyoutQuote) -> str:
        return czk(obj.ask_czk)


@admin.register(BuyoutModel)
class BuyoutModelAdmin(ModelAdmin):
    list_display = ("name", "device_type", "manufacturer", "top_bid", "watched", "priced_at", "last_seen", "needs_pricing")
    list_filter = ("device_type", "manufacturer", "needs_pricing", "provider")
    search_fields = ("name", "seo_name")
    readonly_fields = ("provider", "device_type", "manufacturer", "seo_name", "name", "max_bid_czk",
                       "first_seen", "last_seen", "needs_pricing", "flag_reason", "priced_at")
    inlines = (BuyoutVariantInline,)
    actions = ("reprice_now",)
    actions_list = ("buyout_page",)

    def has_add_permission(self, request) -> bool:
        return False

    @admin.display(description="Top bid", ordering="max_bid_czk")
    def top_bid(self, obj: BuyoutModel) -> str:
        return czk(obj.max_bid_czk)

    @admin.display(description="Watched", boolean=True)
    def watched(self, obj: BuyoutModel) -> bool:
        return is_watched(obj.device_type, obj.manufacturer)

    @admin.action(description="Re-price now (queued)")
    def reprice_now(self, request, queryset):
        """Flags and queues - never prices inside the request. The outcome is on the task
        rows, not here."""
        flagged = queryset.update(needs_pricing=True, flag_reason=FlagReason.MANUAL)
        async_task(PRICE_BUYOUT_MODELS)
        messages.info(request, f"{flagged} model(s) flagged; pricing queued.")

    @unfold_action(description="Buyout", icon="sell", url_path="buyout")
    def buyout_page(self, request):
        from buyout.admin_page import buyout_view

        return buyout_view(request)


@admin.register(BuyoutVariant)
class BuyoutVariantAdmin(ModelAdmin):
    list_display = ("name", "bid_a", "bid_b", "bid_c", "resale_b", "last_seen")
    list_filter = ("model__device_type", "model__manufacturer")
    search_fields = ("name", "seo_name")
    readonly_fields = ("model", "seo_name", "name", "attribute", "price_seo_name", "first_seen", "last_seen")
    inlines = (BuyoutQuoteInline,)
    list_select_related = ("model",)

    def has_add_permission(self, request) -> bool:
        return False

    def get_queryset(self, request):
        return _with_quotes(super().get_queryset(request))

    @staticmethod
    def _bid(obj: BuyoutVariant, grade: str) -> str:
        quote = obj.current_quotes().get(grade)
        return czk(quote.bid_czk) if quote else "-"

    @admin.display(description="A")
    def bid_a(self, obj: BuyoutVariant) -> str:
        return self._bid(obj, "A")

    @admin.display(description="B")
    def bid_b(self, obj: BuyoutVariant) -> str:
        return self._bid(obj, "B")

    @admin.display(description="C")
    def bid_c(self, obj: BuyoutVariant) -> str:
        return self._bid(obj, "C")

    @admin.display(description="Their resale (B)")
    def resale_b(self, obj: BuyoutVariant) -> str:
        quote = obj.current_quotes().get("B")
        return czk(quote.ask_czk) if quote else "-"


class BuyoutLinkInline(TabularInline):
    """What this ad is as a configuration, and what mp.cz bids for it today."""
    model = BuyoutLink
    fk_name = "ad"
    extra = 0
    max_num = 1
    fields = ("configuration", "mp_variant", "bids", "versus_ask")
    readonly_fields = fields
    verbose_name_plural = "mp.cz buyout"

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    @staticmethod
    def _match(obj: BuyoutLink) -> Match | None:
        if not hasattr(obj, "_match_cache"):
            obj._match_cache = best_match(obj.spec_key) if obj.spec_key else None  # type: ignore[attr-defined]
        return obj._match_cache  # type: ignore[attr-defined]

    @admin.display(description="Read as")
    def configuration(self, obj: BuyoutLink) -> str:
        return describe_key(obj.spec_key) if obj.spec_key else f"- {obj.declined_reason}"

    @admin.display(description="mp.cz variant")
    def mp_variant(self, obj: BuyoutLink) -> str:
        match = self._match(obj)
        if match is None:
            return "- no matching variant" if obj.spec_key else "-"
        url = reverse("admin:buyout_buyoutvariant_change", args=[match.variant.pk])
        suffix = f" (lowest of {match.candidates})" if match.candidates > 1 else ""
        return format_html('<a href="{}">{}</a>{}', url, match.variant.name, suffix)

    @admin.display(description="Bids · their resale")
    def bids(self, obj: BuyoutLink) -> str:
        match = self._match(obj)
        if match is None:
            return "-"
        bids = " · ".join(f"{g} {czk(match.bid(g))}" for g in GRADE_ORDER if match.bid(g))
        return f"{bids} · resells B {czk(match.ask('B'))}" if match.ask("B") else bids

    @admin.display(description="Asking vs B bid")
    def versus_ask(self, obj: BuyoutLink) -> str:
        match = self._match(obj)
        ad = obj.ad
        bid = match.bid("B") if match else None
        if not bid or not ad.price or ad.price_type != PriceType.EXACT:
            return "-"
        gap = ad.price - bid
        return f"{czk(abs(gap))} {'under' if gap < 0 else 'over'}" if gap else "exactly the bid"


@admin.action(description="Match to mp.cz buyout")
def match_to_buyout(modeladmin, request, queryset):
    """Local and cheap - a parse and a lookup - so it runs in the request, unlike the
    network-bound actions on this page, which queue."""
    links = [link_ad(ad) for ad in queryset]
    matched = sum(1 for link in links if link.spec_key)
    messages.info(request, f"{len(links)} ad(s) read; {matched} are a comparable configuration.")


AdAdmin.inlines = (*AdAdmin.inlines, BuyoutLinkInline)  # type: ignore[assignment]
AdAdmin.actions = (*(AdAdmin.actions or ()), match_to_buyout)
