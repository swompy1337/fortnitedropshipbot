"""Background loop that re-validates every active lot.

For each ``active`` row in the DB we ask Lolz "is this account still alive?".
The answer can be:

* alive → reset ``error_count``, leave the lot alone;
* dead (cooldown reset / email invalid / item removed / etc.) → delete from
  FunPay and mark ``status='dead'``;
* transient error (network / market maintenance) → don't bump the counter;
* anything else → ``error_count += 1``. After ``max_validation_errors``
  consecutive non-transient failures the lot is treated as dead.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from ..config import Config
from ..db import Database, Lot
from ..funpay.client import FunPayClient
from ..lolz.client import LolzClient, LolzTransientError

logger = logging.getLogger(__name__)


class ValidatorService:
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
        interval = self.config.settings.revalidate_interval_seconds
        while True:
            try:
                await self.run_once()
            except Exception as exc:  # noqa: BLE001
                logger.exception("Validator iteration failed: %s", exc)
            await asyncio.sleep(interval)

    async def run_once(self) -> None:
        lots = await self.db.all_active_lots()
        if not lots:
            return
        logger.info("Validating %d active lots…", len(lots))
        for lot in lots:
            await self._validate(lot)

    async def _validate(self, lot: Lot) -> None:
        try:
            alive, reason = await self.lolz.check_alive(lot.lolz_item_id)
        except LolzTransientError as exc:
            logger.info("Transient error on lot %s, leaving error_count alone: %s", lot.id, exc)
            return
        except Exception as exc:  # noqa: BLE001
            await self._bump_error(lot, str(exc))
            return

        if alive:
            await self._reset_error(lot)
            return

        # Hard-dead — mark and remove from FunPay.
        await self._mark_dead(lot, reason or "unknown")

    async def _reset_error(self, lot: Lot) -> None:
        if lot.error_count == 0:
            return
        async with self.db.session() as s:
            db_lot = await s.get(Lot, lot.id)
            if db_lot is None:
                return
            db_lot.error_count = 0
            db_lot.last_error = None
            db_lot.updated_at = datetime.utcnow()
            await s.commit()

    async def _bump_error(self, lot: Lot, reason: str) -> None:
        async with self.db.session() as s:
            db_lot = await s.get(Lot, lot.id)
            if db_lot is None:
                return
            db_lot.error_count += 1
            db_lot.last_error = reason
            db_lot.updated_at = datetime.utcnow()
            await s.commit()
            error_count = db_lot.error_count

        if error_count >= self.config.settings.max_validation_errors:
            await self._mark_dead(lot, f">={error_count} consecutive errors: {reason}")

    async def _mark_dead(self, lot: Lot, reason: str) -> None:
        logger.warning("Lot %s (lolz %s) is dead: %s", lot.id, lot.lolz_item_id, reason)
        if lot.funpay_lot_id:
            try:
                await self.funpay.delete_lot(lot.funpay_lot_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to delete FunPay lot %s: %s", lot.funpay_lot_id, exc)

        async with self.db.session() as s:
            db_lot = await s.get(Lot, lot.id)
            if db_lot is None:
                return
            db_lot.status = "dead"
            db_lot.last_error = reason
            db_lot.updated_at = datetime.utcnow()
            await s.commit()
