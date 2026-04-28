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

        FunPay's offer-create API takes the same fields as ``offerSave`` but
        without ``offer_id``. We use ``Account.method`` to call ``lots/offerSave``
        directly and parse the new offer id out of the response.
        """
        await self.init()

        fields: dict[str, str] = {
            "node_id": str(self.fortnite_subcategory_id),
            "fields[summary][ru]": title,
            "fields[summary][en]": title,
            "fields[desc][ru]": description,
            "fields[desc][en]": description,
            "price": f"{price:.2f}",
            "currency": currency.upper(),
            "active": "on",
            "deactivate_after_sale": "on",
            "csrf_token": self._account.csrf_token or "",
            "location": "trade",
        }
        for idx, fid in enumerate(image_ids):
            fields[f"fields[images][{idx}]"] = str(fid)

        if extra_fields:
            fields.update(extra_fields)

        headers = {
            "accept": "*/*",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "x-requested-with": "XMLHttpRequest",
        }
        resp = await asyncio.to_thread(
            self._account.method, "post", "lots/offerSave", headers, fields, False, True
        )
        data = resp.json()
        if data.get("error"):
            raise FunPayLotError(f"FunPay rejected new lot: {data.get('error')}")
        new_id = data.get("offer") or data.get("offer_id") or data.get("id")
        if not new_id:
            raise FunPayLotError(f"No offer id in response: {data!r}")
        return int(new_id)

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
