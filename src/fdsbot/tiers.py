"""Rare-item tier table for Fortnite skins / emotes.

Lower tier index = rarer = higher priority. Items at the top of the title
attract more eyeballs in FunPay search results.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Tier:
    name: str
    priority: int


# Names are matched case-insensitively against the cosmetic names returned by
# the Lolz checker (fortniteSkins / fortniteDance). Matching is substring-based
# so common variants ("Renegade Raider", "RENEGADE_RAIDER", etc.) all hit.
TIERS: list[Tier] = [
    # Tier 1 — mythic-tier skins
    Tier("Aerial Assault Trooper", 10),
    Tier("Renegade Raider", 10),
    # Tier 2
    Tier("Ghoul Trooper", 9),
    Tier("Travis Scott", 9),
    Tier("Astro Jack", 9),
    # Tier 3
    Tier("Black Knight", 8),
    Tier("Ikonik", 8),
    Tier("Wonder", 8),
    Tier("Wildcat", 8),
    Tier("Skull Trooper", 7),
    Tier("Pink Ghoul", 7),
    Tier("Recon Expert", 7),
    # Tier 4
    Tier("Galaxy", 6),
    Tier("Sparkle Specialist", 6),
    Tier("Floss", 6),
    Tier("Honor Guard", 6),
    Tier("Reaper", 5),
    Tier("Double Helix", 5),
    Tier("The Reaper", 5),
    Tier("Glow", 5),
    Tier("iKONIK", 8),
    Tier("Eon", 5),
    Tier("Rogue Agent", 5),
    Tier("Take The L", 5),
]


def detect_rare_items(items: list[str]) -> list[Tier]:
    """Return matched tier entries, sorted by descending priority.

    ``items`` is the flat list of cosmetic names from Lolz checker (skins,
    pickaxes, emotes, gliders).
    """
    seen: dict[str, Tier] = {}
    for entry in items:
        if not entry:
            continue
        lower = entry.lower()
        for tier in TIERS:
            if tier.name.lower() in lower and tier.name not in seen:
                seen[tier.name] = tier
    return sorted(seen.values(), key=lambda t: -t.priority)
