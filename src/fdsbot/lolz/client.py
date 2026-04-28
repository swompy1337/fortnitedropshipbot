"""Thin async wrapper around the LOLZTEAM market client.

Exposes the handful of operations our pipeline actually needs:

* fetching a lot's full details (title, description, cosmetics counters, image
  URLs from the checker) by URL or numeric ID;
* fast-buy (``/{item_id}/fast-buy``);
* validity check (``/{item_id}/check-account``) used by the 5-minute validator;
* downloading screenshots so we can re-upload them on FunPay.

We hide all library-specific quirks here so the rest of the project can pretend
the Lolz API is a clean async function set.

The underlying :class:`LOLZTEAM.Client.Market` is @UNIVERSAL: the same methods
work in sync and async contexts — when called from inside an event loop they
return awaitables. We take advantage of that and ``await`` them directly.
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
    """Async-friendly wrapper around the LOLZTEAM Market client."""

    def __init__(self, token: str, secret_answer: str = "", proxy: str | None = None) -> None:
        from LOLZTEAM.Client import Market

        self._market = Market(token=token, proxy=proxy)
        # Kept for backwards compatibility — market.purchasing.fast doesn't take a
        # secret answer; the seller-side secret-answer flow is part of the user's
        # account settings on lolz.market. Included so existing config.yaml files
        # don't break.
        self._secret_answer = secret_answer
        self._token = token
        self._proxy = proxy

    # -- public --

    async def get_item(self, item_id: int) -> LolzItem:
        """Fetch a single lot by id, including checker payload."""
        response = await self._market.managing.get(item_id=item_id)
        raw = _to_json(response)
        if not isinstance(raw, dict):
            raise LolzError(f"Unexpected Lolz response for item {item_id}: {raw!r}")
        if raw.get("errors"):
            raise LolzError(f"Lolz error for item {item_id}: {raw['errors']}")
        return self._parse_item(item_id, raw)

    async def fast_buy(self, item_id: int, expected_price: float | None = None) -> dict[str, Any]:
        """Attempt to purchase the item using the fast-buy endpoint.

        Raises :class:`LolzPurchaseError` if the API rejects the buy.
        """
        try:
            if expected_price is not None:
                response = await self._market.purchasing.fast(item_id=item_id, price=expected_price)
            else:
                response = await self._market.purchasing.fast(item_id=item_id)
        except Exception as exc:  # noqa: BLE001
            raise LolzPurchaseError(str(exc)) from exc

        data = _to_json(response)
        if isinstance(data, dict) and data.get("errors"):
            raise LolzPurchaseError(str(data["errors"]))
        return data if isinstance(data, dict) else {"raw": data}

    async def get_purchased_credentials(self, item_id: int) -> tuple[str, str]:
        """Return ``(login, password)`` of an already-purchased account."""
        response = await self._market.managing.get(item_id=item_id)
        raw = _to_json(response)
        item = raw.get("item", raw) if isinstance(raw, dict) else {}
        login_data = item.get("loginData") or {}

        login = (
            login_data.get("login")
            or item.get("login_login")
            or item.get("account_login")
            or item.get("login")
            or ""
        )
        password = (
            login_data.get("password")
            or item.get("login_password")
            or item.get("account_password")
            or item.get("password")
            or ""
        )
        if not login or not password:
            raise LolzPurchaseError(f"No credentials returned for item {item_id}")
        return login, password

    async def check_alive(self, item_id: int) -> tuple[bool, str | None]:
        """Re-check validity via Lolz's ``check-account`` endpoint.

        Returns ``(alive, reason_if_dead)``. Transient network / maintenance
        errors raise :class:`LolzTransientError` so the validator doesn't
        increment the error counter.
        """
        try:
            response = await self._market.purchasing.check(item_id=item_id)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).lower()
            if any(s in msg for s in ("network", "timed out", "timeout", "maintenance", "502", "503")):
                raise LolzTransientError(str(exc)) from exc
            return False, str(exc)

        data = _to_json(response)
        if not isinstance(data, dict):
            return False, f"Unexpected check-account response: {data!r}"

        errors = data.get("errors")
        if errors:
            joined = errors if isinstance(errors, str) else " / ".join(str(e) for e in errors)
            if any(s in joined.lower() for s in ("maintenance", "try again", "temporar")):
                raise LolzTransientError(joined)
            return False, joined

        item = data.get("item", data)
        if not item:
            return False, "Item not found"
        if item.get("item_state") in {"deleted", "closed"} or item.get("active") is False:
            return False, f"Item state = {item.get('item_state')}"
        if str(item.get("emailType", "")).lower() in {"invalid", "bad"}:
            return False, "Email invalid"
        if item.get("hasCooldown") is False and item.get("cooldown_to"):
            return False, "Cooldown reset (отлёжка сбита)"

        status = str(data.get("status") or data.get("result") or "").lower()
        if status in {"invalid", "bad", "dead", "error"}:
            return False, f"check-account status={status}"

        return True, None

    async def download_image(self, url: str) -> bytes:
        async with httpx.AsyncClient(timeout=30, proxy=self._proxy) as client:
            r = await client.get(url)
            r.raise_for_status()
            return r.content

    # -- internals --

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


def _to_json(response: Any) -> Any:
    """Return the JSON body of an httpx Response (or pass-through dicts)."""
    if response is None:
        return None
    if isinstance(response, dict):
        return response
    fn = getattr(response, "json", None)
    if fn is None:
        return response
    result = fn() if callable(fn) else fn
    if asyncio.iscoroutine(result):
        # Shouldn't happen with httpx.Response, but guard defensively.
        raise RuntimeError("Got coroutine from .json() — call from await context")
    return result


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


class LolzError(RuntimeError):
    """Raised on any non-transient Lolz API error."""


class LolzPurchaseError(LolzError):
    """Raised when fast_buy fails."""


class LolzTransientError(RuntimeError):
    """Raised on network/maintenance-style errors that should not invalidate a lot."""
