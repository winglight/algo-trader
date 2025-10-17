"""Tests for NotificationSettingsRepository and NotificationSettingsManager."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.database import AsyncEngine, DatabaseSettings, create_async_engine, create_session_factory


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"

from src.server.notification_settings import (
    NotificationSettingsManager,
    NotificationSettingsRepository,
)


CREATE_CONFIG_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS config ("
    "config_key TEXT PRIMARY KEY,"
    "config_value TEXT NOT NULL,"
    "description TEXT)"
)


async def _create_repository() -> tuple[NotificationSettingsRepository, AsyncEngine]:
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)
    repository = NotificationSettingsRepository(session_factory)
    await repository.execute(CREATE_CONFIG_TABLE_SQL)
    return repository, engine


@pytest.mark.anyio("asyncio")
async def test_get_settings_initializes_defaults(tmp_path: Path) -> None:
    repository, engine = await _create_repository()
    try:
        manager = NotificationSettingsManager(
            repository=repository,
            settings_path=tmp_path / "notification_settings.json",
        )

        settings = await manager.get_settings()

        assert settings.modules["default"].telegram is True
        assert settings.modules["order_filled"].telegram is True

        row = await repository.fetch_one(
            "SELECT config_value FROM config WHERE config_key = ?",
            (repository.CONFIG_KEY,),
        )
        assert row is not None

        stored = json.loads(row["config_value"])
        assert stored["modules"]["default"]["telegram"] is True
        assert stored["modules"]["order_filled"]["telegram"] is True
    finally:
        await engine.dispose()


@pytest.mark.anyio("asyncio")
async def test_update_settings_persists_changes(tmp_path: Path) -> None:
    repository, engine = await _create_repository()
    storage_path = tmp_path / "notification_settings.json"
    try:
        manager = NotificationSettingsManager(repository=repository, settings_path=storage_path)
        settings = await manager.get_settings()
        settings.telegram_enabled = True
        settings.telegram_bot_token = "updated-token"
        settings.telegram_chat_id = "chat-123"
        settings.modules["default"].email = True

        await manager.update_settings(settings)

        manager_reload = NotificationSettingsManager(repository=repository, settings_path=storage_path)
        reloaded = await manager_reload.get_settings()
        assert reloaded.telegram_enabled is True
        assert reloaded.telegram_bot_token == "updated-token"
        assert reloaded.modules["default"].email is True

        row = await repository.fetch_one(
            "SELECT config_value FROM config WHERE config_key = ?",
            (repository.CONFIG_KEY,),
        )
        assert row is not None

        stored = json.loads(row["config_value"])
        assert stored["telegram"]["enabled"] is True
        assert stored["telegram"]["botToken"] == "updated-token"
        assert stored["modules"]["default"]["email"] is True
    finally:
        await engine.dispose()


@pytest.mark.anyio("asyncio")
async def test_legacy_json_migrated_to_database(tmp_path: Path) -> None:
    repository, engine = await _create_repository()
    legacy_path = tmp_path / "legacy_notification_settings.json"
    legacy_payload = {
        "telegram": {"enabled": True, "botToken": "legacy-token", "chatId": "chat-legacy"},
        "email": {"enabled": True, "address": "legacy@example.com"},
        "modules": {
            "default": {"chrome": True, "telegram": False, "email": True},
            "order_filled": {"chrome": True, "telegram": True, "email": False},
        },
        "reminder": {
            "startTime": "09:00",
            "endTime": "11:00",
            "browser": False,
            "telegram": True,
        },
        "moduleDefinitions": {"default": "General", "order_filled": "Filled"},
    }
    legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    try:
        manager = NotificationSettingsManager(repository=repository, settings_path=legacy_path)
        settings = await manager.get_settings()

        assert settings.telegram_enabled is True
        assert settings.telegram_bot_token == "legacy-token"
        assert settings.modules["default"].email is True

        row = await repository.fetch_one(
            "SELECT config_value FROM config WHERE config_key = ?",
            (repository.CONFIG_KEY,),
        )
        assert row is not None

        stored = json.loads(row["config_value"])
        assert stored["telegram"]["enabled"] is True
        assert stored["telegram"]["botToken"] == "legacy-token"
        assert stored["modules"]["default"]["email"] is True

        legacy_path.unlink()

        reloaded_manager = NotificationSettingsManager(repository=repository, settings_path=legacy_path)
        reloaded_settings = await reloaded_manager.get_settings()

        assert reloaded_settings.telegram_bot_token == "legacy-token"
        assert reloaded_settings.modules["default"].email is True
    finally:
        await engine.dispose()
