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
        """Find the freshly-created offer id on FunPay.

        offerSave only returns the subcategory redirect URL, so we have to
        scrape. Try in order:
        1. ``lots/<subcategory>/trade`` — the subcategory listing FunPay
           redirects to after save. Contains every offer (active + ours)
           with both ``data-user`` and ``data-offer`` / href=``?id=N``.
        2. ``users/<id>/`` — seller's public page; shows only offers that
           are currently visible (may miss freshly-created ones still being
           moderated).
        """
        from bs4 import BeautifulSoup

        user_id = getattr(self._account, "id", None)
        if not user_id:
            logger.warning(
                "Cannot scrape for offer id: FunPay account has no id attribute."
            )
            return None

        candidate_urls = [
            f"lots/{self.fortnite_subcategory_id}/trade",
            f"users/{user_id}/",
        ]
        title_norm = title.strip().lower()

        for url in candidate_urls:
            try:
                resp = await asyncio.to_thread(
                    self._account.method, "get", url, {"accept": "*/*"}, {}, False, False
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("FunPay scrape GET %s failed: %s", url, exc)
                continue
            status = getattr(resp, "status_code", 0)
            if status != 200:
                logger.warning("FunPay scrape GET %s returned %s", url, status)
                continue

            bs = BeautifulSoup(resp.text, "html.parser")
            own_offers: list[tuple[int, str]] = []
            for anchor in bs.find_all("a"):
                offer_id = _offer_id_from_anchor(anchor)
                if not offer_id:
                    continue
                # Filter to the seller's own offers when the listing exposes
                # data-user; on /users/<id>/ every row is ours so accept all.
                data_user = anchor.get("data-user")
                if data_user and str(data_user) != str(user_id):
                    continue
                desc_node = (
                    anchor.find(class_="tc-desc-text")
                    or anchor.find(class_="tc-desc")
                    or anchor.find(class_="tc-title")
                )
                desc_text = (
                    desc_node.get_text(" ", strip=True).lower()
                    if desc_node
                    else anchor.get_text(" ", strip=True).lower()
                )
                own_offers.append((offer_id, desc_text))

            logger.info(
                "FunPay scrape of %s found %d own offers (title=%r).",
                url, len(own_offers), title,
            )
            if not own_offers:
                continue

            # Best exact prefix match wins.
            for offer_id, desc_text in own_offers:
                if desc_text and (
                    desc_text.startswith(title_norm) or title_norm.startswith(desc_text)
                ):
                    return offer_id

            # Token-overlap fallback.
            title_tokens = set(title_norm.split())
            best: tuple[int, int] | None = None
            for offer_id, desc_text in own_offers:
                shared = len(set(desc_text.split()) & title_tokens)
                if shared and (best is None or shared > best[0]):
                    best = (shared, offer_id)
            if best:
                return best[1]

            # Subcategory listing: pick the first own offer (most recent is
            # typically at the top of the table when sorting is by date).
            if url.endswith("/trade") and own_offers:
                return own_offers[0][0]

        return None

    async def update_lot_fields(self, lot_id: int, edits: dict[str, str]) -> None:
        await self.init()
        fields = await asyncio.to_thread(self._account.get_lot_fields, lot_id)
        fields.edit_fields(edits)
        await asyncio.to_thread(self._account.save_lot, fields)

    async def delete_lot(self, lot_id: int) -> None:
        """Deactivate + delete an offer."""
        await self.init()
        try:
            await self.update_lot_fields(lot_id, {"active": ""})
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not deactivate lot %s: %s", lot_id, exc)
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
        await self.init()
        await asyncio.to_thread(self._account.send_message, chat_id, text)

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


def _offer_id_from_anchor(anchor: Any) -> int | None:
    """Extract the numeric offer id from a FunPay listing anchor.

    Tries ``data-offer`` / ``data-id`` first, then falls back to the
    ``href`` query string (``?id=N`` / ``?offer=N``).
    """
    for attr in ("data-offer", "data-id", "data-offer-id"):
        raw = anchor.get(attr) if hasattr(anchor, "get") else None
        if raw and str(raw).isdigit():
            return int(raw)
    href = anchor.get("href") if hasattr(anchor, "get") else None
    if href:
        match = _OFFER_ID_RE.search(href)
        if match:
            for group in match.groups():
                if group and group.isdigit():
                    return int(group)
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
