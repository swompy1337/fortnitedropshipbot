"""Price calculation helpers."""

from __future__ import annotations


def apply_markup(lolz_price: float, markup: float) -> float:
    """Apply ``markup`` (e.g. 1.20 = +20%) and round to a marketplace-friendly value.

    - ``raw >= 100``: round down to the nearest 10 (e.g. 1480.8 → 1480).
    - ``10 <= raw < 100``: round to the nearest whole ruble.
    - ``raw < 10``: keep 2 decimals so small prices aren't flattened
      (e.g. ``1 * 1.45`` must stay ``1.45``, not drop to ``1``).
    """
    if markup <= 0:
        raise ValueError("markup must be > 0")
    raw = lolz_price * markup
    if raw >= 100:
        return float(int(raw // 10) * 10)
    if raw >= 10:
        return float(int(raw + 0.5))
    return round(raw, 2)
