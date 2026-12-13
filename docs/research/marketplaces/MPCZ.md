---
title: mp.cz - the buyout catalogue API, measured
status: reference
updated: 2026-12-13
verified: 2026-12-13
---

# mp.cz - the buyout catalogue API, measured

> Probed 2026-12-08 → 12-13 from a residential connection (laptop, not the Pi). Roughly
> 1,900 requests for one full crawl of a watched subset, plus a few hundred for the probes
> below; none refused, none throttled. **Not yet measured from the Pi**, which is where
> the `buyout` app's daily job runs - the weekly `-m live` contract test is what will say.

**What it is.** Mobil Pohotovost (mp.cz) sells new and used phones, tablets, watches,
laptops, consoles and camera gear, and buys used ones back ("výkup"). Its public buyout
wizard is backed by an unauthenticated JSON API that returns, per configuration and
condition grade, both **what it pays** (its bid) and **what it resells that grade for**
(its ask). That is a published, transactable price for a used device - the only one in this
project's sources that is not an asking price on a classifieds site. The `buyout` app reads
it; this file is the measured basis.

## 1. The API

Plain `GET`s, no cookies, no session, ~0.2 s each:

```
https://www.mp.cz/api/new/buyout/product-selector/
  type-devices/                              -> 8 device types (identifier: "notebooky", "telefony", ...)
  manufacturers/{type}/                      -> brands (seo_name)
  meta-masters/{type}/{manufacturer}/        -> every model of a brand, each with max_buyout_price
  attr-choices/{meta_master_seo}/            -> variants; one attribute block, sometimes a list of them
  color-choices/{master_seo}/                -> colour products (…-p-NNN)
  qualities/{product_seo}/                   -> per grade: buying_price (bid), price (ask), seo_name
```

| Fact | Measured |
|---|---|
| Size | 4,108 models: phones 518, tablets 140, watches 79, notebooks 1,893 (1,862 of them single-SKU Lenovo), consoles 16, cameras 220, lenses 1,229, speakers 13 |
| Prices | decimal strings, `"14000.0"`, CZK |
| Grades | `A+` (unused, ≤3 months old), `A`, `B`, `C`, `D` |
| The 10 Kč placeholder | Tablets and watches bid **10 Kč** for grade `D` - parts only - while still listing a real resale ask for it. On phones `D` is a real bid (iPhone 15 Pro 128 GB: 3,200 Kč). Filter on the amount, not the letter |
| Colour | Did not change the price on the variant checked (MacBook Air M2 8/256, four colours) |
| A stale product id | `qualities/` answers **422** `{"detail": [{"device_seo_name": "Toto zařízení neexistuje."}]}` |
| Staff endpoints | `/api/new/pl/pl/*` - the price-list editor, including `buyout-stats-grid` - answers **401**. The site's generated JS client lists them; they are not public and are not used |
| Schema | No public OpenAPI schema (`/api/new/schema`, `/api/new/docs` → 404) |

## 2. Why a daily refresh is nearly free

There is no public bulk endpoint for bids - of the 92 unauthenticated endpoints in the site's
JS client, buyout exposes only the tree above. Three properties make that irrelevant:

| Property | Evidence | Consequence |
|---|---|---|
| `meta-masters` is an exact **top-bid index** | `max_buyout_price` equalled the highest crawled bid for 1,153 of 1,154 models (the miss was most likely a price changing between two fetches) | The whole catalogue's top bids cost ~68 requests and ~42 s |
| `qualities/` accepts any grade product id it handed out before | 70 of 70 ids cached ~12 h earlier still answered | A known variant is re-priced with **one** request, not two |
| Bids move slowly, but they do move | 0 of 4,108 top bids changed over ~12 h; four days later the MacBook Air M2 8/256 had moved A 14,000 → 13,600, B 13,300 → 13,000, C 9,300 → 9,100, and its resale ask 17,390 → 16,490 | Daily is the right cadence; intraday is not needed outside launch weeks |

**The unverified assumption**: that repricing any variant moves its model's top bid. The
staff API's shape (price `level`s, a `recalc-buying-price` call) suggests prices are set per
model and cascade, but that is inference. The `buyout` app re-prices every watched model at
least every `BUYOUT_REPRICE_MAX_AGE_DAYS` and records changes only that safety net finds as
`QuoteTrigger.AGE`; the admin's Buyout page counts them.

## 3. What the quote does not include

The quote is "orientační" (indicative): inspection can regrade, and some deductions are
never in it - a notebook without its charger −2,500 Kč, a MacBook whose battery is due for
replacement −3,000, an iPhone reporting battery service −800 (grades B-D) or a drop from
A to B, −2,500 when no percentage is shown. Payment is cash in a store, or a bank transfer
after an inspection of up to 5 working days for online sales. ID required, 18+.

## 4. Feeds and access posture

- `llms.txt` says `Allow: /` for AI bots and lists 17 product feeds. `robots.txt` does not
  disallow `/api/`.
- `products-chatbot` (280 MB XML, 24,829 items, 16,972 used) is the only feed carrying the
  **buyout bonus** a product grants (`<SPECIAL_SERVICE>N Kč bonus k výkupní ceně`),
  `DELIVERY_DATE=0` meaning in stock. Its `PRICE_VAT` already includes public discount codes.
- `mobilnet` (1.7 MB) carries selling prices only - a far lighter source for the ask side.
- `smartmania` and `techarena` answer 403 (partner feeds); `upster-products-pairs` is an id map.
- No feed carries a bid.

The data is the shop's own price list and contains no personal data. mp.cz's database has
the same sui generis protection any other has: reading it for private reference is what the
`buyout` app does; republishing the catalogue is a different question.
