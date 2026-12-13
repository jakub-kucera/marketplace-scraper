def czk(amount: int | None) -> str:
    """`13300` -> `13 300 Kč`.

    Not `marketplace.comparables.kc`, which rounds to whole thousands on purpose: everything
    this app reports is a gap of a few hundred crowns between an asking price and a bid, and
    `12k vs 13k` would hide exactly that.
    """
    if amount is None:
        return "—"
    return f"{amount:,} Kč".replace(",", " ")
