"""Apply the canonical, idempotent Options schema blocks to the local database.

Run as a module in the existing backend container. Uses the installer's SQL;
does not reset databases, create demo records, or alter broker configuration.
"""
import asyncio
from pathlib import Path
import re
from urllib.parse import urlparse

from dotenv import dotenv_values
from ati_shared_sdk.database import DatabaseSettings, create_async_engine


def schema_statements(source):
    blocks = re.findall(r'-- ATI_OPTIONS_V9_([A-Z0-9_]+)_BEGIN\n(.*?)-- ATI_OPTIONS_V9_\1_END', source, re.S)
    if not blocks:
        raise RuntimeError('Canonical Options schema blocks not found')
    for name, block in blocks:
        for statement in re.sub(r'--[^\n]*', '', block).split(';'):
            statement = statement.strip()
            if not statement:
                continue
            if not statement.startswith(('CREATE TABLE IF NOT EXISTS ', 'ALTER TABLE ', 'INSERT IGNORE INTO ')):
                raise RuntimeError(f'Unexpected statement in Options schema block {name}')
            yield statement


async def main():
    root = Path(__file__).resolve().parents[2]
    values = {**dotenv_values(root / '.env'), **dotenv_values(root / 'config/options_service.env')}
    if urlparse(values['MARIADB_URL']).hostname not in {'mariadb', 'middle-mariadb-1', 'host.docker.internal', 'localhost', '127.0.0.1'}:
        raise RuntimeError('This command is restricted to the configured local development database')
    statements = list(schema_statements((root / 'data/algo_trader.sql').read_text()))
    engine = create_async_engine(DatabaseSettings.from_env(env=values))
    try:
        async with engine.session_factory()() as session:
            for statement in statements:
                await session.execute(statement)
        print(f'Applied {len(statements)} canonical Options schema statements; no demo records or orders created')
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
