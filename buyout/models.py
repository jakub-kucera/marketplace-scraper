"""What a dealer pays for a used device, and how that has moved.

Three tables, one grain each:

- **`BuyoutModel`** - one entry in a buyer's catalogue ("MacBook Air 13" 2022, M2"). Carries
  the model's *top* bid, which the daily index reads for every model in ~68 requests; a
  change there is what flags the model for a full re-price.
- **`BuyoutVariant`** - one configuration ("M2 8-Core 8GB/256GB"). Colour is not a variant:
  it does not change the price, so one colour's product id is cached and priced.
- **`BuyoutQuote`** - append-only, written **only when a grade's bid or ask changes**. "What
  was the bid on date X" is the newest row observed on or before X. A row with a null bid
  means the grade stopped being offered, which is different from "never seen".

Prices are stored exactly as the buyer published them. Deductions, regrades and bonuses are
decisions about one unit and belong to whatever reads these rows, not to the rows.
"""
from django.db import models
from django.utils import timezone


class FlagReason(models.TextChoices):
    NEW = "new", "New model"
    INDEX = "index", "Top bid moved"
    AGE = "age", "Re-price due"
    MANUAL = "manual", "Requested"


class Grade(models.TextChoices):
    UNUSED = "A+", "A+ unused"
    A = "A", "A like new"
    B = "B", "B used"
    C = "C", "C worn"
    D = "D", "D defective"


class QuoteTrigger(models.TextChoices):
    FIRST = "first", "First price seen"
    INDEX = "index", "Top bid moved"
    #: A change found on a model the daily index did NOT flag - the number that decides
    #: whether the index alone can be trusted (see `BUYOUT_REPRICE_MAX_AGE_DAYS`).
    AGE = "age", "Found by the periodic re-price"
    MANUAL = "manual", "Requested"


class BuyoutModel(models.Model):
    provider = models.CharField(max_length=32)
    device_type = models.CharField(max_length=32)
    manufacturer = models.CharField(max_length=64)
    seo_name = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    max_bid_czk = models.IntegerField(null=True, blank=True, help_text="The model's top bid across variants and grades.")
    first_seen = models.DateTimeField(default=timezone.now)
    last_seen = models.DateTimeField(default=timezone.now, help_text="Last index run that listed this model.")
    needs_pricing = models.BooleanField(default=False, db_index=True)
    flag_reason = models.CharField(max_length=8, choices=FlagReason.choices, blank=True, default="")
    priced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("device_type", "manufacturer", "name")
        constraints = [
            models.UniqueConstraint(fields=["provider", "seo_name"], name="buyoutmodel_unique_provider_seo"),
        ]

    def __str__(self) -> str:
        return self.name


class BuyoutVariant(models.Model):
    model = models.ForeignKey(BuyoutModel, on_delete=models.CASCADE, related_name="variants")
    seo_name = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    attribute = models.CharField(max_length=255, blank=True, default="")
    #: Any grade product id `qualities/` accepts. Cached so a refresh costs one request per
    #: variant instead of two; rediscovered when mp.cz answers that it no longer exists.
    price_seo_name = models.CharField(max_length=255, blank=True, default="")
    #: The configuration as `buyout.matching` keys it, parsed from mp.cz's own variant name
    #: with the same extractors that parse ads. Empty when they cannot read it.
    spec_key = models.CharField(max_length=255, blank=True, default="", db_index=True)
    first_seen = models.DateTimeField(default=timezone.now)
    last_seen = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("model", "name")
        constraints = [
            models.UniqueConstraint(fields=["model", "seo_name"], name="buyoutvariant_unique_model_seo"),
        ]

    def __str__(self) -> str:
        return self.name

    def latest_quotes(self) -> dict[str, "BuyoutQuote"]:
        """The newest row per grade, including "no longer offered" rows.

        Reads `quotes` through the prefetch cache when the caller prefetched them, so a
        changelist pays one query for every row rather than one per row.
        """
        latest: dict[str, BuyoutQuote] = {}
        for quote in sorted(self.quotes.all(), key=lambda q: (q.observed_at, q.pk), reverse=True):
            latest.setdefault(quote.grade, quote)
        return latest

    def current_quotes(self) -> dict[str, "BuyoutQuote"]:
        """Grades on offer now, keyed by grade."""
        return {g: q for g, q in self.latest_quotes().items() if q.bid_czk is not None}


class BuyoutQuote(models.Model):
    variant = models.ForeignKey(BuyoutVariant, on_delete=models.CASCADE, related_name="quotes")
    grade = models.CharField(max_length=2, choices=Grade.choices)
    bid_czk = models.IntegerField(null=True, blank=True, help_text="What the buyer pays. Null: grade no longer offered.")
    ask_czk = models.IntegerField(null=True, blank=True, help_text="What the buyer resells this grade for.")
    observed_at = models.DateTimeField(default=timezone.now, db_index=True)
    trigger = models.CharField(max_length=8, choices=QuoteTrigger.choices)

    class Meta:
        ordering = ("-observed_at", "-pk")
        indexes = [models.Index(fields=["variant", "grade", "-observed_at"], name="buyoutquote_latest")]

    def __str__(self) -> str:
        return f"{self.variant} {self.grade}: {self.bid_czk}"


class BuyoutLink(models.Model):
    """What `buyout.matching` read out of one ad - a cache of the parse, not of the price.

    Holds the ad's spec key only; the variant and its bids are looked up live through that
    key, so a re-price is reflected immediately and nothing here goes stale on its own. Keyed
    on `MATCHER_VERSION`, so a change to the matching code recomputes every link it reads -
    the property `score_ad`'s artifact-version key lacks. A declined parse is stored too:
    "looked, and it is not a comparable device" is different from "nothing looked".
    """
    ad = models.OneToOneField("bazos.Ad", on_delete=models.CASCADE, related_name="buyout_link")
    spec_key = models.CharField(max_length=255, blank=True, default="")
    declined_reason = models.CharField(max_length=64, blank=True, default="")
    matcher_version = models.PositiveSmallIntegerField()
    updated = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.spec_key or self.declined_reason
