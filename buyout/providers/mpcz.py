"""mp.cz's buyout catalogue: an unsupported private JSON API behind its "výkup" wizard.

The tree is `type-devices -> manufacturers -> meta-masters -> attr-choices -> color-choices
-> qualities`, all plain GETs with no session (measured 2026-12-09,
`docs/research/marketplaces/MPCZ.md`). Two properties make a refresh cheap, and the client
is shaped around them:

- `meta-masters` lists every model of a brand **with its top bid** in one call, so the whole
  catalogue's top bids cost ~68 requests;
- `qualities` accepts any grade product id it has handed out before, so a known variant is
  re-priced with one request instead of `color-choices` + `qualities`.

**Not through Tor.** mp.cz is a shop that does not block, and the transport that gets the
outer repo banned elsewhere is a shared exit; this builds its own session, the same call
`refprice`'s Zboží provider and `VintedScraper` make.

Parsing is pure and separate from transport, so the contract test and the unit tests read
the same functions.
"""
import time
from dataclasses import dataclass
from typing import Any

import requests

from buyout.const import MPCZ_PAUSE_SECONDS, PLACEHOLDER_BID_MAX_CZK

BASE = "https://www.mp.cz/api/new/buyout/product-selector"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
#: connect/read. Measured latency is ~0.2 s; this bounds a stalled socket.
TIMEOUT = (10, 20)
GRADES = ("A+", "A", "B", "C", "D")


class UnknownDevice(Exception):
    """mp.cz answered 422 "Toto zařízení neexistuje": a cached product id has gone stale."""


@dataclass(frozen=True)
class CatalogModel:
    device_type: str
    manufacturer: str
    seo_name: str
    name: str
    max_bid: int | None


@dataclass(frozen=True)
class CatalogVariant:
    seo_name: str
    name: str
    attribute: str


@dataclass(frozen=True)
class GradeQuote:
    grade: str
    bid: int
    ask: int | None
    product_seo: str


def _czk(value: Any) -> int | None:
    """`"14000.0"` -> 14000. Prices arrive as decimal strings."""
    if value in (None, ""):
        return None
    return int(round(float(value)))


def parse_device_types(payload: list[dict]) -> list[str]:
    return [t["identifier"] for t in payload]


def parse_manufacturers(payload: list[dict]) -> list[str]:
    return [m["seo_name"] for m in payload]


def parse_models(payload: dict, device_type: str, manufacturer: str) -> list[CatalogModel]:
    return [
        CatalogModel(device_type, manufacturer, m["seo_name"], m["name"], _czk(m.get("max_buyout_price")))
        for m in payload["meta_masters"]
    ]


def parse_variants(payload: dict | list[dict]) -> list[CatalogVariant]:
    """One entry per priced configuration. A single attribute block arrives as a dict."""
    blocks = payload if isinstance(payload, list) else [payload]
    seen: dict[str, CatalogVariant] = {}
    for block in blocks:
        for value in block.get("attr_values", []):
            product = value.get("master_product") or {}
            seo = product.get("seo_name")
            if seo and seo not in seen:
                seen[seo] = CatalogVariant(seo, product.get("name") or "", value["attribute_choice"]["value"])
    return list(seen.values())


def parse_first_product(payload: list[dict]) -> str | None:
    return payload[0]["seo_name"] if payload else None


def parse_quotes(payload: list[dict]) -> list[GradeQuote]:
    """Every grade with a real bid. A bid at or under the placeholder is not a price."""
    quotes = []
    for item in payload:
        grade = item["quality"]["short_name"]
        bid = _czk(item.get("buying_price"))
        if grade not in GRADES or bid is None or bid <= PLACEHOLDER_BID_MAX_CZK:
            continue
        quotes.append(GradeQuote(grade, bid, _czk(item.get("price")), item.get("seo_name") or ""))
    return quotes


class MpczClient:
    def __init__(self, session: requests.Session | None = None, pause: float | None = None):
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self.pause = MPCZ_PAUSE_SECONDS if pause is None else pause

    def _get(self, path: str) -> Any:
        response = self.session.get(f"{BASE}/{path}", timeout=TIMEOUT)
        if self.pause:
            time.sleep(self.pause)
        if response.status_code == 422:
            raise UnknownDevice(path)
        response.raise_for_status()
        return response.json()

    def device_types(self) -> list[str]:
        return parse_device_types(self._get("type-devices/"))

    def manufacturers(self, device_type: str) -> list[str]:
        return parse_manufacturers(self._get(f"manufacturers/{device_type}/"))

    def models(self, device_type: str, manufacturer: str) -> list[CatalogModel]:
        return parse_models(self._get(f"meta-masters/{device_type}/{manufacturer}/"), device_type, manufacturer)

    def variants(self, model_seo: str) -> list[CatalogVariant]:
        return parse_variants(self._get(f"attr-choices/{model_seo}/"))

    def first_product(self, variant_seo: str) -> str | None:
        return parse_first_product(self._get(f"color-choices/{variant_seo}/"))

    def quotes(self, product_seo: str) -> list[GradeQuote]:
        return parse_quotes(self._get(f"qualities/{product_seo}/"))
