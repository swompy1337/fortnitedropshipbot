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
from collections.abc import AsyncIterator
from typing import Any

logger = logging.getLogger(__name__)


class FunPayClient:
    def __init__(
        self,
        golden_key: str,
        user_agent: str | None = None,
        proxy: dict[str, str] | None = None,
        fortnite_subcategory_id: int = 1162,
        fortnite_category_id: int = 156,
    ) -> None:
        from FunPayAPI import Account

        self._account = Account(golden_key=golden_key, user_agent=user_agent, proxy=proxy)
        self.fortnite_subcategory_id = fortnite_subcategory_id
        self.fortnite_category_id = fortnite_category_id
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
        price: float,
        currency: str,
        image_ids: list[int],
        extra_fields: dict[str, str] | None = None,
    ) -> int:
        """Create a new lot in the configured Fortnite subcategory.

        FunPay's web UI creates a lot in two steps:

        1. ``GET /lots/offerEdit?node_id=<subcat>`` → returns an HTML form with
           every category-specific field (platform, region, email-change,
           hidden CSRF, etc.) pre-filled with sensible defaults. Posting
           ``/lots/offerSave`` with **only** a handful of fields fails with
           ``"Доступ запрещен"``.
        2. ``POST /lots/offerSave`` with the full field set, overriding title,
           description, price and images.

        We mimic that browser flow here. If step 1 returns ``403`` it means the
        seller hasn't activated the Fortnite subcategory in their FunPay
        profile — surface that as a clear error.
        """
        from bs4 import BeautifulSoup

        await self.init()

        # -- 1. fetch empty "new lot" form for the subcategory ---
        # For *existing* lots FunPay returns {"html": "..."} via XHR; for brand
        # new ones it often returns the full HTML page (or a snippet) directly,
        # so we try JSON first and fall back to treating the body as HTML.
        form_headers = {
            "accept": "*/*",
            "x-requested-with": "XMLHttpRequest",
        }
        # NB: FunPay uses `node=<id>` (not `node_id=`) on the offerEdit URL.
        # `offer=0` marks the form as "create new lot" in the POST phase; we
        # pass it here as well to stay consistent with the browser XHR.
        form_url = f"lots/offerEdit?node={self.fortnite_subcategory_id}&offer=0"
        form_resp = await asyncio.to_thread(
            self._account.method, "get", form_url, form_headers, {}, False, False
        )
        if form_resp.status_code == 403:
            raise FunPayLotError(
                "FunPay 403 Forbidden при открытии формы нового лота. "
                f"Проверьте, что подкатегория {self.fortnite_subcategory_id} активирована "
                "в вашем профиле продавца (Профиль → Мои предложения)."
            )
        if form_resp.status_code != 200:
            raise FunPayLotError(
                f"FunPay вернул HTTP {form_resp.status_code} на offerEdit: {form_resp.text[:200]}"
            )

        body_text = form_resp.text
        html: str
        try:
            payload = form_resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("html"):
            html = payload["html"]
        else:
            # Raw HTML (likely the full page). BeautifulSoup handles both.
            html = body_text

        if not html.strip():
            raise FunPayLotError("offerEdit returned an empty body")

        bs = BeautifulSoup(html, "html.parser")
        # Scope to the offer-editor form if we got the full page back. When
        # FunPay returns just the form snippet (XHR path) the whole document
        # *is* the form, so `form_root = bs` works for the fallback.
        form_root = None
        for form in bs.find_all("form"):
            action = (form.get("action") or "").lower()
            if "offersave" in action:
                form_root = form
                break
        if form_root is None:
            form_root = bs.find("form", {"class": lambda c: bool(c) and "offer" in c.lower()})
        if form_root is None:
            # Fallback: pick the form that contains fields[summary] inputs.
            for form in bs.find_all("form"):
                if form.find("input", {"name": "fields[summary][ru]"}) or form.find(
                    "textarea", {"name": "fields[summary][ru]"}
                ):
                    form_root = form
                    break
        if form_root is None:
            form_root = bs

        fields: dict[str, str] = {"active": "", "deactivate_after_sale": ""}
        for inp in form_root.find_all("input"):
            name = inp.get("name")
            if not name or name in {"active", "deactivate_after_sale"}:
                continue
            fields[name] = inp.get("value") or ""
        for ta in form_root.find_all("textarea"):
            name = ta.get("name")
            if name:
                fields[name] = ta.text or ""
        for sel in form_root.find_all("select"):
            name = sel.get("name")
            if not name:
                continue
            selected = sel.find("option", selected=True)
            fields[name] = selected["value"] if selected and selected.has_attr("value") else ""
        for cb in form_root.find_all("input", {"type": "checkbox"}, checked=True):
            name = cb.get("name")
            if name:
                fields[name] = "on"

        # -- 2. override with our values ----
        # offer_id=0 → tells offerSave this is a *new* lot. node_id must match
        # the subcategory the form was pulled from.
        fields.setdefault("offer_id", "0")
        fields["node_id"] = str(self.fortnite_subcategory_id)
        fields["fields[summary][ru]"] = title
        fields["fields[summary][en]"] = title
        fields["fields[desc][ru]"] = description
        fields["fields[desc][en]"] = description
        fields["price"] = f"{price:.2f}"
        fields["currency"] = currency.upper()
        fields["active"] = "on"
        fields["deactivate_after_sale"] = "on"
        fields["location"] = "trade"
        # Keep csrf_token from the form if present (it's per-session and has
        # to match what FunPay expects). Only fall back to the stored token.
        if not fields.get("csrf_token") and self._account.csrf_token:
            fields["csrf_token"] = self._account.csrf_token
        for idx, fid in enumerate(image_ids):
            fields[f"fields[images][{idx}]"] = str(fid)

        if extra_fields:
            fields.update(extra_fields)

        logger.debug(
            "FunPay offerSave fields for node %s: %s",
            self.fortnite_subcategory_id,
            list(fields.keys()),
        )

        save_headers = {
            "accept": "*/*",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "x-requested-with": "XMLHttpRequest",
        }
        resp = await asyncio.to_thread(
            self._account.method, "post", "lots/offerSave", save_headers, fields, False, True
        )
        data = resp.json()
        if data.get("error"):
            raise FunPayLotError(f"FunPay rejected new lot: {data.get('error')}")
        new_id = data.get("offer") or data.get("offer_id") or data.get("id") or data.get("url", "").split("id=")[-1]
        if not new_id:
            raise FunPayLotError(f"No offer id in response: {data!r}")
        try:
            return int(new_id)
        except (TypeError, ValueError) as exc:
            raise FunPayLotError(f"Unexpected offer id {new_id!r}: {exc}") from exc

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
