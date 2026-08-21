"""One-time migration from the legacy Indicator SQLite file to MariaDB config."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from ati_shared_sdk.database import DatabaseSettings, create_async_engine, create_session_factory

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.indicator_library.repository import IndicatorLibraryRepository
from src.server.environment import ensure_server_env_loaded
from src.server.config import load_app_settings


def _legacy_records(path: Path) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute("SELECT * FROM indicator_definitions").fetchall()
    finally:
        connection.close()
    for row in rows:
        grouped[str(row["owner"])].append({
            "id": row["id"],
            "revision": row["revision"],
            "name": row["name"],
            "description": row["description"],
            "tags": json.loads(row["tags_json"]),
            "sourceCiphertext": bytes(row["source_ciphertext"]).decode("ascii"),
            "sourceHash": row["source_hash"],
            "pineVersion": row["pine_version"],
            "runtimeId": "pinets",
            "defaultInputs": json.loads(row["default_inputs_json"]),
            "validationStatus": row["validation_status"],
            "diagnostics": json.loads(row["diagnostics_json"]),
            "sourceMetadata": json.loads(row["source_metadata_json"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "lastLoadedAt": row["last_loaded_at"],
        })
    return grouped


async def migrate(path: Path) -> tuple[int, int]:
    ensure_server_env_loaded()
    settings = load_app_settings()
    engine = create_async_engine(DatabaseSettings.from_env())
    repository = IndicatorLibraryRepository(
        create_session_factory(engine), encryption_secret=settings.jwt_secret
    )
    owners = 0
    migrated = 0
    try:
        for owner, legacy in _legacy_records(path).items():
            existing = await repository._load_records(owner)
            known_hashes = {str(item.get("sourceHash")) for item in existing}
            additions = [item for item in legacy if str(item.get("sourceHash")) not in known_hashes]
            if additions:
                await repository._save_records(owner, [*existing, *additions])
            owners += 1
            migrated += len(additions)
    finally:
        await engine.dispose()
    return owners, migrated


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", nargs="?", type=Path, default=Path("data/indicator-library.sqlite3"))
    args = parser.parse_args()
    if not args.path.is_file():
        raise SystemExit(f"Legacy indicator database not found: {args.path}")
    owners, migrated = asyncio.run(migrate(args.path))
    print(f"Indicator config migration complete: owners={owners}, migrated={migrated}")


if __name__ == "__main__":
    main()
