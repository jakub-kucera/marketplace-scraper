"""The buyout catalogue in the admin: what mp.cz bids today, and how that has moved.

`BuyoutQuote` has no changelist of its own - a quote means nothing without its variant, so
the history is an inline on the variant, and the cross-catalogue view is the Buyout page.
"""
from django.contrib import admin, messages
from django.db.models import Prefetch
from django_q.tasks import async_task
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action as unfold_action

from buyout.catalog import is_watched
from buyout.formatting import czk
from buyout.jobs import PRICE_BUYOUT_MODELS
from buyout.models import BuyoutModel, BuyoutQuote, BuyoutVariant, FlagReason, Grade

GRADE_ORDER = [g.value for g in Grade]


def _bids(variant: BuyoutVariant) -> str:
    current = variant.current_quotes()
    return " · ".join(f"{g} {czk(current[g].bid_czk)}" for g in GRADE_ORDER if g in current) or "—"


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
        return czk(quote.bid_czk) if quote else "—"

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
        return czk(quote.ask_czk) if quote else "—"
