from pathlib import Path
import asyncio
import sqlite3

from src.database.engine import create_async_engine
from src.database.initialization import split_sql_statements
from src.database.settings import DatabaseSettings


def test_risk_rule_price_columns_migration() -> None:
    async def scenario() -> None:
        settings = DatabaseSettings(dsn="sqlite+memory://")
        engine = create_async_engine(settings)

        try:
            async with engine.begin() as session:
                await session.execute(
                    """
                    CREATE TABLE risk_rules (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        rule_id TEXT NOT NULL UNIQUE,
                        symbol TEXT NULL,
                        enabled INTEGER NOT NULL DEFAULT 1
                    )
                    """
                )

            migration_path = Path("migrations/20250114_add_price_columns_to_risk_rules.sql")
            statements = split_sql_statements(migration_path.read_text(encoding="utf-8"))

            async with engine.begin() as session:
                for statement in statements:
                    try:
                        await session.execute(statement)
                    except sqlite3.OperationalError as exc:
                        if "IF NOT EXISTS" not in statement.upper():
                            raise
                        sanitized = statement.replace(" IF NOT EXISTS", "")
                        await session.execute(sanitized)

            async with engine.begin() as session:
                result = await session.execute("PRAGMA table_info(risk_rules)")
                rows = result.fetchall()

            column_names = {row["name"] for row in rows}
            assert "stop_loss_price" in column_names
            assert "take_profit_price" in column_names
            assert "stop_loss_offset" in column_names
            assert "take_profit_offset" in column_names
        finally:
            await engine.dispose()

    asyncio.run(scenario())
