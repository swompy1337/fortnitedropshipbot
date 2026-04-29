"""Async wrapper around the FunPayAPI library + low-level helpers we need.

The ``FunPayAPI`` package is sync, so blocking calls go through a thread
executor. We expose a focused surface area:

* ``init`` – authenticate and load app data;
* ``create_lot`` – create a brand-new offer in the Fortnite subcategory by
  starting from an existing offer template (FunPay's "копия" workflow) or by
  POSTing an empty ``offerSave`` and then editing fields;
* ``update_lot`` / ``delete_lot``;
* ``raise_lots`` – the auto-bump call;
* ``listen_events`` – yields :class:`FunPayAPI.types.event` objects;
* ``send_message`` – send text in a buyer chat.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from typing import Any

logger = logging.getLogger(__name__)


class FunPayClient:
    def __init__(
        self,
        golden_key: str,
        user_agent: str | None = None,
        proxy: dict[str, str] | None = None,
        fortnite_subcategory_id: int = 248,
        fortnite_category_id: int = 156,
        lot_fields: dict[str, str] | None = None,
    ) -> None:
        from FunPayAPI import Account

        from ._patches import apply_patches

        apply_patches()

        self._account = Account(golden_key=golden_key, user_agent=user_agent, proxy=proxy)
        self.fortnite_subcategory_id = fortnite_subcategory_id
        self.fortnite_category_id = fortnite_category_id
        self.lot_fields = dict(lot_fields or {})
        self._init_lock = asyncio.Lock()
        self._initiated = False

    @property
    def account(self):
        return self._account

    async def init(self) -> None:
        async with self._init_lock:
            if self._initiated:
                return
            await asyncio.to_thread(self._account.get)
            self._initiated = True
            logger.info("FunPay account loaded: id=%s username=%s", self._account.id, self._account.username)

    # -- lots --

    async def create_lot(
        self,
        *,
        title: str,
        description: str,
        title_en: str = "",
        description_en: str = "",
        price: float,
        currency: str,
        image_ids: list[int],
        platform: str = "",
        skin_count: int = 0,
        extra_fields: dict[str, str] | None = None,
    ) -> int:
        """Create a new lot in the configured Fortnite subcategory.

        Mirrors FunPay's own web flow and matches the reference implementations
        in ``funpayhub/funpaybotengine`` and ``kostromin59/funpay``:

        1. ``GET /lots/offerEdit?node=<subcat_id>`` — returns the full HTML
           page of the "new lot" form with every subcategory-specific input
           pre-filled. **No XHR header**; FunPay returns the full HTML page.
           The form lives at ``div.page-content > form`` and contains a hidden
           ``offer_id=0`` + ``node_id=<subcat>`` + ``csrf_token``.
        2. Serialize every named control (input / textarea / select /
           checkbox) just as the browser would.
        3. Override ``fields[summary][*]``, ``fields[desc][*]``, ``price``,
           ``currency``, ``active``, ``deactivate_after_sale`` and
           ``fields[images]`` (comma-separated integer ids — **not**
           ``fields[images][0]=...``; that was wrong).
        4. ``POST /lots/offerSave`` with the full field set.

        If step 1 returns 403 or the form isn't found, the seller hasn't
        activated this subcategory for selling and needs to do so first.
        """
        from bs4 import BeautifulSoup

        await self.init()

        # -- 1. fetch the "new lot" form page for the subcategory ---
        # Reference: funpayhub/funpaybotengine GetOfferFields sends
        # {"node": subcategory_id} with no XHR header → full HTML page.
        form_url = f"lots/offerEdit?node={self.fortnite_subcategory_id}"
        form_resp = await asyncio.to_thread(
            self._account.method, "get", form_url, {"accept": "*/*"}, {}, False, False
        )
        if form_resp.status_code == 403:
            raise FunPayLotError(
                "FunPay 403 Forbidden при открытии формы нового лота. "
                f"Подкатегория {self.fortnite_subcategory_id} не активирована для продаж. "
                "Откройте в браузере страницу с ценами на Fortnite "
                "(https://funpay.com/chips/) и активируйте продажу аккаунтов Fortnite."
            )
        if form_resp.status_code != 200:
            raise FunPayLotError(
                f"FunPay вернул HTTP {form_resp.status_code} на offerEdit: {form_resp.text[:200]}"
            )

        html = form_resp.text
        if not html.strip():
            raise FunPayLotError("offerEdit returned an empty body")

        bs = BeautifulSoup(html, "html.parser")
        # Reference: `div.page-content > form` (funpayparsers OfferFieldsParser).
        form_root = bs.select_one("div.page-content > form")
        if form_root is None:
            # Fallback: any form containing fields[summary][ru].
            for form in bs.find_all("form"):
                if form.find(attrs={"name": "fields[summary][ru]"}):
                    form_root = form
                    break
        if form_root is None:
            raise FunPayLotError(
                "Форма нового лота не найдена на странице offerEdit. "
                f"Скорее всего, подкатегория {self.fortnite_subcategory_id} не активирована "
                "в вашем профиле продавца — активируйте продажи Fortnite на FunPay и повторите."
            )

        # Serialize the form the same way `funpayparsers.serialize_form` does:
        # every *[name]:not([disabled]) element contributes its value.
        fields: dict[str, str] = {}
        for node in form_root.find_all(attrs={"name": True}):
            if node.has_attr("disabled"):
                continue
            name = node.get("name")
            if not name:
                continue

            tag = node.name.lower()
            if tag == "textarea":
                value = node.text or ""
            elif tag == "select":
                selected = node.find("option", selected=True)
                if selected is not None:
                    value = selected.get("value", "")
                elif name == "server_id" and platform:
                    # FunPay's Fortnite platform list looks like
                    # "(PC) Battle Royale", "(PS) Battle Royale", "(Xbox) Battle Royale",
                    # + Save the World variants. Pick the Battle Royale option for
                    # the detected platform.
                    value = _choose_platform_option(node, platform)
                else:
                    # Browser default behaviour: a <select> with no explicit
                    # [selected] option submits the first option's value.
                    first_non_empty = next(
                        (opt for opt in node.find_all("option")
                         if opt.get("value")),
                        None,
                    )
                    value = first_non_empty.get("value", "") if first_non_empty else ""
            elif tag == "input":
                input_type = (node.get("type") or "").lower()
                if input_type == "checkbox":
                    value = "on" if node.has_attr("checked") else ""
                elif input_type == "radio":
                    if fields.get(name):
                        continue
                    value = node.get("value", "") if node.has_attr("checked") else ""
                else:
                    value = node.get("value", "")
            else:
                value = node.get("value", "")
            fields[name] = value

        # -- 2. override with our values ----
        # FunPay's Fortnite subcategory requires BOTH locales. Empty [en] →
        # "Заполните это поле"; Russian text in [en] → "некорректное английское
        # описание". Both locales are filled in a language-appropriate way.
        fields["fields[summary][ru]"] = title
        fields["fields[summary][en]"] = title_en or title
        fields["fields[desc][ru]"] = description
        fields["fields[desc][en]"] = description_en or description
        fields["price"] = f"{price:.2f}"
        if currency:
            fields["currency"] = currency.upper()
        # fields[skin] is a free-text input for the Fortnite subcategory
        # ("Укажите количество скинов персонажей"). Must be >= 1 — FunPay
        # rejects empty AND "0" as "Заполните это поле". Clamp up to 1 when
        # the Lolz checker didn't surface a value.
        fields["fields[skin]"] = str(max(int(skin_count or 0), 1))
        # Lot inventory count (the "Наличие" field on the edit page).
        fields.setdefault("amount", "1")
        fields["active"] = "on"
        fields["deactivate_after_sale"] = "on"
        fields["location"] = "trade"
        # Images go as ONE comma-separated field, not fields[images][i].
        if image_ids:
            fields["fields[images]"] = ",".join(str(i) for i in image_ids)
        # csrf_token from the form is the session-bound one; only fall back to
        # the account-level token when the form didn't include it.
        if not fields.get("csrf_token") and self._account.csrf_token:
            fields["csrf_token"] = self._account.csrf_token
        # Config-level overrides (platform, server_id, etc.) take priority
        # over the per-call extra_fields so users can hard-pin category
        # fields that are common to all lots.
        if extra_fields:
            fields.update(extra_fields)
        if self.lot_fields:
            fields.update({str(k): str(v) for k, v in self.lot_fields.items()})

        logger.debug(
            "FunPay offerSave fields for node %s: %s",
            self.fortnite_subcategory_id,
            sorted(fields.keys()),
        )

        save_headers = {
            "accept": "*/*",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "x-requested-with": "XMLHttpRequest",
        }
        resp = await asyncio.to_thread(
            self._account.method, "post", "lots/offerSave", save_headers, fields, False, True
        )
        try:
            data = resp.json()
        except ValueError:
            # Save succeeded with no JSON body (rare but possible).
            data = {}

        if data.get("error"):
            # FunPay surfaces more details in `msg` + per-field `errors` —
            # plumb them through so the caller knows exactly what went wrong.
            detail = data.get("msg") or data.get("error")
            per_field = data.get("errors") or []
            if per_field:
                try:
                    pairs = ", ".join(f"{k}: {v}" for k, v in per_field)
                except Exception:  # noqa: BLE001
                    pairs = str(per_field)
                detail = f"{detail} ({pairs})"
            raise FunPayLotError(f"FunPay rejected new lot: {detail}")

        new_id = _extract_offer_id(data)
        if new_id:
            return new_id

        # FunPay's offerSave succeeded but the response body contains only
        # a redirect URL to the subcategory listing (no offer id). Find the
        # freshly-created lot by fetching our own lots in that subcategory
        # and picking the top row whose title matches the one we submitted.
        logger.info(
            "FunPay offerSave returned no explicit offer id (data=%r); "
            "falling back to subcategory scrape.",
            data,
        )
        found = await self._find_my_offer_id_by_title(title)
        if found:
            return found
        raise FunPayLotError(
            f"FunPay accepted the lot but its id couldn't be determined "
            f"(response={data!r}). Check FunPay manually."
        )

    async def _find_my_offer_id_by_title(self, title: str) -> int | None:
        """Find the freshly-created offer id by parsing our own profile.

        Uses ``FunPayAPI.Account.get_user`` which already walks the
        ``/users/<id>/`` page and builds a ``UserProfile`` with every
        ``LotShortcut`` grouped by subcategory. We filter to the
        configured Fortnite subcategory and match by description.
        """
        user_id = getattr(self._account, "id", None)
        if not user_id:
            logger.warning(
                "Cannot locate offer id: FunPay account has no id attribute."
            )
            return None

        try:
            profile = await asyncio.to_thread(self._account.get_user, user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("FunPay get_user(%s) failed: %s", user_id, exc)
            return None

        try:
            all_lots = profile.get_lots()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not enumerate lots for user %s: %s", user_id, exc)
            return None

        own_subcategory_lots: list[Any] = []
        for lot in all_lots:
            subcat = getattr(lot, "subcategory", None)
            subcat_id = getattr(subcat, "id", None) if subcat else None
            if subcat_id == self.fortnite_subcategory_id:
                own_subcategory_lots.append(lot)

        logger.info(
            "FunPay profile %s has %d lots total, %d in subcategory %s.",
            user_id, len(all_lots), len(own_subcategory_lots),
            self.fortnite_subcategory_id,
        )

        if not own_subcategory_lots:
            return None

        title_norm = title.strip().lower()
        title_tokens = set(title_norm.split())

        # 1) Exact / prefix description match.
        for lot in own_subcategory_lots:
            desc = (getattr(lot, "description", "") or "").strip().lower()
            if desc and (desc.startswith(title_norm) or title_norm.startswith(desc)):
                return _coerce_offer_id(lot.id)

        # 2) Best token-overlap match.
        best: tuple[int, Any] | None = None
        for lot in own_subcategory_lots:
            desc = (getattr(lot, "description", "") or "").strip().lower()
            shared = len(set(desc.split()) & title_tokens)
            if shared and (best is None or shared > best[0]):
                best = (shared, lot)
        if best:
            return _coerce_offer_id(best[1].id)

        # 3) Last resort — take the newest lot in the subcategory (FunPay
        # renders them in reverse-chronological order, most recent first).
        return _coerce_offer_id(own_subcategory_lots[0].id)

    async def update_lot_fields(self, lot_id: int, edits: dict[str, str]) -> None:
        await self.init()
        fields = await asyncio.to_thread(self._account.get_lot_fields, lot_id)
        fields.edit_fields(edits)
        await asyncio.to_thread(self._account.save_lot, fields)

    async def delete_lot(self, lot_id: int) -> None:
        """Delete an offer.

        We previously tried to deactivate the lot first via
        ``update_lot_fields(active="")`` but that would fail with
        ``Expecting value: line 1 column 1 (char 0)`` whenever FunPay
        had already auto-deactivated the lot (e.g. ``deactivate_after_sale``
        was set and the lot got sold). The ``offerDelete`` endpoint
        works regardless of whether the lot is active or not, so call
        it directly.
        """
        await self.init()
        headers = {
            "accept": "*/*",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "x-requested-with": "XMLHttpRequest",
        }
        payload = {"offer_id": str(lot_id), "csrf_token": self._account.csrf_token or ""}
        await asyncio.to_thread(
            self._account.method, "post", "lots/offerDelete", headers, payload, False, False
        )

    async def raise_lots(self) -> None:
        await self.init()
        try:
            await asyncio.to_thread(
                self._account.raise_lots, self.fortnite_category_id
            )
        except Exception as exc:  # noqa: BLE001
            # FunPay returns errors when raising too soon — that's fine, log and move on.
            logger.info("raise_lots returned: %s", exc)

    # -- chat --

    async def send_message(self, chat_id: int | str, text: str) -> None:
        """Send a chat message, tolerating FunPayAPI's response-parse bug.

        FunPayAPI's ``Account.send_message`` parses the returned HTML to
        build a ``Message`` object. On some responses the parser can't find
        ``div.message-text`` and raises ``AttributeError`` *after the
        message was already delivered*. Swallow that specific failure so
        the sales flow continues; re-raise everything else.
        """
        await self.init()
        try:
            await asyncio.to_thread(self._account.send_message, chat_id, text)
        except AttributeError as exc:
            # Delivery succeeded; library just choked on the response HTML.
            logger.warning(
                "FunPay send_message returned a response the library couldn't "
                "parse (chat=%s): %s. Message was most likely delivered.",
                chat_id, exc,
            )

    async def get_order(self, order_id: str) -> Any:
        await self.init()
        return await asyncio.to_thread(self._account.get_order, order_id)

    async def refund(self, order_id: str) -> None:
        await self.init()
        await asyncio.to_thread(self._account.refund, order_id)

    # -- events --

    async def listen_events(self, requests_delay: float = 4.0) -> AsyncIterator[Any]:
        """Yield FunPay events from a background-thread Runner.

        Implementation detail: ``Runner.listen`` is a blocking generator, so we
        run it inside a worker thread and bridge events through ``asyncio.Queue``.
        """
        from FunPayAPI import Runner

        await self.init()

        runner = Runner(self._account)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue()
        sentinel = object()

        def _worker() -> None:
            try:
                for event in runner.listen(requests_delay=requests_delay):
                    asyncio.run_coroutine_threadsafe(queue.put(event), loop)
            except Exception as exc:  # noqa: BLE001
                logger.exception("FunPay runner crashed: %s", exc)
            finally:
                asyncio.run_coroutine_threadsafe(queue.put(sentinel), loop)

        loop.run_in_executor(None, _worker)

        while True:
            event = await queue.get()
            if event is sentinel:
                break
            yield event


class FunPayLotError(RuntimeError):
    pass


_OFFER_ID_RE = re.compile(r"(?:offer(?:[_-]?id)?|id)=(\d+)|/offer/(\d+)")


def _coerce_offer_id(raw: Any) -> int | None:
    """Normalize a ``LotShortcut.id`` (int or numeric str) to an int."""
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


def _extract_offer_id(data: Any) -> int | None:
    """Pull the numeric offer id out of FunPay's offerSave response."""
    if not isinstance(data, dict):
        return None
    # Common explicit fields.
    for key in ("offer", "offer_id", "id", "lot_id"):
        value = data.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    # Some responses embed the id inside a URL (?offer=N, ?id=N, /offer/N).
    for key in ("url", "location", "redirect"):
        url = data.get(key)
        if not isinstance(url, str) or not url:
            continue
        match = _OFFER_ID_RE.search(url)
        if match:
            for group in match.groups():
                if group and group.isdigit():
                    return int(group)
    return None


_PLATFORM_MARKERS: dict[str, tuple[str, ...]] = {
    "pc": ("(pc)", "pc "),
    "ps": ("(ps)", "(ps4)", "(ps5)", "playstation", "(psn)"),
    "xbox": ("(xbox)", "xbox"),
}


def _choose_platform_option(select_node: Any, platform: str) -> str:
    """Find the <option> matching ``platform`` on a FunPay platform select.

    The Fortnite platform list is rendered as
    ``(PC) Battle Royale`` / ``(PS) Battle Royale`` / ``(Xbox) Battle Royale``
    plus ``Save the World`` variants. We prefer "Battle Royale" because it's
    the mode 99% of dropshippable accounts are tied to. Returns the option
    ``value`` attribute (a numeric id) or ``""`` if no match.
    """
    platform = (platform or "").lower().strip()
    markers = _PLATFORM_MARKERS.get(platform, ())
    if not markers:
        return ""

    options = [opt for opt in select_node.find_all("option") if opt.get("value")]
    if not options:
        return ""

    # First pass: platform match + Battle Royale preference.
    for opt in options:
        text = opt.get_text(strip=True).lower()
        if any(m in text for m in markers) and "battle royale" in text:
            return opt.get("value", "")
    # Second pass: any option matching the platform tag.
    for opt in options:
        text = opt.get_text(strip=True).lower()
        if any(m in text for m in markers):
            return opt.get("value", "")
    return ""
