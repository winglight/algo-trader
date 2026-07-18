#!/usr/bin/env python3
"""Manual MariaDB connectivity smoke check.

This script mirrors the old integration test but is intended to be run manually
by engineers who have access to a MariaDB instance. It loads credentials from
``.env`` using ``python-dotenv`` and attempts to execute a trivial ``SELECT``
query using the project's SQLAlchemy configuration helpers.

Run it with:

```
python scripts/data/check_mariadb_connection.py
```
"""

import asyncio
import os
from typing import Optional

from dotenv import load_dotenv

from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings


async def check_connection(mariadb_url: Optional[str] = None) -> None:
    """Attempt to connect to MariaDB and execute ``SELECT 1``."""
    load_dotenv()

    url = mariadb_url or os.getenv("MARIADB_URL")
    if not url:
        raise RuntimeError("MARIADB_URL is not set. Please configure your .env file.")

    print(f"Using MariaDB URL: {url}")

    settings = DatabaseSettings(dsn=url)
    engine = create_async_engine(settings)
    print("✅ Created SQLAlchemy async engine")

    session_factory = engine.session_factory()
    async with session_factory() as session:
        result = await session.execute("SELECT 1 as test")
        row = await result.fetchone()
        print(f"✅ MariaDB connectivity check succeeded, query result: {row}")

    print("✅ MariaDB connection check finished")


def main() -> None:
    asyncio.run(check_connection())


if __name__ == "__main__":
    main()
