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
    title_en: str
    description_en: str
    rare_items: list[Tier]


def build_lot(item: LolzItem, templates: Templates) -> BuiltLot:
    """Render the configured templates for one Lolz item.

    Produces both Russian and English variants — FunPay requires both
    locales to be filled and rejects lots where the English text contains
    Cyrillic characters.
    """
    rare = detect_rare_items(item.all_cosmetic_names)
    rare_line = _render_rare_line(rare, suffix="И ДР")
    rare_line_en = _render_rare_line(rare, suffix="AND MORE")
    rare_list = _render_rare_list(rare, language="ru")
    rare_list_en = _render_rare_list(rare, language="en")

    placeholders = {
        "RARE_LINE": rare_line,
        "RARE_LINE_EN": rare_line_en,
        "RARE_LIST": rare_list,
        "RARE_LIST_EN": rare_list_en,
        "SKINS": str(item.skins),
        "PICKAXES": str(item.pickaxes),
        "EMOTES": str(item.emotes),
        "GLIDERS": str(item.gliders),
        "LEVEL": str(item.level),
        "VBUCKS": str(item.vbucks),
        "REGION": item.region or "—",
        "EMAIL_STATUS": item.email_status_label,
        "EMAIL_STATUS_EN": item.email_status_label,  # label is already ASCII
        "COOLDOWN": item.cooldown or "—",
    }

    title = _truncate_title(_render(templates.title, placeholders))
    description = _render(templates.description, placeholders)
    title_en = _truncate_title(_render(templates.title_en, placeholders))
    description_en = _render(templates.description_en, placeholders)
    return BuiltLot(
        title=title,
        description=description,
        title_en=title_en,
        description_en=description_en,
        rare_items=rare,
    )


def _render_rare_line(rare: list[Tier], *, suffix: str) -> str:
    if not rare:
        return ""
    if len(rare) > 2:
        head = ", ".join(t.name for t in rare[:2])
        return f"{head} {suffix}"
    return ", ".join(t.name for t in rare)


def _render_rare_list(rare: list[Tier], *, language: str = "ru") -> str:
    if not rare:
        return (
            "— no rare items detected"
            if language == "en"
            else "— редкие предметы не обнаружены"
        )
    label = "priority" if language == "en" else "приоритет"
    return "\n".join(f"• {t.name} ({label} {t.priority})" for t in rare)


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
