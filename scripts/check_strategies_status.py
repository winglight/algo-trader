#!/usr/bin/env python3
"""Check status of specific strategies in MariaDB."""

import asyncio
import os
from typing import Optional

from dotenv import load_dotenv
from sqlalchemy import text

from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings


async def check_strategies(mariadb_url: Optional[str] = None) -> None:
    """Query strategies table for specific types."""
    load_dotenv()

    url = mariadb_url or os.getenv("MARIADB_URL")
    if not url:
        raise RuntimeError("MARIADB_URL is not set. Please configure your .env file.")

    print(f"Using MariaDB URL: {url}")

    settings = DatabaseSettings(dsn=url)
    engine = create_async_engine(settings)
    
    target_types = [
        "orb_fvg_breakout",
        "brr_strategy",
        "five_minute_momentum",
        "mean_reversion"
    ]
    
    formatted_types = "', '".join(target_types)
    query = f"SELECT id, strategy_type, title, enabled, parameters FROM strategies WHERE strategy_type IN ('{formatted_types}')"

    session_factory = engine.session_factory()
    async with session_factory() as session:
        result = await session.execute(query)
        rows = result.fetchall()
        
        print("\nStrategy Status Report:")
        print("-" * 80)
        print(f"{'ID':<5} | {'Type':<25} | {'Enabled':<8} | {'Title'}")
        print("-" * 80)
        
        found_types = set()
        for row in rows:
            found_types.add(row.strategy_type)
            print(f"{row.id:<5} | {row.strategy_type:<25} | {str(bool(row.enabled)):<8} | {row.title}")
            print(f"      Parameters: {row.parameters}")
            
        print("-" * 80)
        
        missing = set(target_types) - found_types
        if missing:
            print(f"\nMissing Strategies (Not found in DB): {', '.join(missing)}")
        else:
            print("\nAll target strategies found in DB.")

    await engine.dispose()

def main() -> None:
    asyncio.run(check_strategies())


if __name__ == "__main__":
    main()
