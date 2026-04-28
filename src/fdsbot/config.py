"""Configuration loader.

Reads `config.yaml` from the working directory (override with ``FDSBOT_CONFIG``)
and validates it with pydantic.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field


class TelegramConfig(BaseModel):
    token: str
    admins: list[int] = Field(default_factory=list)


class LolzConfig(BaseModel):
    token: str
    secret_answer: str
    proxy: str | None = None


class FunPayConfig(BaseModel):
    golden_key: str
    user_agent: str | None = None
    fortnite_subcategory_id: int = 248
    fortnite_category_id: int = 156
    proxy: dict[str, str] | None = None
    # Extra offerSave fields to force-override (platform, server_id, etc.).
    # Use raw FunPay field names as keys. Leave empty to accept defaults.
    lot_fields: dict[str, str] = Field(default_factory=dict)


class DatabaseConfig(BaseModel):
    url: str = "sqlite+aiosqlite:///./data/fdsbot.sqlite3"


class Settings(BaseModel):
    price_markup: float = 1.20
    currency: str = "RUB"
    revalidate_interval_seconds: int = 300
    max_validation_errors: int = 3
    refresh_interval_seconds: int = 10800
    max_image_bytes: int = 2_000_000
    max_image_dimension: int = 4000
    confirm_phrase: str = "ошибок нет"
    cancel_phrase: str = "я ошибся"
    refund_on_cancel: bool = True


class Templates(BaseModel):
    title: str = "Fortnite | {RARE_LINE} | {SKINS} скинов | {EMAIL_STATUS}"
    description: str = (
        "🎮 Fortnite аккаунт\n\n"
        "📊 Статистика:\n"
        "• Скины: {SKINS}\n"
        "• Кирки: {PICKAXES}\n"
        "• Эмоции: {EMOTES}\n"
        "• Дельтапланы: {GLIDERS}\n"
        "• Уровень: {LEVEL}\n"
        "• V-Bucks: {VBUCKS}\n"
        "• Регион: {REGION}\n\n"
        "💎 Топ-предметы:\n{RARE_LIST}\n\n"
        "📧 Почта: {EMAIL_STATUS}\n"
        "⏳ Отлежка: {COOLDOWN}\n\n"
        "⚠️ После покупки вы получите данные от аккаунта и почты в чате FunPay.\n"
        "⚠️ Гарантия — стандартные 24 часа."
    )
    # FunPay requires both Russian AND English locales. Send Russian-language
    # text in the [en] fields and FunPay rejects the lot with "некорректное
    # английское описание".
    title_en: str = "Fortnite | {RARE_LINE_EN} | {SKINS} skins | {EMAIL_STATUS_EN}"
    description_en: str = (
        "🎮 Fortnite account\n\n"
        "📊 Statistics:\n"
        "• Skins: {SKINS}\n"
        "• Pickaxes: {PICKAXES}\n"
        "• Emotes: {EMOTES}\n"
        "• Gliders: {GLIDERS}\n"
        "• Level: {LEVEL}\n"
        "• V-Bucks: {VBUCKS}\n"
        "• Region: {REGION}\n\n"
        "💎 Top items:\n{RARE_LIST_EN}\n\n"
        "📧 Email: {EMAIL_STATUS_EN}\n"
        "⏳ Cooldown: {COOLDOWN}\n\n"
        "⚠️ After purchase you will receive the account and email "
        "credentials in the FunPay chat.\n"
        "⚠️ Standard 24-hour warranty."
    )


class Config(BaseModel):
    telegram: TelegramConfig
    lolz: LolzConfig
    funpay: FunPayConfig
    database: DatabaseConfig = DatabaseConfig()
    settings: Settings = Settings()
    templates: Templates = Templates()


def _config_path() -> Path:
    return Path(os.environ.get("FDSBOT_CONFIG", "config.yaml"))


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Load and validate the YAML config file."""
    p = Path(path) if path else _config_path()
    if not p.exists():
        raise FileNotFoundError(
            f"Config file '{p}' not found. Copy config.example.yaml → config.yaml first."
        )
    raw: dict[str, Any] = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return Config.model_validate(raw)
