"""Build FunPay title / description / fields from a Lolz item snapshot."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..config import Templates
from ..lolz.client import LolzItem
from ..tiers import Tier, detect_rare_items

_FUNPAY_TITLE_LIMIT = 55  # FunPay enforces 55 chars on short title fields.


@dataclass
class BuiltLot:
    title: str
    description: str
    rare_items: list[Tier]


def build_lot(item: LolzItem, templates: Templates) -> BuiltLot:
    """Render the configured templates for one Lolz item."""
    rare = detect_rare_items(item.all_cosmetic_names)
    rare_line = _render_rare_line(rare)
    rare_list = _render_rare_list(rare)

    placeholders = {
        "RARE_LINE": rare_line,
        "RARE_LIST": rare_list,
        "SKINS": str(item.skins),
        "PICKAXES": str(item.pickaxes),
        "EMOTES": str(item.emotes),
        "GLIDERS": str(item.gliders),
        "LEVEL": str(item.level),
        "VBUCKS": str(item.vbucks),
        "REGION": item.region or "—",
        "EMAIL_STATUS": item.email_status_label,
        "COOLDOWN": item.cooldown or "—",
    }

    title = _render(templates.title, placeholders)
    title = _truncate_title(title)
    description = _render(templates.description, placeholders)
    return BuiltLot(title=title, description=description, rare_items=rare)


def _render_rare_line(rare: list[Tier]) -> str:
    if not rare:
        return ""
    if len(rare) > 2:
        head = ", ".join(t.name for t in rare[:2])
        return f"{head} И ДР"
    return ", ".join(t.name for t in rare)


def _render_rare_list(rare: list[Tier]) -> str:
    if not rare:
        return "— редкие предметы не обнаружены"
    return "\n".join(f"• {t.name} (приоритет {t.priority})" for t in rare)


def _render(template: str, mapping: dict[str, str]) -> str:
    out = template
    for key, value in mapping.items():
        out = out.replace("{" + key + "}", value)
    return _collapse_separators(out)


_SEP_RE = re.compile(r"\|\s*\|+")


def _collapse_separators(text: str) -> str:
    """Drop empty placeholder sections like ``| |`` left when RARE_LINE is empty."""
    out = _SEP_RE.sub("|", text)
    return out.strip(" |")


def _truncate_title(title: str) -> str:
    if len(title) <= _FUNPAY_TITLE_LIMIT:
        return title
    return title[: _FUNPAY_TITLE_LIMIT - 1].rstrip() + "…"
