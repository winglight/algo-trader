#!/usr/bin/env python3
"""One-off importer: migrate Strategy Studio presets from config table to studio_preset."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.common.env_shared import parse_env_file
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.strategy_studio_service.repository import _parse_config_value, _preset_from_payload

LEGACY_CONFIG_KEY = "strategy_studio.workflow_presets"
TARGET_TABLE = "studio_preset"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import Strategy Studio presets from config table into studio_preset."
    )
    parser.add_argument(
        "--config-key",
        default=LEGACY_CONFIG_KEY,
        help=f"Config key containing the preset blob. Default: {LEGACY_CONFIG_KEY}",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Delete all rows in studio_preset before importing.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and summarize without writing data.",
    )
    return parser.parse_args()


def _load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for candidate in (
        ROOT_DIR / ".env",
        ROOT_DIR / "config/strategy_studio_service.env",
        ROOT_DIR / "config/strategy_studio_service.env.example",
        ROOT_DIR / ".env.example",
    ):
        if candidate.exists():
            for key, value in parse_env_file(candidate).items():
                env.setdefault(key, value)
    mariadb_url = env.get("MARIADB_URL")
    if mariadb_url:
        env["MARIADB_URL"] = _normalize_local_mariadb_url(mariadb_url)
    return env


def _normalize_local_mariadb_url(raw_url: str) -> str:
    parsed = urlsplit(raw_url)
    hostname = parsed.hostname or ""
    if not hostname or hostname in {"localhost", "127.0.0.1"}:
        return raw_url
    if "." in hostname or ":" in hostname:
        return raw_url
    netloc = parsed.netloc
    if "@" in netloc:
        auth, hostpart = netloc.rsplit("@", 1)
        if ":" in hostpart:
            _, port = hostpart.rsplit(":", 1)
            hostpart = f"localhost:{port}"
        else:
            hostpart = "localhost"
        netloc = f"{auth}@{hostpart}"
    else:
        if ":" in netloc:
            _, port = netloc.rsplit(":", 1)
            netloc = f"localhost:{port}"
        else:
            netloc = "localhost"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _collect_presets(payload: Mapping[str, Any]) -> tuple[list[Any], dict[str, int]]:
    desired_versions: dict[tuple[str, int], Any] = {}
    latest_revisions: dict[str, int] = {}

    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, Mapping):
                continue
            preset = _preset_from_payload(item)
            desired_versions[(preset.preset_id, preset.revision_number)] = preset
            latest_revisions[preset.preset_id] = preset.revision_number

    version_items = payload.get("versionItems")
    if isinstance(version_items, list):
        for item in version_items:
            if not isinstance(item, Mapping):
                continue
            preset = _preset_from_payload(item)
            desired_versions[(preset.preset_id, preset.revision_number)] = preset

    for preset_id in {preset_id for preset_id, _ in desired_versions}:
        latest_revisions.setdefault(
            preset_id,
            max(
                revision_number
                for candidate_id, revision_number in desired_versions
                if candidate_id == preset_id
            ),
        )

    ordered = [
        preset
        for _, preset in sorted(
            desired_versions.items(),
            key=lambda item: (item[0][0], item[0][1]),
        )
    ]
    return ordered, latest_revisions


CREATE_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {TARGET_TABLE} (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    preset_id VARCHAR(191) NOT NULL,
    version_label VARCHAR(64) NOT NULL DEFAULT 'v1',
    revision_number INT NOT NULL,
    base_name VARCHAR(255) NULL,
    name VARCHAR(255) NOT NULL,
    category VARCHAR(64) NOT NULL DEFAULT 'general',
    description TEXT NULL,
    lifecycle_json LONGTEXT NULL,
    tags_json LONGTEXT NULL,
    parameters_json LONGTEXT NULL,
    workflow_json LONGTEXT NOT NULL,
    source VARCHAR(191) NULL,
    created_by VARCHAR(191) NULL,
    install_count INT NOT NULL DEFAULT 0,
    is_latest TINYINT(1) NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_preset_revision UNIQUE KEY (preset_id, revision_number),
    KEY idx_studio_preset_latest (preset_id, is_latest),
    KEY idx_studio_preset_updated_at (updated_at)
)
"""


async def _main() -> int:
    args = _parse_args()
    env = _load_env()
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    imported_rows = 0
    imported_ids: set[str] = set()

    try:
        async with engine.begin() as session:
            await session.execute(CREATE_TABLE_SQL)
            result = await session.execute(
                "SELECT config_value FROM config WHERE config_key = ?",
                (args.config_key,),
            )
            row = result.mappings().first()
            if row is None:
                raise SystemExit(f"Config key not found: {args.config_key}")
            payload = _parse_config_value(row.get("config_value"))
            if not payload:
                raise SystemExit(f"Config key has empty/invalid JSON payload: {args.config_key}")
            presets, latest_revisions = _collect_presets(payload)
            if not presets:
                raise SystemExit(f"No presets found in config key: {args.config_key}")

            imported_ids = {preset.preset_id for preset in presets}
            imported_rows = len(presets)

            if not args.dry_run:
                if args.replace:
                    await session.execute(f"DELETE FROM {TARGET_TABLE}")
                else:
                    for preset_id in sorted(imported_ids):
                        await session.execute(
                            f"UPDATE {TARGET_TABLE} SET is_latest = 0 WHERE preset_id = ?",
                            (preset_id,),
                        )

                for preset in presets:
                    await session.execute(
                        f"""
                        INSERT INTO {TARGET_TABLE}
                        (preset_id, version_label, revision_number, base_name, name, category, description,
                         lifecycle_json, tags_json, parameters_json, workflow_json, source, created_by,
                         install_count, is_latest)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON DUPLICATE KEY UPDATE
                            version_label = VALUES(version_label),
                            base_name = VALUES(base_name),
                            name = VALUES(name),
                            category = VALUES(category),
                            description = VALUES(description),
                            lifecycle_json = VALUES(lifecycle_json),
                            tags_json = VALUES(tags_json),
                            parameters_json = VALUES(parameters_json),
                            workflow_json = VALUES(workflow_json),
                            source = VALUES(source),
                            created_by = VALUES(created_by),
                            install_count = VALUES(install_count),
                            is_latest = VALUES(is_latest)
                        """,
                        (
                            preset.preset_id,
                            preset.version,
                            preset.revision_number,
                            preset.base_name,
                            preset.name,
                            preset.category,
                            preset.description,
                            json.dumps(preset.lifecycle, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(preset.tags, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(preset.parameters, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(preset.workflow.model_dump(by_alias=True), ensure_ascii=False, separators=(",", ":")),
                            preset.source,
                            preset.created_by,
                            preset.install_count,
                            1 if latest_revisions.get(preset.preset_id) == preset.revision_number else 0,
                        ),
                    )

        mode = "DRY RUN" if args.dry_run else "IMPORTED"
        print(f"{mode} preset rows: {imported_rows}")
        print(f"{mode} preset ids: {len(imported_ids)}")
        for preset_id in sorted(imported_ids):
            print(f"  - {preset_id}")
        return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
