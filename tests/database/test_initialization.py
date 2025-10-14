from __future__ import annotations

import asyncio
from pathlib import Path

from src.database.engine import create_async_engine, create_session_factory
from src.database.initialization import (
    DatabaseBootstrapConfig,
    ensure_backup_directory,
    initialize_database,
    seed_database,
    seed_default_config,
)
from src.database.settings import DatabaseSettings
from src.database.migrations import MigrationConfig


def test_seed_database_executes_statements(tmp_path: Path):
    sql_file = tmp_path / "schema.sql"
    sql_file.write_text(
        """
        -- comment line
        CREATE TABLE example (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);
        INSERT INTO example (id, name) VALUES (1, 'alice');
        """.strip(),
        encoding="utf-8",
    )

    async def scenario():
        settings = DatabaseSettings(dsn="sqlite+memory://")
        engine = create_async_engine(settings)
        session_factory = create_session_factory(engine)

        executed = await seed_database(engine, sql_file)
        assert executed == 2

        async with session_factory() as session:
            result = await session.execute("SELECT name FROM example")
            assert result.fetchone()["name"] == "alice"

        await engine.dispose()

    asyncio.run(scenario())


def test_ensure_backup_directory(tmp_path: Path):
    backup_dir = ensure_backup_directory(tmp_path)
    assert backup_dir.exists()
    assert backup_dir.name == "db_backups"


def test_seed_default_config_inserts_missing_keys():
    async def scenario():
        settings = DatabaseSettings(dsn="sqlite+memory://")
        engine = create_async_engine(settings)
        session_factory = create_session_factory(engine)

        async with engine.begin() as session:
            await session.execute(
                (
                    "CREATE TABLE config ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "config_key TEXT NOT NULL UNIQUE,"
                    "config_value TEXT,"
                    "description TEXT"
                    ")"
                )
            )

        entries = [
            ("feature.enabled", "true", "toggle"),
            ("feature.beta", "false", None),
        ]

        inserted = await seed_default_config(engine, entries)
        assert inserted == 2

        inserted_again = await seed_default_config(engine, entries)
        assert inserted_again == 0

        async with session_factory() as session:
            result = await session.execute("SELECT COUNT(*) as count FROM config")
            assert result.fetchone()["count"] == 2
            inserted_row = await session.execute(
                "SELECT id FROM config WHERE config_key = ?",
                ("feature.enabled",),
            )
            assert inserted_row.fetchone()["id"] == 1

        await engine.dispose()

    asyncio.run(scenario())


def test_initialize_database_runs_full_bootstrap(tmp_path: Path):
    schema_file = tmp_path / "schema.sql"
    schema_file.write_text(
        """
        CREATE TABLE IF NOT EXISTS config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            config_key TEXT NOT NULL UNIQUE,
            config_value TEXT,
            description TEXT
        );
        """.strip(),
        encoding="utf-8",
    )

    migration_dir = tmp_path / "migrations"
    migration_dir.mkdir()
    migration_file = migration_dir / "20240101_000000_insert_flag.sql"
    migration_file.write_text(
        "INSERT INTO config (config_key, config_value, description) VALUES ('migrated.flag', '1', 'added by migration');\n",
        encoding="utf-8",
    )

    async def scenario():
        settings = DatabaseSettings(dsn="sqlite+memory://")
        engine = create_async_engine(settings)
        session_factory = create_session_factory(engine)

        config = DatabaseBootstrapConfig(
            base_dir=tmp_path,
            schema_sql=schema_file,
            default_config=[("feature.enabled", "true", "toggle")],
            migration_config=MigrationConfig(migration_dir),
        )

        result = await initialize_database(engine, config)

        assert result.executed_statements == 1
        assert result.seeded_config == 1
        assert result.applied_migrations == [migration_file]
        assert result.backup_dir.exists()

        async with session_factory() as session:
            result = await session.execute(
                "SELECT config_value FROM config WHERE config_key = ?",
                ("migrated.flag",),
            )
            assert result.fetchone()["config_value"] == "1"
            identifier = await session.execute(
                "SELECT id FROM config WHERE config_key = ?",
                ("migrated.flag",),
            )
            assert identifier.fetchone()["id"] is not None

        await engine.dispose()

    asyncio.run(scenario())


def test_initialize_database_skips_optional_steps(tmp_path: Path):
    async def scenario():
        settings = DatabaseSettings(dsn="sqlite+memory://")
        engine = create_async_engine(settings)

        config = DatabaseBootstrapConfig(base_dir=tmp_path)

        result = await initialize_database(engine, config)

        assert result.executed_statements == 0
        assert result.seeded_config == 0
        assert result.applied_migrations == []
        assert result.backup_dir.exists()

        await engine.dispose()

    asyncio.run(scenario())
