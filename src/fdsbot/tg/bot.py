"""Telegram-side admin interface (aiogram v3)."""

from __future__ import annotations

import logging
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy import select

from ..config import Config
from ..db import Database, Lot
from ..lolz.client import parse_item_id
from ..services.lot_creator import LotAlreadyExistsError, LotCreator
from ..services.sales import SalesService

logger = logging.getLogger(__name__)


def build_dispatcher(
    config: Config,
    db: Database,
    creator: LotCreator,
    sales: SalesService,
) -> tuple[Bot, Dispatcher]:
    bot = Bot(token=config.telegram.token)
    dp = Dispatcher()

    admins = set(config.telegram.admins)

    def is_admin(message: Message) -> bool:
        return message.from_user is not None and message.from_user.id in admins

    @dp.message(Command("start"))
    async def cmd_start(message: Message) -> None:
        if not is_admin(message):
            await message.answer("Доступ запрещён.")
            return
        await message.answer(
            "Fortnite Dropship Bot\n\n"
            "Команды:\n"
            "  /add &lt;ссылка-на-Lolz&gt; — выставить лот на FunPay\n"
            "  /list — активные лоты\n"
            "  /remove &lt;id&gt; — снять лот\n"
            "  /deliver &lt;funpay_order_id&gt; — заново обработать пропущенный заказ\n"
            "  /stats — сводка\n",
            parse_mode="HTML",
        )

    @dp.message(Command("add"))
    async def cmd_add(message: Message) -> None:
        if not is_admin(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2:
            await message.answer("Использование: /add <ссылка на лот lzt.market>")
            return
        url = parts[1].strip()
        try:
            parse_item_id(url)
        except ValueError as exc:
            await message.answer(f"Не похоже на ссылку Lolz: {exc}")
            return
        await message.answer("Парсю и выставляю лот, это займёт минуту…")
        try:
            lot = await creator.create_from_url(url)
        except LotAlreadyExistsError as exc:
            await message.answer(f"Уже отслеживается: {exc}")
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to create lot for %s", url)
            await message.answer(f"Не удалось выставить лот: <code>{escape(str(exc))}</code>", parse_mode="HTML")
            return

        await message.answer(
            f"✓ Лот #{lot.id} создан\n"
            f"FunPay: {lot.funpay_lot_id}\n"
            f"Цена: {lot.price} {lot.currency} (Lolz: {lot.lolz_price})\n"
            f"Скины: {lot.skins} · кирки: {lot.pickaxes} · эмоции: {lot.emotes} · дельтапланы: {lot.gliders}\n"
            f"Топ: {', '.join(lot.rare_items) if lot.rare_items else '—'}"
        )

    @dp.message(Command("list"))
    async def cmd_list(message: Message) -> None:
        if not is_admin(message):
            return
        async with db.session() as session:
            rows = (
                await session.execute(
                    select(Lot).where(Lot.status == "active").order_by(Lot.created_at.desc()).limit(30)
                )
            ).scalars().all()
        if not rows:
            await message.answer("Пока нет активных лотов.")
            return
        chunks = [
            f"#{r.id} · FP{r.funpay_lot_id} · {r.price} {r.currency} · {r.title[:40]}"
            for r in rows
        ]
        await message.answer("\n".join(chunks))

    @dp.message(Command("remove"))
    async def cmd_remove(message: Message) -> None:
        if not is_admin(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip().isdigit():
            await message.answer("Использование: /remove <id>")
            return
        target = int(parts[1].strip())
        async with db.session() as session:
            lot = await session.get(Lot, target)
            if lot is None:
                await message.answer("Не нашёл лот в БД.")
                return
            funpay_id = lot.funpay_lot_id
            lot.status = "manual_removed"
            await session.commit()
        if funpay_id:
            try:
                await creator.funpay.delete_lot(funpay_id)
            except Exception as exc:  # noqa: BLE001
                await message.answer(f"Снял из БД, но FunPay вернул ошибку: <code>{escape(str(exc))}</code>", parse_mode="HTML")
                return
        await message.answer(f"Лот #{target} снят.")

    @dp.message(Command("deliver"))
    async def cmd_deliver(message: Message) -> None:
        """Manually trigger the buy-then-deliver flow for a FunPay order.

        Used to recover orders that the live event listener missed
        (bot was offline, matcher failed, etc).
        """
        if not is_admin(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2:
            await message.answer("Использование: /deliver <funpay_order_id>")
            return
        order_id = parts[1].strip().lstrip("#")
        await message.answer(f"Беру заказ {order_id} в обработку…")
        try:
            order = await sales.funpay.get_order(order_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("get_order(%s) failed", order_id)
            await message.answer(
                f"Не удалось получить заказ: <code>{escape(str(exc))}</code>",
                parse_mode="HTML",
            )
            return
        try:
            ok = await sales.process_order(order)
        except Exception as exc:  # noqa: BLE001
            logger.exception("process_order(%s) failed", order_id)
            await message.answer(
                f"Ошибка обработки: <code>{escape(str(exc))}</code>",
                parse_mode="HTML",
            )
            return
        if ok:
            await message.answer(
                f"Заказ {order_id} обработан — покупателю отправлен запрос подтверждения."
            )
        else:
            await message.answer(
                f"Заказ {order_id} уже обрабатывался ранее, либо не нашёл связанный лот в БД. "
                f"Проверьте логи (`Could not match order`)."
            )

    @dp.message(Command("stats"))
    async def cmd_stats(message: Message) -> None:
        if not is_admin(message):
            return
        async with db.session() as session:
            active = (await session.execute(select(Lot).where(Lot.status == "active"))).scalars().all()
            sold = (await session.execute(select(Lot).where(Lot.status == "sold"))).scalars().all()
            dead = (await session.execute(select(Lot).where(Lot.status == "dead"))).scalars().all()
        await message.answer(
            f"Активных: {len(active)}\nПродано: {len(sold)}\nУбито валидатором: {len(dead)}"
        )

    @dp.message(F.text)
    async def fallback(message: Message) -> None:
        if not is_admin(message):
            return
        await message.answer("Не понял. Используй /start чтобы увидеть список команд.")

    return bot, dp
