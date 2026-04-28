"""Listen to FunPay events and orchestrate the buy-then-deliver workflow.

Flow:

1. ``NEW_ORDER`` event fires → look up which Lolz item it corresponds to.
2. Send the buyer the verification message and store ``ProcessedOrder`` with
   ``state='awaiting_confirmation'``.
3. ``NEW_MESSAGE`` event from that buyer → if it matches the configured
   ``confirm_phrase`` we move to ``state='buying'``, fast-buy on Lolz, fetch
   credentials, and DM them to the buyer. If it matches ``cancel_phrase`` we
   refund (when enabled).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from sqlalchemy import select

from ..config import Config
from ..db import Database, Lot, ProcessedOrder
from ..funpay.client import FunPayClient
from ..lolz.client import LolzClient, LolzPurchaseError

logger = logging.getLogger(__name__)


class SalesService:
    def __init__(
        self,
        config: Config,
        db: Database,
        lolz: LolzClient,
        funpay: FunPayClient,
    ) -> None:
        self.config = config
        self.db = db
        self.lolz = lolz
        self.funpay = funpay

    async def run_forever(self) -> None:
        try:
            from FunPayAPI import enums  # local import to keep import-time light
        except Exception as exc:  # noqa: BLE001
            logger.error("Could not import FunPayAPI.enums: %s", exc)
            return

        async for event in self.funpay.listen_events():
            try:
                if event.type is enums.EventTypes.NEW_ORDER:
                    await self._on_new_order(event)
                elif event.type is enums.EventTypes.NEW_MESSAGE:
                    await self._on_new_message(event)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Sales handler failed for event %r: %s", event, exc)

    # -- handlers --

    async def _on_new_order(self, event) -> None:
        order = event.order
        order_id = str(order.id)

        async with self.db.session() as session:
            existing = (
                await session.execute(
                    select(ProcessedOrder).where(ProcessedOrder.funpay_order_id == order_id)
                )
            ).scalar_one_or_none()
            if existing:
                return  # already processed (e.g. after restart)

            lot = await self._lot_for_order(session, order)
            if lot is None:
                logger.info("Order %s does not match any tracked lot, ignoring.", order_id)
                return

            chat = await asyncio.to_thread(
                self.funpay.account.get_chat_by_name, order.buyer_username, True
            )
            chat_id = getattr(chat, "id", None)

            record = ProcessedOrder(
                funpay_order_id=order_id,
                funpay_lot_id=lot.funpay_lot_id,
                lolz_item_id=lot.lolz_item_id,
                state="awaiting_confirmation",
                chat_id=chat_id,
                buyer=order.buyer_username,
            )
            session.add(record)
            await session.commit()

        if chat_id is not None:
            await self.funpay.send_message(
                chat_id,
                (
                    "Здравствуйте! Вы точно хотели купить именно этот аккаунт?\n"
                    f"Если ошиблись — напишите «{self.config.settings.cancel_phrase}», "
                    f"если всё верно — «{self.config.settings.confirm_phrase}» (точно как в кавычках)."
                ),
            )

    async def _on_new_message(self, event) -> None:
        msg = event.message
        if msg.author_id == self.funpay.account.id:
            return

        text = (msg.text or "").strip().lower()
        confirm = self.config.settings.confirm_phrase.lower()
        cancel = self.config.settings.cancel_phrase.lower()
        if text not in {confirm, cancel}:
            return

        async with self.db.session() as session:
            order = (
                await session.execute(
                    select(ProcessedOrder)
                    .where(ProcessedOrder.chat_id == msg.chat_id)
                    .where(ProcessedOrder.state == "awaiting_confirmation")
                    .order_by(ProcessedOrder.id.desc())
                )
            ).scalar_one_or_none()
            if order is None:
                return

            if text == cancel:
                order.state = "cancelled"
                order.updated_at = datetime.utcnow()
                await session.commit()
                if self.config.settings.refund_on_cancel:
                    try:
                        await self.funpay.refund(order.funpay_order_id)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Refund failed for %s: %s", order.funpay_order_id, exc)
                await self.funpay.send_message(
                    msg.chat_id, "Принял, оформляю возврат. Если возврат не пройдёт автоматически — свяжитесь с поддержкой FunPay."
                )
                return

            order.state = "buying"
            order.updated_at = datetime.utcnow()
            await session.commit()
            lolz_item_id = order.lolz_item_id
            funpay_order_id = order.funpay_order_id

        await self._fulfill(msg.chat_id, funpay_order_id, lolz_item_id)

    async def _fulfill(self, chat_id: int, funpay_order_id: str, lolz_item_id: int | None) -> None:
        if lolz_item_id is None:
            await self.funpay.send_message(
                chat_id, "Внутренняя ошибка: не нашёл связанный Lolz-лот. Связываюсь с продавцом."
            )
            return

        try:
            # Lolz fast-buy requires the current price. Refetch the lot so we
            # don't race with a seller-side price change.
            fresh = await self.lolz.get_item(lolz_item_id)
            login, password = await self.lolz.fast_buy_credentials(lolz_item_id, fresh.price)
        except LolzPurchaseError as exc:
            logger.error("Fast-buy failed for %s: %s", lolz_item_id, exc)
            await self.funpay.send_message(
                chat_id,
                "К сожалению, не удалось выкупить аккаунт. Оформляется возврат — приносим извинения.",
            )
            try:
                await self.funpay.refund(funpay_order_id)
            except Exception as refund_exc:  # noqa: BLE001
                logger.warning("Refund failed: %s", refund_exc)
            await self._update_state(funpay_order_id, "buy_failed")
            return

        await self.funpay.send_message(
            chat_id,
            (
                "Спасибо за покупку! Данные от аккаунта:\n\n"
                f"Логин: {login}\n"
                f"Пароль: {password}\n\n"
                "Сразу зайдите, смените пароль и закройте сессии в настройках."
            ),
        )
        await self._update_state(funpay_order_id, "delivered")

        # Mark the source DB lot as sold.
        async with self.db.session() as session:
            lot = (
                await session.execute(select(Lot).where(Lot.lolz_item_id == lolz_item_id))
            ).scalar_one_or_none()
            if lot:
                lot.status = "sold"
                lot.updated_at = datetime.utcnow()
                await session.commit()

    # -- helpers --

    async def _lot_for_order(self, session, order) -> Lot | None:
        # Match by FunPay lot id when available.
        lot_id = getattr(order, "lot_id", None) or getattr(order, "subcategory_id", None)
        if lot_id:
            row = (
                await session.execute(select(Lot).where(Lot.funpay_lot_id == int(lot_id)))
            ).scalar_one_or_none()
            if row:
                return row
        # Fallback: title match.
        desc = (order.description or "").strip()
        if desc:
            row = (
                await session.execute(select(Lot).where(Lot.title == desc))
            ).scalar_one_or_none()
            if row:
                return row
        return None

    async def _update_state(self, funpay_order_id: str, state: str) -> None:
        async with self.db.session() as session:
            row = (
                await session.execute(
                    select(ProcessedOrder).where(ProcessedOrder.funpay_order_id == funpay_order_id)
                )
            ).scalar_one_or_none()
            if row:
                row.state = state
                row.updated_at = datetime.utcnow()
                await session.commit()
