"""An in-memory mp.cz, so catalogue logic is tested without the network."""
from buyout.providers.mpcz import CatalogModel, CatalogVariant, GradeQuote, UnknownDevice


class FakeClient:
    """`tree[type][manufacturer] = [CatalogModel]`, `variants[model_seo] = [CatalogVariant]`,
    `products[variant_seo] = product_seo`, `prices[product_seo] = [GradeQuote]`."""

    def __init__(self):
        self.tree: dict[str, dict[str, list[CatalogModel]]] = {}
        self.variant_map: dict[str, list[CatalogVariant]] = {}
        self.products: dict[str, str | None] = {}
        self.prices: dict[str, list[GradeQuote]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_models: set[str] = set()

    # --- building -----------------------------------------------------------
    def add_model(self, device_type, manufacturer, seo, name, max_bid, variants=()):
        self.tree.setdefault(device_type, {}).setdefault(manufacturer, []).append(
            CatalogModel(device_type, manufacturer, seo, name, max_bid)
        )
        self.variant_map[seo] = []
        for v_seo, attribute, product, quotes in variants:
            self.variant_map[seo].append(CatalogVariant(v_seo, f"{name} {attribute}", attribute))
            self.products[v_seo] = product
            self.prices[product] = [GradeQuote(g, bid, ask, product) for g, bid, ask in quotes]

    def set_max_bid(self, seo, max_bid):
        for mans in self.tree.values():
            for models in mans.values():
                for i, m in enumerate(models):
                    if m.seo_name == seo:
                        models[i] = CatalogModel(m.device_type, m.manufacturer, m.seo_name, m.name, max_bid)

    def remove_model(self, seo):
        for mans in self.tree.values():
            for key, models in mans.items():
                mans[key] = [m for m in models if m.seo_name != seo]

    # --- the client interface -----------------------------------------------
    def device_types(self):
        self.calls.append(("types", ""))
        return list(self.tree)

    def manufacturers(self, device_type):
        self.calls.append(("manufacturers", device_type))
        return list(self.tree.get(device_type, {}))

    def models(self, device_type, manufacturer):
        self.calls.append(("models", f"{device_type}/{manufacturer}"))
        return list(self.tree[device_type][manufacturer])

    def variants(self, model_seo):
        self.calls.append(("variants", model_seo))
        if model_seo in self.fail_models:
            import requests
            raise requests.ConnectionError(f"boom {model_seo}")
        return list(self.variant_map.get(model_seo, []))

    def first_product(self, variant_seo):
        self.calls.append(("first_product", variant_seo))
        return self.products.get(variant_seo)

    def quotes(self, product_seo):
        self.calls.append(("quotes", product_seo))
        if product_seo not in self.prices:
            raise UnknownDevice(product_seo)
        return list(self.prices[product_seo])
