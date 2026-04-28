"""Background loop that bumps Fortnite lots back to the top of the FunPay listing."""

from __future__ import annotations

import asyncio
import logging

from ..config import Config
from ..funpay.client import FunPayClient

logger = logging.getLogger(__name__)


class RefreshService:
    def __init__(self, config: Config, funpay: FunPayClient) -> None:
        self.config = config
        self.funpay = funpay

    async def run_forever(self) -> None:
        interval = self.config.settings.refresh_interval_seconds
        while True:
            try:
                await self.funpay.raise_lots()
                logger.info("raise_lots tick")
            except Exception as exc:  # noqa: BLE001
                logger.warning("raise_lots failed: %s", exc)
            await asyncio.sleep(interval)
