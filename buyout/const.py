"""Defaults for the buyout app. Each is read as `getattr(settings, NAME, default)`.

Kept here rather than in `marketplace/const.py` for the reason the app exists separately:
`marketplace` must not have to know this app is installed.
"""
from typing import Final

PROVIDER_MPCZ: Final[str] = "mpcz"

#: `type/manufacturer` pairs whose every variant and grade is priced; `*` matches any
#: manufacturer. Everything else is covered by the daily index's top bid only. Lenses (1,229
#: models) and Lenovo (1,862 single-SKU models) are left out on purpose: nothing here can
#: match a Bazos ad to them yet, so pricing them would buy history nobody reads.
BUYOUT_WATCHED: Final[tuple[str, ...]] = (
    "notebooky/apple",
    "telefony/apple",
    "tablety/apple",
    "chytre-hodinky/apple",
    "telefony/google",
    "telefony/samsung",
    "gaming/*",
)

#: A watched model is re-priced at least this often even when its top bid did not move.
#: **1 is the validation setting, not the steady state.** The daily index only notices a
#: price change on a model's *top* bid; whether mp.cz ever reprices a cheaper variant alone
#: is unmeasured. While this is 1, every change the index failed to flag is written with
#: `QuoteTrigger.AGE` and counted on the Buyout page. Two weeks of zero there is the evidence
#: for raising this to 7.
BUYOUT_REPRICE_MAX_AGE_DAYS: Final[int] = 1

#: Models priced per task. Not throughput: `Q_CLUSTER["workers"] = 1`, so a ~300-model
#: re-price as one task would make every other job wait ~10 minutes behind it.
BUYOUT_PRICING_CHUNK_SIZE: Final[int] = 20

#: Re-enqueue budget, so a chunk that keeps finding work cannot loop forever.
BUYOUT_MAX_CHUNK_ROUNDS: Final[int] = 40

#: Pause after every mp.cz request. Measured latency is ~0.2 s; this keeps a full re-price
#: of the watched set at roughly one request a second.
MPCZ_PAUSE_SECONDS: Final[float] = 0.35

#: mp.cz answers 10 Kč for a grade it will only take for parts (grade D on tablets and
#: watches). On phones grade D is a real bid (3,200 Kč for an iPhone 15 Pro, measured
#: 2026-12-13), so the cut is on the amount, not on the grade letter.
PLACEHOLDER_BID_MAX_CZK: Final[int] = 10
