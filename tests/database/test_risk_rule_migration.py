from pathlib import Path
import asyncio
import re
import tempfile

from src.database.engine import create_async_engine
from src.database.initialization import seed_database
from src.database.settings import DatabaseSettings


def test_risk_rule_price_columns_migration() -> None:
    async def scenario() -> None:
        settings = DatabaseSettings(dsn="sqlite+memory://")
        engine = create_async_engine(settings)

        try:
            schema_path = Path("data/mariadb_init.sql")
            schema_sql = schema_path.read_text(encoding="utf-8")
            schema_sql = "\n".join(
                line for line in schema_sql.splitlines() if not line.strip().startswith("--")
            )
            schema_sql = re.sub(
                r"BIGINT\s+UNSIGNED\s+NOT\s+NULL\s+AUTO_INCREMENT\s+PRIMARY\s+KEY",
                "INTEGER PRIMARY KEY AUTOINCREMENT",
                schema_sql,
                flags=re.IGNORECASE,
            )
            schema_sql = re.sub(
                r"ON\s+UPDATE\s+CURRENT_TIMESTAMP",
                "",
                schema_sql,
                flags=re.IGNORECASE,
            )
            schema_sql = re.sub(
                r"UNIQUE\s+KEY",
                "UNIQUE",
                schema_sql,
                flags=re.IGNORECASE,
            )

            with tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False) as temp_file:
                temp_file.write(schema_sql)
                temp_schema_path = Path(temp_file.name)

            try:
                await seed_database(engine, temp_schema_path)
            finally:
                temp_schema_path.unlink(missing_ok=True)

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
