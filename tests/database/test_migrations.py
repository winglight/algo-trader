from __future__ import annotations

import asyncio

from src.database.engine import create_async_engine
from src.database.migrations import MigrationConfig, MigrationManager, generate_migration
from src.database.settings import DatabaseSettings


def test_generate_migration_creates_file(tmp_path):
    config = MigrationConfig(migrations_dir=tmp_path)
    path = generate_migration("create orders table", config=config)

    assert path.exists()
    assert path.read_text(encoding="utf-8").startswith("-- Write your schema changes")
    assert path.name.endswith("_create-orders-table.sql")


def test_migration_manager_applies_pending_files(tmp_path):
    async def scenario():
        settings = DatabaseSettings(dsn="sqlite+memory://")
        engine = create_async_engine(settings)

        config = MigrationConfig(migrations_dir=tmp_path)

        first = tmp_path / "20240101_000000_create_table.sql"
        first.write_text(
            """
            CREATE TABLE test_table (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT
            );
            """.strip(),
            encoding="utf-8",
        )

        second = tmp_path / "20240102_000001_add_data.sql"
        second.write_text(
            """
            INSERT INTO test_table (id, name) VALUES (1, 'alpha');
            """.strip(),
            encoding="utf-8",
        )

        manager = MigrationManager(engine, config)
        applied = await manager.apply_migrations()

        assert applied == [first, second]

        # Running again should result in no new migrations being applied.
        applied_again = await manager.apply_migrations()
        assert applied_again == []

        async with engine.begin() as session:
            result = await session.execute("SELECT name FROM test_table WHERE id = 1")
            assert result.fetchone()["name"] == "alpha"

        await engine.dispose()

    asyncio.run(scenario())
