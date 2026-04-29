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


def _normalize(text: str | None) -> str:
    """Casefold + collapse whitespace for fuzzy title/description compare."""
    if not text:
        return ""
    return " ".join(text.casefold().split())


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
                event_type = getattr(event, "type", None)
                logger.debug("FunPay event received: %s", event_type)
                if event_type is enums.EventTypes.NEW_ORDER:
                    await self._on_new_order(event)
                elif event_type is enums.EventTypes.NEW_MESSAGE:
                    await self._on_new_message(event)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Sales handler failed for event %r: %s", event, exc)

    # -- handlers --

    async def _on_new_order(self, event) -> None:
        await self.process_order(event.order)

    async def process_order(self, order) -> bool:
        """Run the new-order flow for ``order`` (OrderShortcut or Order).

        Returns ``True`` if the order was newly tracked, ``False`` if it
        was already known or could not be matched. Used both by the live
        event listener and by the manual ``/deliver`` admin command for
        recovering missed events.
        """
        order_id = str(order.id)

        async with self.db.session() as session:
            existing = (
                await session.execute(
                    select(ProcessedOrder).where(ProcessedOrder.funpay_order_id == order_id)
                )
            ).scalar_one_or_none()
            if existing:
                return False  # already processed (e.g. after restart)

            lot = await self._lot_for_order(session, order)
            if lot is None:
                logger.info("Order %s does not match any tracked lot, ignoring.", order_id)
                return False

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
        return True

    async def _on_new_message(self, event) -> None:
        msg = event.message
        own_id = self.funpay.account.id
        author_id = getattr(msg, "author_id", None)
        chat_id = getattr(msg, "chat_id", None)
        raw_text = getattr(msg, "text", "") or ""
        by_bot = getattr(msg, "by_bot", False)

        if author_id == own_id or by_bot:
            logger.debug(
                "Ignoring own/by-bot message in chat=%s author=%s",
                chat_id, author_id,
            )
            return

        text = " ".join(raw_text.lower().split())
        confirm = " ".join(self.config.settings.confirm_phrase.lower().split())
        cancel = " ".join(self.config.settings.cancel_phrase.lower().split())
        logger.info(
            "Buyer message in chat=%s author=%s text=%r (looking for confirm=%r / cancel=%r)",
            chat_id, author_id, raw_text, confirm, cancel,
        )

        # FunPay's chat HTML often inlines the speaker's nickname and a
        # timestamp before the actual message body, so a strict equality
        # check fails on text like "Viper0ll 15:55:12 ошибок нет". Match
        # by substring — but check ``cancel`` first so a message that
        # somehow contains both still cancels (safer for the buyer).
        matched: str | None = None
        if cancel and cancel in text:
            matched = cancel
        elif confirm and confirm in text:
            matched = confirm
        if matched is None:
            return

        async with self.db.session() as session:
            order = (
                await session.execute(
                    select(ProcessedOrder)
                    .where(ProcessedOrder.chat_id == chat_id)
                    .where(ProcessedOrder.state == "awaiting_confirmation")
                    .order_by(ProcessedOrder.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if order is None:
                logger.warning(
                    "Got confirmation phrase from chat=%s but no awaiting "
                    "ProcessedOrder for that chat; ignoring.", chat_id,
                )
                return

            if matched == cancel:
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
        """Match a FunPay order back to a tracked Lot.

        ``OrderShortcut`` does not expose the lot id, only ``description``
        (the lot summary the buyer saw) and ``subcategory_name``. Try
        several strategies in order of strictness:

        1. Exact title match.
        2. Prefix / containment match (FunPay sometimes truncates the
           summary in the orders feed).
        3. Token-overlap ranking on ``status='active'`` lots.
        4. If a single active lot remains, use it (typical case — each
           Fortnite account is a one-off, and ``deactivate_after_sale=on``
           means the just-sold lot is the only one that recently moved).
        """
        desc_raw = (getattr(order, "description", "") or "").strip()

        if desc_raw:
            row = (
                await session.execute(select(Lot).where(Lot.title == desc_raw))
            ).scalar_one_or_none()
            if row:
                return row

        # Try the full Order object — it has cleaner short_description.
        try:
            full_order = await self.funpay.get_order(str(order.id))
        except Exception as exc:  # noqa: BLE001
            logger.debug("get_order(%s) failed: %s", order.id, exc)
            full_order = None
        candidates: list[str] = []
        for source in (desc_raw, getattr(full_order, "short_description", None),
                       getattr(full_order, "title", None),
                       getattr(full_order, "full_description", None)):
            if source:
                candidates.append(source.strip())

        active_lots = (
            await session.execute(select(Lot).where(Lot.status == "active"))
        ).scalars().all()

        # Prefix/containment.
        for cand in candidates:
            cand_norm = _normalize(cand)
            for lot in active_lots:
                title_norm = _normalize(lot.title)
                if cand_norm == title_norm:
                    return lot
                if cand_norm and title_norm and (
                    cand_norm.startswith(title_norm)
                    or title_norm.startswith(cand_norm)
                    or cand_norm in title_norm
                    or title_norm in cand_norm
                ):
                    return lot

        # Token-overlap ranking.
        if candidates:
            best: tuple[int, Lot] | None = None
            cand_tokens = set()
            for cand in candidates:
                cand_tokens.update(_normalize(cand).split())
            for lot in active_lots:
                shared = len(set(_normalize(lot.title).split()) & cand_tokens)
                if shared and (best is None or shared > best[0]):
                    best = (shared, lot)
            if best:
                logger.info(
                    "Matched order %s to lot %s by token overlap (%d shared).",
                    getattr(order, "id", "?"), best[1].funpay_lot_id, best[0],
                )
                return best[1]

        # Last resort: single active lot.
        if len(active_lots) == 1:
            logger.info(
                "Matched order %s to the only active lot %s by elimination.",
                getattr(order, "id", "?"), active_lots[0].funpay_lot_id,
            )
            return active_lots[0]

        logger.warning(
            "Could not match order %s (description=%r, candidates=%r) against %d active lots.",
            getattr(order, "id", "?"), desc_raw, candidates, len(active_lots),
        )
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
