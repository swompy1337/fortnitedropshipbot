"""Thin async wrapper around the LOLZTEAM market client.

Exposes the handful of operations our pipeline actually needs:

* fetching a lot's full details (title, description, cosmetics counters, image
  URLs from the checker) by URL or numeric ID;
* attempting a fast-buy with secret answer;
* validating that an account is still purchasable.

We hide all library-specific quirks here so the rest of the project can pretend
the Lolz API is a clean async function set.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

LOLZ_URL_RE = re.compile(r"https?://(?:lzt\.market|lolz\.live/market)/(\d+)")


def parse_item_id(url_or_id: str | int) -> int:
    """Extract the numeric Lolz market item id from a URL or raw integer."""
    if isinstance(url_or_id, int):
        return url_or_id
    s = str(url_or_id).strip()
    if s.isdigit():
        return int(s)
    match = LOLZ_URL_RE.search(s)
    if not match:
        raise ValueError(f"Cannot extract Lolz item id from {url_or_id!r}")
    return int(match.group(1))


@dataclass
class LolzItem:
    """Parsed snapshot of a Lolz market lot."""

    item_id: int
    url: str
    title: str
    description: str
    price: float
    currency: str
    seller: str
    raw: dict[str, Any] = field(default_factory=dict)

    # Fortnite-specific counters / metadata.
    skins: int = 0
    pickaxes: int = 0
    emotes: int = 0
    gliders: int = 0
    level: int = 0
    vbucks: int = 0
    region: str = ""
    email_provider: str = ""
    email_change_available: bool | None = None
    cooldown: str = ""

    # Cosmetic name lists from checker (used for rare-item detection).
    skin_names: list[str] = field(default_factory=list)
    pickaxe_names: list[str] = field(default_factory=list)
    emote_names: list[str] = field(default_factory=list)
    glider_names: list[str] = field(default_factory=list)

    # Direct image URLs from checker (skins, pickaxes, dances, gliders).
    screenshot_urls: list[str] = field(default_factory=list)

    @property
    def all_cosmetic_names(self) -> list[str]:
        return [*self.skin_names, *self.pickaxe_names, *self.emote_names, *self.glider_names]

    @property
    def email_status_label(self) -> str:
        if self.email_change_available is True:
            return "EMAIL CHANGE AVAILABLE"
        if self.email_change_available is False:
            return "EMAIL CHANGE UNAVAILABLE"
        return "EMAIL CHANGE UNKNOWN"


class LolzClient:
    """Async-friendly wrapper around the LOLZTEAM Market client.

    The underlying ``LOLZTEAM`` library is sync; we run blocking calls in a
    thread executor to avoid stalling the asyncio loop.
    """

    def __init__(self, token: str, secret_answer: str, proxy: str | None = None) -> None:
        from LOLZTEAM.Client import Market  # imported lazily to keep tests light

        self._market = Market(token=token, proxy=proxy)
        self._secret_answer = secret_answer
        self._token = token
        self._proxy = proxy

    # -- generic --

    async def _run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    # -- public --

    async def get_item(self, item_id: int) -> LolzItem:
        """Fetch a single lot by id, including checker payload."""
        # ``Category.item.get`` returns the full item payload including checker.
        raw = await self._run(self._market.Category.item.get, item_id=item_id)
        return self._parse_item(item_id, raw)

    async def fast_buy(self, item_id: int, expected_price: float | None = None) -> dict[str, Any]:
        """Attempt to purchase the item using fast-buy + secret answer.

        Raises ``LolzPurchaseError`` if the API rejects the buy.
        """
        kwargs: dict[str, Any] = {"item_id": item_id, "secret_answer": self._secret_answer}
        if expected_price is not None:
            kwargs["price"] = expected_price
        try:
            res = await self._run(self._market.Purchasing.fast_buy, **kwargs)
        except Exception as exc:  # noqa: BLE001
            raise LolzPurchaseError(str(exc)) from exc

        if isinstance(res, dict) and res.get("errors"):
            raise LolzPurchaseError(str(res["errors"]))
        return res if isinstance(res, dict) else {"raw": res}

    async def get_purchased_credentials(self, item_id: int) -> tuple[str, str]:
        """Return ``(login, password)`` of an already-purchased account."""
        raw = await self._run(self._market.Category.item.get, item_id=item_id)
        item = raw.get("item", raw) if isinstance(raw, dict) else {}
        login = item.get("loginData", {}).get("login") or item.get("login_login") or ""
        password = item.get("loginData", {}).get("password") or item.get("login_password") or ""
        if not login or not password:
            raise LolzPurchaseError(f"No credentials returned for item {item_id}")
        return login, password

    async def check_alive(self, item_id: int) -> tuple[bool, str | None]:
        """Re-fetch the lot. Returns (alive, reason_if_dead)."""
        try:
            raw = await self._run(self._market.Category.item.get, item_id=item_id)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if any(s in msg.lower() for s in ("network", "timed out", "maintenance")):
                # Treat as transient — caller will retry.
                raise LolzTransientError(msg) from exc
            return False, msg

        if not isinstance(raw, dict):
            return False, "Unexpected response shape"

        item = raw.get("item", raw)
        if not item:
            return False, "Item not found"
        if item.get("item_state") in {"deleted", "closed"} or item.get("active") is False:
            return False, f"Item state = {item.get('item_state')}"
        if item.get("hasCooldown") is False and item.get("cooldown_to"):
            return False, "Cooldown reset (отлёжка сбита)"
        if str(item.get("emailType", "")).lower() in {"invalid", "bad"}:
            return False, "Email invalid"
        return True, None

    async def download_image(self, url: str) -> bytes:
        async with httpx.AsyncClient(timeout=30, proxy=self._proxy) as client:
            r = await client.get(url)
            r.raise_for_status()
            return r.content

    # -- parsing --

    def _parse_item(self, item_id: int, raw: dict[str, Any]) -> LolzItem:
        item = raw.get("item", raw) if isinstance(raw, dict) else {}
        title = str(item.get("title", "") or item.get("title_en", ""))
        desc = str(item.get("description", "") or item.get("information", ""))
        url = str(item.get("url") or f"https://lzt.market/{item_id}/")
        price = float(item.get("price", 0) or 0)
        currency = str(item.get("price_currency") or item.get("currency") or "RUB").upper()
        seller = str((item.get("seller") or {}).get("username", ""))

        skin_names = _names_from(item, "fortniteSkins")
        pickaxe_names = _names_from(item, "fortnitePickaxes")
        emote_names = _names_from(item, "fortniteDance", "fortniteEmotes")
        glider_names = _names_from(item, "fortniteGliders")

        screenshots: list[str] = []
        for key in (
            "fortniteSkinsScreenshot",
            "fortnitePickaxesScreenshot",
            "fortniteDanceScreenshot",
            "fortniteGlidersScreenshot",
        ):
            v = item.get(key)
            if isinstance(v, str) and v.startswith("http"):
                screenshots.append(v)
            elif isinstance(v, list):
                screenshots.extend(u for u in v if isinstance(u, str) and u.startswith("http"))

        email_change = None
        email_provider = str(item.get("emailProvider") or item.get("email_type") or "")
        change_flag = item.get("emailChange") or item.get("email_change_available")
        if change_flag is not None:
            email_change = bool(change_flag) if not isinstance(change_flag, str) else (
                change_flag.lower() in {"available", "yes", "true", "1"}
            )

        return LolzItem(
            item_id=item_id,
            url=url,
            title=title,
            description=desc,
            price=price,
            currency=currency,
            seller=seller,
            raw=raw if isinstance(raw, dict) else {},
            skins=int(item.get("fortniteSkinCount", len(skin_names)) or len(skin_names)),
            pickaxes=int(item.get("fortnitePickaxeCount", len(pickaxe_names)) or len(pickaxe_names)),
            emotes=int(item.get("fortniteDanceCount", len(emote_names)) or len(emote_names)),
            gliders=int(item.get("fortniteGliderCount", len(glider_names)) or len(glider_names)),
            level=int(item.get("fortniteLevel") or 0),
            vbucks=int(item.get("fortniteVbucks") or item.get("fortniteBalance") or 0),
            region=str(item.get("fortniteRegion") or item.get("region") or ""),
            email_provider=email_provider,
            email_change_available=email_change,
            cooldown=str(item.get("cooldown_to") or item.get("cooldown") or ""),
            skin_names=skin_names,
            pickaxe_names=pickaxe_names,
            emote_names=emote_names,
            glider_names=glider_names,
            screenshot_urls=screenshots,
        )


def _names_from(item: dict[str, Any], *keys: str) -> list[str]:
    """Pull a list-of-name strings from one of several possible checker keys."""
    for key in keys:
        val = item.get(key)
        if not val:
            continue
        if isinstance(val, list):
            out: list[str] = []
            for entry in val:
                if isinstance(entry, str):
                    out.append(entry)
                elif isinstance(entry, dict):
                    name = entry.get("name") or entry.get("title") or entry.get("id")
                    if name:
                        out.append(str(name))
            if out:
                return out
        elif isinstance(val, dict):
            return [str(v) for v in val.values()]
        elif isinstance(val, str):
            return [s.strip() for s in val.split(",") if s.strip()]
    return []


class LolzPurchaseError(RuntimeError):
    """Raised when fast_buy fails."""


class LolzTransientError(RuntimeError):
    """Raised on network/maintenance-style errors that should not invalidate a lot."""
