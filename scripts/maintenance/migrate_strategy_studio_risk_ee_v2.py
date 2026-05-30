#!/usr/bin/env python3
"""Migrate Strategy Studio workflows and presets to Risk/EE SPEC V2."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
import shutil
import sys
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.common.env_shared import parse_env_file
from src.database.engine import create_async_engine
from src.database.repository import BaseRepository
from src.database.settings import DatabaseSettings
from src.strategy_studio_service.repository import (
    _parse_config_value,
    _preset_from_payload,
    resolve_strategy_studio_preset_path,
    resolve_strategy_studio_workspace_path,
)
from src.strategy_studio_service.schemas import (
    StrategyStudioPreset,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkspace,
)
from src.strategy_studio_service.service import StrategyStudioService
from src.strategy_studio_service.repository import StrategyStudioWorkspaceStore


SOURCE_VERSION = "risk_ee_legacy"
TARGET_VERSION = "risk_ee_v2"
REPORT_SCHEMA_VERSION = "strategy_studio_spec_migration.report.v1"


@dataclass(slots=True)
class MigrationEntry:
    object_type: str
    object_id: str
    source: str
    migration_id: str
    source_version: str = SOURCE_VERSION
    target_version: str = TARGET_VERSION
    changed_paths: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    requires_review: bool = False
    before_spec_hash: str | None = None
    after_spec_hash: str | None = None
    applied: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "objectType": self.object_type,
            "objectId": self.object_id,
            "source": self.source,
            "migrationId": self.migration_id,
            "sourceVersion": self.source_version,
            "targetVersion": self.target_version,
            "changedPaths": self.changed_paths,
            "warnings": self.warnings,
            "requiresReview": self.requires_review,
            "beforeSpecHash": self.before_spec_hash,
            "afterSpecHash": self.after_spec_hash,
            "applied": self.applied,
        }


class StrategyStudioRiskEEMigrator:
    def __init__(self) -> None:
        workspace_store = StrategyStudioWorkspaceStore(ROOT_DIR / "data/strategy_studio/workspace.json")
        self._service = StrategyStudioService(
            workspace_store=workspace_store,
            signal_channel="strategy_studio.trade_signals",
            stage_job_channel="strategy_studio.stage_jobs",
        )

    def migrate_workflow(
        self,
        workflow_payload: Mapping[str, Any],
        *,
        source: str,
        apply: bool,
    ) -> tuple[dict[str, Any], MigrationEntry]:
        workflow = StrategyStudioWorkflowDefinition.model_validate(workflow_payload)
        before_hash = _workflow_spec_hash(self._service, workflow)
        migrated, changed_paths, warnings, requires_review = self._service._migrate_workflow_runtime_specs(workflow)
        after_hash = _workflow_spec_hash(self._service, migrated)
        if requires_review:
            migrated.metadata = {
                **(migrated.metadata or {}),
                "riskEeMigrationRequiresReview": True,
            }
        entry = MigrationEntry(
            object_type="workflow",
            object_id=workflow.workflow_id,
            source=source,
            migration_id=_migration_id("workflow", workflow.workflow_id),
            source_version=str((workflow.metadata or {}).get("strategy_studio_spec_migration") or SOURCE_VERSION),
            changed_paths=changed_paths,
            warnings=warnings,
            requires_review=requires_review,
            before_spec_hash=before_hash,
            after_spec_hash=after_hash,
            applied=bool(apply and changed_paths),
        )
        return (migrated if apply and changed_paths else workflow).model_dump(by_alias=True, mode="json"), entry

    def migrate_preset(
        self,
        preset_payload: Mapping[str, Any],
        *,
        source: str,
        apply: bool,
    ) -> tuple[dict[str, Any], MigrationEntry]:
        preset = _preset_from_payload(preset_payload)
        migrated_workflow_payload, workflow_entry = self.migrate_workflow(
            preset.workflow.model_dump(by_alias=True, mode="json"),
            source=source,
            apply=True,
        )
        migrated_preset = preset.model_copy(deep=True)
        migrated_preset.workflow = StrategyStudioWorkflowDefinition.model_validate(migrated_workflow_payload)
        if workflow_entry.requires_review:
            migrated_preset.lifecycle = {
                **(migrated_preset.lifecycle or {}),
                "requires_review": True,
                "requiresReview": True,
            }
        entry = MigrationEntry(
            object_type="preset",
            object_id=preset.preset_id,
            source=source,
            migration_id=_migration_id("preset", preset.preset_id),
            source_version=workflow_entry.source_version,
            changed_paths=[f"workflow.{path}" for path in workflow_entry.changed_paths],
            warnings=workflow_entry.warnings,
            requires_review=workflow_entry.requires_review,
            before_spec_hash=workflow_entry.before_spec_hash,
            after_spec_hash=workflow_entry.after_spec_hash,
            applied=bool(apply and workflow_entry.changed_paths),
        )
        return (migrated_preset if apply and workflow_entry.changed_paths else preset).model_dump(by_alias=True, mode="json"), entry


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Migrate Strategy Studio Risk/EE specs to SPEC V2.")
    parser.add_argument("--apply", action="store_true", help="Write migrated JSON/database rows.")
    parser.add_argument("--database", action="store_true", help="Also migrate Strategy Studio database rows.")
    parser.add_argument("--database-url", default=None, help="Override MARIADB_URL for database migration.")
    parser.add_argument("--workspace-path", default=None, help="Workspace JSON path.")
    parser.add_argument("--preset-path", default=None, help="Preset JSON path.")
    parser.add_argument(
        "--report-path",
        default="data/strategy_studio/risk_ee_v2_migration_report.json",
        help="Migration report output path.",
    )
    parser.add_argument("--no-backup", action="store_true", help="Do not create .bak files when applying file changes.")
    return parser.parse_args()


def _workflow_spec_hash(service: StrategyStudioService, workflow: StrategyStudioWorkflowDefinition) -> str:
    workspace = StrategyStudioWorkspace(
        workflowDefinitions=[workflow],
        selectedWorkflowId=workflow.workflow_id,
    )
    try:
        spec = service._build_strategy_spec(workspace)
        return spec.spec_hash or _hash_json(spec.model_dump(by_alias=True, mode="json"))
    except Exception:
        return _hash_json(workflow.model_dump(by_alias=True, mode="json"))


def _hash_json(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _migration_id(kind: str, object_id: str) -> str:
    digest = hashlib.sha1(f"{kind}:{object_id}:{TARGET_VERSION}".encode("utf-8")).hexdigest()[:12]
    return f"risk-ee-v2-{digest}"


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {}


def _write_json(path: Path, payload: Mapping[str, Any], *, backup: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def migrate_preset_file(
    migrator: StrategyStudioRiskEEMigrator,
    path: Path,
    *,
    apply: bool,
) -> tuple[dict[str, Any], list[MigrationEntry]]:
    payload = _load_json(path)
    entries: list[MigrationEntry] = []
    changed = False
    for key in ("items", "versionItems"):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        next_items: list[Any] = []
        for index, item in enumerate(items):
            if not isinstance(item, Mapping):
                next_items.append(item)
                continue
            migrated, entry = migrator.migrate_preset(item, source=f"{path}:{key}[{index}]", apply=apply)
            entries.append(entry)
            changed = changed or bool(entry.changed_paths)
            next_items.append(migrated if apply and entry.changed_paths else item)
        if apply:
            payload[key] = next_items
    if apply and changed:
        payload["updatedAt"] = datetime.now(UTC).isoformat()
    return payload, entries


def migrate_workspace_file(
    migrator: StrategyStudioRiskEEMigrator,
    path: Path,
    *,
    apply: bool,
) -> tuple[dict[str, Any], list[MigrationEntry]]:
    payload = _load_json(path)
    entries: list[MigrationEntry] = []
    changed = False
    items = payload.get("items")
    if not isinstance(items, list):
        return payload, entries
    next_workspaces: list[Any] = []
    for workspace_index, workspace_payload in enumerate(items):
        if not isinstance(workspace_payload, Mapping):
            next_workspaces.append(workspace_payload)
            continue
        workspace = dict(workspace_payload)
        workflows = workspace.get("workflowDefinitions")
        if not isinstance(workflows, list):
            next_workspaces.append(workspace_payload)
            continue
        next_workflows: list[Any] = []
        for workflow_index, workflow_payload in enumerate(workflows):
            if not isinstance(workflow_payload, Mapping):
                next_workflows.append(workflow_payload)
                continue
            migrated, entry = migrator.migrate_workflow(
                workflow_payload,
                source=f"{path}:items[{workspace_index}].workflowDefinitions[{workflow_index}]",
                apply=apply,
            )
            entries.append(entry)
            changed = changed or bool(entry.changed_paths)
            next_workflows.append(migrated if apply and entry.changed_paths else workflow_payload)
        if apply:
            workspace["workflowDefinitions"] = next_workflows
        next_workspaces.append(workspace)
    if apply and changed:
        payload["items"] = next_workspaces
        payload["updatedAt"] = datetime.now(UTC).isoformat()
    return payload, entries


async def migrate_database(
    migrator: StrategyStudioRiskEEMigrator,
    *,
    apply: bool,
    database_url: str | None = None,
) -> list[MigrationEntry]:
    env = _load_env()
    if database_url:
        env["MARIADB_URL"] = _normalize_local_mariadb_url(database_url)
    if not str(env.get("MARIADB_URL") or "").strip():
        return [
            MigrationEntry(
                object_type="database",
                object_id="strategy_studio",
                source="database",
                migration_id=_migration_id("database", "strategy_studio"),
                warnings=["MARIADB_URL is not configured; database migration was skipped."],
                applied=False,
            )
        ]
    try:
        settings = DatabaseSettings.from_env(env=env)
    except Exception as exc:
        return [
            MigrationEntry(
                object_type="database",
                object_id="strategy_studio",
                source="database",
                migration_id=_migration_id("database", "strategy_studio"),
                warnings=[f"Database settings could not be loaded: {exc}"],
                applied=False,
            )
        ]
    engine = create_async_engine(settings)
    repo = BaseRepository(engine.session_factory())
    entries: list[MigrationEntry] = []
    try:
        entries.extend(await _migrate_database_presets(repo, migrator, apply=apply))
        entries.extend(await _migrate_database_workflows(repo, migrator, apply=apply))
        entries.extend(await _migrate_database_workflow_versions(repo, migrator, apply=apply))
    finally:
        await engine.dispose()
    return entries


async def _migrate_database_presets(
    repo: BaseRepository,
    migrator: StrategyStudioRiskEEMigrator,
    *,
    apply: bool,
) -> list[MigrationEntry]:
    try:
        rows = await repo.fetch_all("SELECT id, preset_id, workflow_json, lifecycle_json FROM studio_preset")
    except Exception:
        return []
    entries: list[MigrationEntry] = []
    for row in rows:
        workflow_payload = _parse_config_value(row.get("workflow_json"))
        if not workflow_payload:
            continue
        preset_payload = {
            "presetId": row.get("preset_id") or workflow_payload.get("workflowId"),
            "name": workflow_payload.get("name") or row.get("preset_id") or "Migrated Preset",
            "workflow": workflow_payload,
            "lifecycle": _parse_config_value(row.get("lifecycle_json")),
        }
        migrated, entry = migrator.migrate_preset(
            preset_payload,
            source=f"studio_preset:{row.get('id')}",
            apply=apply,
        )
        entries.append(entry)
        if apply and entry.changed_paths:
            lifecycle = dict(migrated.get("lifecycle") or {})
            await repo.execute(
                "UPDATE studio_preset SET workflow_json = ?, lifecycle_json = ? WHERE id = ?",
                (
                    json.dumps(migrated["workflow"], ensure_ascii=False, separators=(",", ":")),
                    json.dumps(lifecycle, ensure_ascii=False, separators=(",", ":")),
                    row.get("id"),
                ),
            )
    return entries


async def _migrate_database_workflows(
    repo: BaseRepository,
    migrator: StrategyStudioRiskEEMigrator,
    *,
    apply: bool,
) -> list[MigrationEntry]:
    try:
        rows = await repo.fetch_all("SELECT id, workflow_id, workflow_json FROM studio_workflow_definitions")
    except Exception:
        return []
    return await _migrate_workflow_rows(
        repo,
        migrator,
        rows=rows,
        table="studio_workflow_definitions",
        source_prefix="studio_workflow_definitions",
        apply=apply,
    )


async def _migrate_database_workflow_versions(
    repo: BaseRepository,
    migrator: StrategyStudioRiskEEMigrator,
    *,
    apply: bool,
) -> list[MigrationEntry]:
    try:
        rows = await repo.fetch_all("SELECT id, workflow_id, version, workflow_json FROM studio_workflow_versions")
    except Exception:
        return []
    return await _migrate_workflow_rows(
        repo,
        migrator,
        rows=rows,
        table="studio_workflow_versions",
        source_prefix="studio_workflow_versions",
        apply=apply,
    )


async def _migrate_workflow_rows(
    repo: BaseRepository,
    migrator: StrategyStudioRiskEEMigrator,
    *,
    rows: list[Mapping[str, Any]],
    table: str,
    source_prefix: str,
    apply: bool,
) -> list[MigrationEntry]:
    entries: list[MigrationEntry] = []
    for row in rows:
        workflow_payload = _parse_config_value(row.get("workflow_json"))
        if not workflow_payload:
            continue
        migrated, entry = migrator.migrate_workflow(
            workflow_payload,
            source=f"{source_prefix}:{row.get('id')}",
            apply=apply,
        )
        entries.append(entry)
        if apply and entry.changed_paths:
            await repo.execute(
                f"UPDATE {table} SET workflow_json = ? WHERE id = ?",
                (
                    json.dumps(migrated, ensure_ascii=False, separators=(",", ":")),
                    row.get("id"),
                ),
            )
    return entries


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


def _report(entries: list[MigrationEntry], *, applied: bool) -> dict[str, Any]:
    changed = [entry for entry in entries if entry.changed_paths]
    review = [entry for entry in entries if entry.requires_review]
    return {
        "schemaVersion": REPORT_SCHEMA_VERSION,
        "migrationId": f"risk-ee-v2-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}",
        "sourceVersion": SOURCE_VERSION,
        "targetVersion": TARGET_VERSION,
        "generatedAt": datetime.now(UTC).isoformat(),
        "applied": applied,
        "summary": {
            "scanned": len(entries),
            "changed": len(changed),
            "requiresReview": len(review),
        },
        "entries": [entry.as_dict() for entry in entries],
    }


async def _main_async() -> int:
    args = _parse_args()
    migrator = StrategyStudioRiskEEMigrator()
    entries: list[MigrationEntry] = []
    workspace_path = resolve_strategy_studio_workspace_path(args.workspace_path)
    preset_path = resolve_strategy_studio_preset_path(args.preset_path)
    report_path = Path(args.report_path)
    if not report_path.is_absolute():
        report_path = ROOT_DIR / report_path

    migrated_presets, preset_entries = migrate_preset_file(migrator, preset_path, apply=args.apply)
    entries.extend(preset_entries)
    if args.apply and any(entry.changed_paths for entry in preset_entries):
        _write_json(preset_path, migrated_presets, backup=not args.no_backup)

    migrated_workspace, workspace_entries = migrate_workspace_file(migrator, workspace_path, apply=args.apply)
    entries.extend(workspace_entries)
    if args.apply and any(entry.changed_paths for entry in workspace_entries):
        _write_json(workspace_path, migrated_workspace, backup=not args.no_backup)

    if args.database:
        entries.extend(await migrate_database(migrator, apply=args.apply, database_url=args.database_url))

    report = _report(entries, applied=args.apply)
    _write_json(report_path, report, backup=False)
    print(
        json.dumps(
            {
                "reportPath": str(report_path),
                "applied": args.apply,
                **report["summary"],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0


def main() -> int:
    return asyncio.run(_main_async())


if __name__ == "__main__":
    raise SystemExit(main())
