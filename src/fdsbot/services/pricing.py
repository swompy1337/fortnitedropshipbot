"""Price calculation helpers."""

from __future__ import annotations


def apply_markup(lolz_price: float, markup: float) -> float:
    """Apply ``markup`` (e.g. 1.20 = +20%) and round to a clean integer."""
    if markup <= 0:
        raise ValueError("markup must be > 0")
    raw = lolz_price * markup
    # Round to nearest 10 — feels nicer in marketplace listings than ``raw``.
    return float(int(raw // 10) * 10) if raw >= 100 else float(int(raw + 0.5))
