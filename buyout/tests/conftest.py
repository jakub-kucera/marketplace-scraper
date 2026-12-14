from datetime import timedelta

import pytest
from django.utils import timezone

from buyout.const import PROVIDER_MPCZ
from buyout.matching import variant_spec_key
from buyout.models import BuyoutModel, BuyoutQuote, BuyoutVariant, QuoteTrigger
from marketplace.models import Ad, PriceType


@pytest.fixture
def catalog_variant(db):
    """`catalog_variant("notebooky", 'Apple MacBook Air 13" 2022, M2 8-Core 8GB/256GB', {"B": (13300, 16590)})`"""
    counter = {"n": 0}

    def _make(device_type, name, grades, *, stale_days=0, model_stale_days=None):
        """`stale_days` ages both the variant and its model; `model_stale_days` ages only the
        model, as when mp.cz drops a whole model from the index after its last re-price."""
        counter["n"] += 1
        n = counter["n"]
        seen = timezone.now() - timedelta(days=stale_days)
        model_seen = seen if model_stale_days is None else timezone.now() - timedelta(days=model_stale_days)
        model, _ = BuyoutModel.objects.get_or_create(
            provider=PROVIDER_MPCZ, seo_name=f"model-{device_type}-{n}-mm-{n}",
            defaults={"device_type": device_type, "manufacturer": "apple", "name": name, "last_seen": model_seen},
        )
        variant = BuyoutVariant.objects.create(
            model=model, seo_name=f"variant-{n}-m-{n}", name=name, price_seo_name=f"variant-{n}-p-{n}",
            spec_key=variant_spec_key(name, device_type), last_seen=seen,
        )
        for grade, (bid, ask) in grades.items():
            BuyoutQuote.objects.create(variant=variant, grade=grade, bid_czk=bid, ask_czk=ask,
                                       trigger=QuoteTrigger.FIRST)
        return variant
    return _make


@pytest.fixture
def make_ad(db):
    counter = {"n": 1000}

    def _make(name, price=None, *, description="", marketplace="bazos", save=True):
        counter["n"] += 1
        ad = Ad(
            external_id=counter["n"], marketplace=marketplace,
            url=f"https://pc.bazos.cz/inzerat/{counter['n']}/x.php", name=name,
            price_raw=f"{price} Kč" if price else "Dohodou", price=price,
            price_type=PriceType.EXACT if price else PriceType.NEGOTIABLE,
            location="Praha", view_count=1, publish_date=timezone.now(), topped=False,
            short_description=description, publisher_name="Seller",
        )
        if save:
            ad.save()
        return ad
    return _make
