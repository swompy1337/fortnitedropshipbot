"""Async SQLAlchemy session + ORM models for storing tracked lots."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, Text, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Lot(Base):
    """One Fortnite account currently being dropshipped."""

    __tablename__ = "lots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lolz_item_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    lolz_url: Mapped[str] = mapped_column(String(512))
    funpay_lot_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text)
    price: Mapped[float] = mapped_column(default=0.0)
    lolz_price: Mapped[float] = mapped_column(default=0.0)
    currency: Mapped[str] = mapped_column(String(8), default="RUB")

    # Snapshot of cosmetics counts.
    skins: Mapped[int] = mapped_column(default=0)
    pickaxes: Mapped[int] = mapped_column(default=0)
    emotes: Mapped[int] = mapped_column(default=0)
    gliders: Mapped[int] = mapped_column(default=0)
    level: Mapped[int] = mapped_column(default=0)
    vbucks: Mapped[int] = mapped_column(default=0)
    region: Mapped[str] = mapped_column(String(32), default="")

    # Email change availability (EMAIL CHANGE AVAILABLE / UNAVAILABLE).
    email_status: Mapped[str] = mapped_column(String(64), default="UNKNOWN")
    cooldown: Mapped[str] = mapped_column(String(64), default="")

    rare_items: Mapped[list[str]] = mapped_column(JSON, default=list)
    raw_checker: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    status: Mapped[str] = mapped_column(String(32), default="active", index=True)
    error_count: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class ProcessedOrder(Base):
    """Tracks orders we've already handled so we don't double-fulfill on restart."""

    __tablename__ = "processed_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    funpay_order_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    funpay_lot_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lolz_item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[str] = mapped_column(String(32), default="awaiting_confirmation")
    chat_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    buyer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class Database:
    """Thin wrapper around :class:`AsyncEngine` providing a session context."""

    def __init__(self, url: str) -> None:
        self._url = url
        if url.startswith("sqlite"):
            # Make sure the parent directory exists for file-backed SQLite.
            db_path = url.split("///", 1)[-1]
            if db_path and db_path != ":memory:":
                Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        self.engine = create_async_engine(url, future=True)
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def init(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            yield session

    async def all_active_lots(self) -> list[Lot]:
        async with self.session() as s:
            res = await s.execute(select(Lot).where(Lot.status == "active"))
            return list(res.scalars().all())
