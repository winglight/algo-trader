#!/usr/bin/env python3
"""One-off importer: migrate Strategy Studio workspace data from config to studio_workspace."""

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
from src.strategy_studio_service.repository import (
    _decode_workspace_payload,
    _parse_config_value,
)

WORKSPACE_CONFIG_KEY = "strategy_studio.workspace"
WORKFLOW_SELECTED_CONFIG_KEY = "strategy_studio.workflow_selected"
TARGET_TABLE = "studio_workspace"

CREATE_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {TARGET_TABLE} (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    workspace_id VARCHAR(191) NOT NULL,
    owner_user_id VARCHAR(191) NOT NULL,
    tenant_id VARCHAR(191) NOT NULL,
    name VARCHAR(255) NOT NULL,
    strategy_name VARCHAR(255) NOT NULL,
    selected_workflow_id VARCHAR(191) NULL,
    is_selected TINYINT(1) NOT NULL DEFAULT 0,
    workspace_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_workspace_workspace_id UNIQUE KEY (workspace_id),
    KEY idx_studio_workspace_selected (is_selected),
    KEY idx_studio_workspace_updated_at (updated_at)
)
"""


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import Strategy Studio workspace config into studio_workspace."
    )
    parser.add_argument(
        "--workspace-config-key",
        default=WORKSPACE_CONFIG_KEY,
        help=f"Workspace config key. Default: {WORKSPACE_CONFIG_KEY}",
    )
    parser.add_argument(
        "--selected-workflow-config-key",
        default=WORKFLOW_SELECTED_CONFIG_KEY,
        help=f"Selected workflow config key. Default: {WORKFLOW_SELECTED_CONFIG_KEY}",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Delete all rows in studio_workspace before importing.",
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


async def _main() -> int:
    args = _parse_args()
    env = _load_env()
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    imported_workspaces: list[str] = []
    selected_workspace_id: str | None = None

    try:
        async with engine.begin() as session:
            await session.execute(CREATE_TABLE_SQL)

            workspace_result = await session.execute(
                "SELECT config_value FROM config WHERE config_key = ?",
                (args.workspace_config_key,),
            )
            workspace_row = workspace_result.mappings().first()
            if workspace_row is None:
                raise SystemExit(f"Config key not found: {args.workspace_config_key}")

            workspace_payload = _parse_config_value(workspace_row.get("config_value"))
            if not workspace_payload:
                raise SystemExit(f"Config key has empty/invalid JSON payload: {args.workspace_config_key}")

            workspaces, selected_workspace_id = _decode_workspace_payload(workspace_payload)
            if not workspaces:
                raise SystemExit(f"No workspaces found in config key: {args.workspace_config_key}")

            selected_result = await session.execute(
                "SELECT config_value FROM config WHERE config_key = ?",
                (args.selected_workflow_config_key,),
            )
            selected_row = selected_result.mappings().first()
            selected_workflow_id = None
            if selected_row is not None:
                selected_payload = _parse_config_value(selected_row.get("config_value"))
                candidate = selected_payload.get("selectedWorkflowId")
                if isinstance(candidate, str) and candidate.strip():
                    selected_workflow_id = candidate.strip()

            if selected_workspace_id and selected_workflow_id and selected_workspace_id in workspaces:
                workspaces[selected_workspace_id].selected_workflow_id = selected_workflow_id

            imported_workspaces = sorted(workspaces)

            if not args.dry_run:
                if args.replace:
                    await session.execute(f"DELETE FROM {TARGET_TABLE}")
                else:
                    for workspace_id in imported_workspaces:
                        await session.execute(
                            f"UPDATE {TARGET_TABLE} SET is_selected = 0 WHERE workspace_id = ?",
                            (workspace_id,),
                        )

                for workspace in workspaces.values():
                    await session.execute(
                        f"""
                        INSERT INTO {TARGET_TABLE}
                        (workspace_id, owner_user_id, tenant_id, name, strategy_name, selected_workflow_id,
                         is_selected, workspace_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON DUPLICATE KEY UPDATE
                            owner_user_id = VALUES(owner_user_id),
                            tenant_id = VALUES(tenant_id),
                            name = VALUES(name),
                            strategy_name = VALUES(strategy_name),
                            selected_workflow_id = VALUES(selected_workflow_id),
                            is_selected = VALUES(is_selected),
                            workspace_json = VALUES(workspace_json)
                        """,
                        (
                            workspace.workspace_id,
                            workspace.owner_user_id,
                            workspace.tenant_id,
                            workspace.name,
                            workspace.strategy_name,
                            workspace.selected_workflow_id,
                            1 if workspace.workspace_id == selected_workspace_id else 0,
                            json.dumps(workspace.model_dump(by_alias=True), ensure_ascii=False, separators=(",", ":")),
                        ),
                    )

        mode = "DRY RUN" if args.dry_run else "IMPORTED"
        print(f"{mode} workspaces: {len(imported_workspaces)}")
        print(f"{mode} selected workspace: {selected_workspace_id or '-'}")
        for workspace_id in imported_workspaces:
            print(f"  - {workspace_id}")
        return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
