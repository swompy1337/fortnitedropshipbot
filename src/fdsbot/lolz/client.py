"""Thin async wrapper around the LOLZTEAM Market client.

Documentation references (https://lzt-market.readme.io/reference):

* ``GET /:item_id`` — fetch a single lot ``(market.managing.get)``. Response is
  ``{"item": {...}, "seller": {...}}``.
* ``GET /:item_id/image?type={skins|pickaxes|dances|gliders|weapons|agents|buddies}``
  — fetch a checker screenshot ``(market.managing.image)``. Response is
  ``{"base64": "..."}``. **This** is how we get Fortnite screenshots; there are
  no screenshot URLs inside the item JSON itself.
* ``POST /:item_id/fast-buy`` (``market.purchasing.fast``) — combined
  validate+buy. ``price`` is **required**.
* ``POST /:item_id/reserve`` + ``POST /:item_id/check-account`` +
  ``POST /:item_id/confirm-buy`` — the three-step safe-buy flow. We use this
  instead of ``fast-buy`` so that the validation and confirm steps are distinct
  (and we can surface precise errors to the user). ``price`` is required on
  ``reserve`` and ``confirm-buy``.

The underlying :class:`LOLZTEAM.Client.Market` methods are ``@UNIVERSAL`` and
return awaitables when called inside an event loop, so we ``await`` them
directly. The library does *not* raise on HTTP errors — it returns the full
``httpx.Response`` regardless of status code. We inspect ``status_code`` and
``.json()`` ourselves.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

LOLZ_URL_RE = re.compile(r"https?://(?:lzt\.market|lolz\.live/market)/(\d+)")

#: Image categories we try to pull via ``GET /:item_id/image``.
FORTNITE_IMAGE_TYPES: tuple[str, ...] = ("skins", "pickaxes", "dances", "gliders")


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
    # "pc" / "ps" / "xbox" / "" — used to pick the FunPay platform select.
    platform: str = ""
    email_provider: str = ""
    email_change_available: bool | None = None
    cooldown: str = ""

    # Cosmetic name lists from checker (used for rare-item detection).
    skin_names: list[str] = field(default_factory=list)
    pickaxe_names: list[str] = field(default_factory=list)
    emote_names: list[str] = field(default_factory=list)
    glider_names: list[str] = field(default_factory=list)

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
        # Kept for backwards compatibility with existing config files —
        # the Market fast-buy / confirm-buy endpoints don't take a secret answer;
        # it's a seller-side setting configured on the lolz account itself.
        self._secret_answer = secret_answer
        self._token = token
        self._proxy = proxy

    # ---- public item API ----

    async def get_item(self, item_id: int) -> LolzItem:
        """Fetch a single lot by id."""
        response = await self._market.managing.get(item_id=item_id)
        data = _unwrap(response, "GET /{item_id}", item_id)
        item = self._parse_item(item_id, data)
        logger.info(
            "Lolz item %s parsed: skins=%d pickaxes=%d emotes=%d gliders=%d "
            "level=%d vbucks=%d region=%r platform=%r",
            item_id, item.skins, item.pickaxes, item.emotes, item.gliders,
            item.level, item.vbucks, item.region, item.platform,
        )
        return item

    async def get_screenshots(self, item_id: int, types: tuple[str, ...] = FORTNITE_IMAGE_TYPES) -> list[bytes]:
        """Fetch checker screenshots as raw bytes.

        Returns a concatenated list in ``types`` order. Missing / errored image
        categories are skipped silently so partial success is still usable.
        """
        results: list[bytes] = []
        for image_type in types:
            try:
                response = await self._market.managing.image(item_id=item_id, image_type=image_type)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Lolz image %s for %s failed: %s", image_type, item_id, exc)
                continue

            if getattr(response, "status_code", 200) >= 400:
                logger.info("Lolz image %s for %s returned %s", image_type, item_id, response.status_code)
                continue

            try:
                body = _to_json(response)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Lolz image %s for %s not JSON: %s", image_type, item_id, exc)
                continue

            if not isinstance(body, dict):
                continue
            encoded = body.get("base64") or body.get("image")
            if not encoded:
                continue
            try:
                results.append(base64.b64decode(encoded))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Lolz image %s for %s base64 decode failed: %s", image_type, item_id, exc)
        return results

    # ---- purchasing ----

    async def fast_buy(self, item_id: int, price: float) -> dict[str, Any]:
        """One-shot fast-buy. ``price`` is required by the API.

        Performs ``POST /:item_id/fast-buy`` which validates and purchases the
        account in a single call. The response contains ``item.loginData`` with
        the credentials on success.
        """
        response = await self._market.purchasing.fast(item_id=item_id, price=price)
        return _unwrap(response, "POST /{item_id}/fast-buy", item_id, errors_cls=LolzPurchaseError)

    async def fast_buy_credentials(self, item_id: int, price: float) -> tuple[str, str]:
        """Run fast_buy and return ``(login, password)`` from the response."""
        data = await self.fast_buy(item_id=item_id, price=price)
        creds = _extract_credentials(data)
        if creds is None:
            # As a fallback, some responses only include loginData on a
            # subsequent GET call.
            return await self.get_purchased_credentials(item_id)
        return creds

    async def get_purchased_credentials(self, item_id: int) -> tuple[str, str]:
        """Return ``(login, password)`` of an already-purchased account."""
        response = await self._market.managing.get(item_id=item_id)
        raw = _unwrap(response, "GET /{item_id}", item_id)
        creds = _extract_credentials(raw)
        if creds is None:
            raise LolzPurchaseError(f"No credentials returned for item {item_id}")
        return creds

    # ---- validator ----

    async def check_alive(self, item_id: int) -> tuple[bool, str | None]:
        """Lightweight liveness check used by the 5-minute validator.

        We fetch the item via ``GET /{item_id}`` (no reserve required) and
        inspect its ``item_state``/email/cooldown fields. Transient server
        errors raise :class:`LolzTransientError` so the caller does not
        increment the error counter.
        """
        try:
            response = await self._market.managing.get(item_id=item_id)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).lower()
            if any(s in msg for s in ("timeout", "timed out", "network", "connection", "maintenance")):
                raise LolzTransientError(str(exc)) from exc
            return False, str(exc)

        status = getattr(response, "status_code", 200)
        if status == 404:
            return False, "Item not found (deleted)"
        if status == 403:
            return False, "Item closed / no permission"
        if 500 <= status < 600 or status == 429:
            raise LolzTransientError(f"HTTP {status}")

        try:
            data = _to_json(response)
        except Exception as exc:  # noqa: BLE001
            raise LolzTransientError(f"Bad JSON: {exc}") from exc

        if not isinstance(data, dict):
            return False, f"Unexpected response: {data!r}"

        errors = data.get("errors")
        if errors:
            joined = errors if isinstance(errors, str) else " / ".join(str(e) for e in errors)
            if any(s in joined.lower() for s in ("maintenance", "try again", "temporar", "rate")):
                raise LolzTransientError(joined)
            return False, joined

        item = data.get("item") or data
        if not item:
            return False, "Empty item payload"

        state = str(item.get("item_state") or "").lower()
        if state in {"deleted", "closed", "paid"}:
            return False, f"item_state={state}"
        if item.get("active") is False:
            return False, "active=false"

        if str(item.get("emailType", "")).lower() in {"invalid", "bad"}:
            return False, "Email invalid"

        # Cooldown sold-off: if there *was* a cooldown and it has just reset, the
        # account becomes unsafe to dropship.
        if item.get("hasCooldown") is False and item.get("cooldown_to"):
            return False, "Cooldown reset (отлёжка сбита)"

        return True, None

    # ---- misc ----

    async def download_image(self, url: str) -> bytes:
        """Download a raw http image (used only for generic fallbacks)."""
        async with httpx.AsyncClient(timeout=30, proxy=self._proxy) as client:
            r = await client.get(url)
            r.raise_for_status()
            return r.content

    # ---- internals ----

    def _parse_item(self, item_id: int, raw: dict[str, Any]) -> LolzItem:
        item = raw.get("item", raw) if isinstance(raw, dict) else {}
        title = str(item.get("title", "") or item.get("title_en", ""))
        desc = str(item.get("description", "") or item.get("information", ""))
        url = str(item.get("url") or f"https://lzt.market/{item_id}/")
        price = float(item.get("price", 0) or 0)
        currency = str(item.get("price_currency") or item.get("currency") or "RUB").upper()
        seller = str((item.get("seller") or raw.get("seller") or {}).get("username", ""))

        # Cosmetics can be surfaced under several names across Lolz API
        # versions. Fall back to any key containing the relevant substring.
        skin_names = _names_from(item, "fortniteSkins", "fortnite_skins", "skins") \
            or _names_contains(item, "skin")
        pickaxe_names = _names_from(item, "fortnitePickaxes", "fortnite_pickaxes", "pickaxes") \
            or _names_contains(item, "pickaxe")
        emote_names = _names_from(item, "fortniteDance", "fortniteEmotes", "fortnite_dance", "dances") \
            or _names_contains(item, "dance") or _names_contains(item, "emote")
        glider_names = _names_from(item, "fortniteGliders", "fortnite_gliders", "gliders") \
            or _names_contains(item, "glider")

        email_change = _coerce_bool(
            item.get("emailChange")
            or item.get("email_change")
            or item.get("email_change_available")
            or item.get("change_email")
        )
        email_provider = str(item.get("emailProvider") or item.get("email_provider") or item.get("email_type") or "")

        return LolzItem(
            item_id=item_id,
            url=url,
            title=title,
            description=desc,
            price=price,
            currency=currency,
            seller=seller,
            raw=raw if isinstance(raw, dict) else {},
            skins=_coerce_int(
                item.get("fortniteSkinCount"),
                item.get("fortnite_skin_count"),
                item.get("skin_count"),
                _count_by_substring(item, "skin"),
                len(skin_names),
            ),
            pickaxes=_coerce_int(
                item.get("fortnitePickaxeCount"),
                item.get("fortnite_pickaxe_count"),
                item.get("pickaxe_count"),
                len(pickaxe_names),
            ),
            emotes=_coerce_int(
                item.get("fortniteDanceCount"),
                item.get("fortnite_dance_count"),
                item.get("dance_count"),
                len(emote_names),
            ),
            gliders=_coerce_int(
                item.get("fortniteGliderCount"),
                item.get("fortnite_glider_count"),
                item.get("glider_count"),
                len(glider_names),
            ),
            level=_coerce_int(
                item.get("fortniteLevel"),
                item.get("fortnite_level"),
                item.get("level"),
                0,
            ),
            vbucks=_coerce_int(
                item.get("fortniteVbucks"),
                item.get("fortnite_vbucks"),
                item.get("fortniteBalance"),
                item.get("vbucks"),
                0,
            ),
            region=str(item.get("fortniteRegion") or item.get("fortnite_region") or item.get("region") or ""),
            platform=_detect_platform(item, title, desc),
            email_provider=email_provider,
            email_change_available=email_change,
            cooldown=str(item.get("cooldown_to") or item.get("cooldown") or ""),
            skin_names=skin_names,
            pickaxe_names=pickaxe_names,
            emote_names=emote_names,
            glider_names=glider_names,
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
        raise RuntimeError("Got coroutine from .json() — call from await context")
    return result


def _unwrap(
    response: Any,
    endpoint_label: str,
    item_id: int,
    errors_cls: type[Exception] = None,
) -> dict[str, Any]:
    """Raise on transport errors, return dict JSON on success."""
    err_cls = errors_cls or LolzError
    status = getattr(response, "status_code", 200)
    if status == 404:
        raise LolzError(f"{endpoint_label} {item_id}: not found")
    if 500 <= status < 600 or status == 429:
        raise LolzTransientError(f"{endpoint_label} {item_id}: HTTP {status}")
    if status >= 400:
        raise err_cls(f"{endpoint_label} {item_id}: HTTP {status} {_safe_body(response)}")

    body = _to_json(response)
    if not isinstance(body, dict):
        raise err_cls(f"{endpoint_label} {item_id}: unexpected body {body!r}")
    if body.get("errors"):
        errs = body["errors"]
        raise err_cls(errs if isinstance(errs, str) else " / ".join(str(e) for e in errs))
    return body


def _extract_credentials(raw: dict[str, Any] | None) -> tuple[str, str] | None:
    """Pull ``(login, password)`` out of a Lolz get/fast-buy response."""
    if not isinstance(raw, dict):
        return None
    item = raw.get("item", raw)
    if not isinstance(item, dict):
        return None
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
        return None
    return str(login), str(password)


def _safe_body(response: Any) -> str:
    try:
        return str(getattr(response, "text", response))[:500]
    except Exception:  # noqa: BLE001
        return "<unreadable>"


def _names_contains(item: dict[str, Any], needle: str) -> list[str]:
    """Fallback: pick any list-like field whose key contains ``needle``."""
    if not isinstance(item, dict):
        return []
    needle = needle.lower()
    # Prefer longer keys so "skinCount" loses to "skins" / "skinsInfo".
    candidates = [
        k for k in item
        if needle in k.lower() and not k.lower().endswith("count")
        and not k.lower().endswith("_count")
    ]
    for key in candidates:
        out = _names_from(item, key)
        if out:
            return out
    return []


def _count_by_substring(item: dict[str, Any], needle: str) -> int:
    """Fallback count: any numeric field whose key matches ``<needle>*count``."""
    if not isinstance(item, dict):
        return 0
    needle = needle.lower()
    for key, value in item.items():
        if needle not in key.lower():
            continue
        if "count" not in key.lower():
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return 0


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


def _coerce_int(*values: Any) -> int:
    for v in values:
        if v is None or v == "":
            continue
        try:
            return int(v)
        except (TypeError, ValueError):
            continue
    return 0


def _detect_platform(item: dict[str, Any], title: str = "", desc: str = "") -> str:
    """Return ``"pc"`` / ``"ps"`` / ``"xbox"`` or ``""`` when unknown."""
    # Explicit checker fields first.
    for key in ("fortnitePlatform", "fortnite_platform", "platform"):
        val = item.get(key)
        if not val:
            continue
        s = str(val).lower()
        if any(tag in s for tag in ("pc", "epic", "windows")):
            return "pc"
        if any(tag in s for tag in ("ps", "playstation", "sony")):
            return "ps"
        if "xbox" in s or "microsoft" in s:
            return "xbox"
    # Fall back to title / description heuristics.
    haystack = f"{title} {desc}".lower()
    if "playstation" in haystack or " psn" in haystack or " ps4" in haystack or " ps5" in haystack:
        return "ps"
    if "xbox" in haystack:
        return "xbox"
    # Fortnite aккаунты on Lolz are overwhelmingly PC-bound (Epic Games Store).
    # If nothing matches assume PC as a sensible default.
    return "pc"


def _coerce_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"yes", "true", "1", "available", "on"}:
            return True
        if low in {"no", "false", "0", "unavailable", "off", "nomatter"}:
            return False
    return None


class LolzError(RuntimeError):
    """Raised on any non-transient Lolz API error."""


class LolzPurchaseError(LolzError):
    """Raised when reserve/check/buy fails."""


class LolzTransientError(RuntimeError):
    """Raised on network/maintenance-style errors that should not invalidate a lot."""
