"""Application entrypoint — wires every service together and starts them."""

from __future__ import annotations

import asyncio
import logging

from .config import load_config
from .db import Database
from .funpay.client import FunPayClient
from .logging_setup import setup_logging
from .lolz.client import LolzClient
from .services.lot_creator import LotCreator
from .services.refresh import RefreshService
from .services.sales import SalesService
from .services.validator import ValidatorService
from .tg.bot import build_dispatcher

logger = logging.getLogger(__name__)


async def run() -> None:
    config = load_config()
    setup_logging()

    db = Database(config.database.url)
    await db.init()

    lolz = LolzClient(
        token=config.lolz.token,
        secret_answer=config.lolz.secret_answer,
        proxy=config.lolz.proxy,
    )
    funpay = FunPayClient(
        golden_key=config.funpay.golden_key,
        user_agent=config.funpay.user_agent,
        proxy=config.funpay.proxy,
        fortnite_subcategory_id=config.funpay.fortnite_subcategory_id,
        fortnite_category_id=config.funpay.fortnite_category_id,
        lot_fields=config.funpay.lot_fields,
    )
    await funpay.init()

    creator = LotCreator(config, db, lolz, funpay)
    validator = ValidatorService(config, db, lolz, funpay)
    refresher = RefreshService(config, funpay)
    sales = SalesService(config, db, lolz, funpay)

    bot, dp = build_dispatcher(config, db, creator, sales)

    logger.info("Starting fdsbot…")
    await asyncio.gather(
        dp.start_polling(bot),
        validator.run_forever(),
        refresher.run_forever(),
        sales.run_forever(),
    )


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
