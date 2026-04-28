"""End-to-end flow for creating a FunPay lot from a Lolz URL.

Steps (matches the user's spec):

1. Parse Lolz URL → fetch item via :class:`LolzClient`.
2. Build title/description with rare-skin detection.
3. Download all checker screenshots, compress them under FunPay's 2 MB limit,
   upload them via ``/file/addOfferImage`` and collect ``image_ids``.
4. Create the FunPay lot with marked-up price + uploaded images.
5. Persist the lot in our DB so the validator/sales loops can track it.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select

from ..config import Config
from ..db import Database, Lot
from ..funpay.client import FunPayClient
from ..funpay.images import compress_image, upload_offer_image
from ..funpay.lot_builder import build_lot
from ..lolz.client import LolzClient, LolzItem, parse_item_id
from .pricing import apply_markup

logger = logging.getLogger(__name__)


class LotCreator:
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

    async def create_from_url(self, url: str) -> Lot:
        item_id = parse_item_id(url)

        async with self.db.session() as session:
            existing = (
                await session.execute(select(Lot).where(Lot.lolz_item_id == item_id))
            ).scalar_one_or_none()
            if existing and existing.status == "active":
                raise LotAlreadyExistsError(f"Lot {item_id} already tracked (#{existing.id})")

        item = await self.lolz.get_item(item_id)
        built = build_lot(item, self.config.templates)
        price = apply_markup(item.price, self.config.settings.price_markup)

        image_ids = await self._upload_images(item)
        funpay_lot_id = await self.funpay.create_lot(
            title=built.title,
            description=built.description,
            title_en=built.title_en,
            description_en=built.description_en,
            price=price,
            currency=self.config.settings.currency,
            image_ids=image_ids,
            platform=item.platform,
            skin_count=item.skins,
        )

        async with self.db.session() as session:
            lot = Lot(
                lolz_item_id=item_id,
                lolz_url=item.url,
                funpay_lot_id=funpay_lot_id,
                title=built.title,
                description=built.description,
                price=price,
                lolz_price=item.price,
                currency=self.config.settings.currency,
                skins=item.skins,
                pickaxes=item.pickaxes,
                emotes=item.emotes,
                gliders=item.gliders,
                level=item.level,
                vbucks=item.vbucks,
                region=item.region,
                email_status=item.email_status_label,
                cooldown=item.cooldown,
                rare_items=[t.name for t in built.rare_items],
                raw_checker=item.raw,
                status="active",
                error_count=0,
            )
            session.add(lot)
            await session.commit()
            await session.refresh(lot)

        logger.info(
            "Created FunPay lot %s for Lolz %s (price=%s %s, images=%d, rares=%s)",
            funpay_lot_id,
            item_id,
            price,
            self.config.settings.currency,
            len(image_ids),
            [t.name for t in built.rare_items],
        )
        return lot

    async def _upload_images(self, item: LolzItem) -> list[int]:
        # Checker screenshots are fetched as base64 via
        # GET /:item_id/image?type={skins|pickaxes|dances|gliders}.
        raw_images = await self.lolz.get_screenshots(item.item_id)
        if not raw_images:
            return []

        async def _process(raw: bytes, idx: int) -> int | None:
            try:
                compressed = compress_image(
                    raw,
                    max_dimension=self.config.settings.max_image_dimension,
                    max_bytes=self.config.settings.max_image_bytes,
                )
                # FunPayAPI is sync — push the upload to the thread pool.
                return await asyncio.to_thread(
                    upload_offer_image, self.funpay.account, compressed.data
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Skipping screenshot #%d for %s: %s", idx, item.item_id, exc)
                return None

        results = await asyncio.gather(*(_process(img, i) for i, img in enumerate(raw_images)))
        return [r for r in results if r is not None]


class LotAlreadyExistsError(RuntimeError):
    pass
