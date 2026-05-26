#!/usr/bin/env python3
"""One-off importer for Strategy Studio workflow/preset JSON assets."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit, urlunsplit

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.common.env_shared import parse_env_file
from src.database.settings import DatabaseSettings
from src.database.engine import create_async_engine
from src.strategy_studio_service.config import load_strategy_studio_service_settings
from src.strategy_studio_service.repository import (
    StrategyStudioPresetRepository,
    StrategyStudioPresetStore,
    StrategyStudioWorkflowDefinitionRepository,
    StrategyStudioWorkflowDefinitionStore,
    StrategyStudioWorkspaceRepository,
    StrategyStudioWorkspaceStore,
    resolve_strategy_studio_preset_path,
    resolve_strategy_studio_workflow_path,
    resolve_strategy_studio_workspace_path,
)
from src.strategy_studio_service.schemas import (
    StrategyStudioPreset,
    StrategyStudioPresetImportRequest,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowValidateRequest,
    StrategyStudioWorkspace,
)
from src.strategy_studio_service.service import StrategyStudioService


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import Strategy Studio preset/workflow JSON into MariaDB."
    )
    parser.add_argument(
        "--preset-file",
        action="append",
        default=[],
        help="Path to a preset JSON file. Repeat for multiple files.",
    )
    parser.add_argument(
        "--workflow-file",
        action="append",
        default=[],
        help="Path to a workflow JSON file. Repeat for multiple files.",
    )
    parser.add_argument(
        "--bundle-file",
        action="append",
        default=[],
        help="Path to a JSON file whose top-level object may contain presets/workflows arrays.",
    )
    parser.add_argument(
        "--workspace-id",
        default=None,
        help="Target workspace id. Defaults to STRATEGY_STUDIO_DEFAULT_WORKSPACE_ID.",
    )
    parser.add_argument(
        "--preset-conflict-policy",
        choices=("reject", "overwrite", "version"),
        default="overwrite",
        help="Conflict policy used when importing presets.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and normalize payloads without writing to the database.",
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


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _iter_payload_items(
    payload: Any,
    *,
    kind: str,
    allow_single_object: bool,
) -> Iterable[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        if kind == "workflows":
            workflow_items = payload.get("workflowDefinitions")
            if isinstance(workflow_items, list):
                for item in workflow_items:
                    if isinstance(item, Mapping):
                        yield item
                return
            workspace_items = payload.get("items")
            if isinstance(workspace_items, list):
                matched = False
                for workspace in workspace_items:
                    if not isinstance(workspace, Mapping):
                        continue
                    definitions = workspace.get("workflowDefinitions")
                    if not isinstance(definitions, list):
                        continue
                    matched = True
                    for item in definitions:
                        if isinstance(item, Mapping):
                            yield item
                if matched:
                    return
        if kind in payload and isinstance(payload[kind], list):
            for item in payload[kind]:
                if isinstance(item, Mapping):
                    yield item
            return
        if "items" in payload and isinstance(payload["items"], list):
            for item in payload["items"]:
                if isinstance(item, Mapping):
                    yield item
            return
        if allow_single_object:
            yield payload
        return
    if allow_single_object and isinstance(payload, list):
        for item in payload:
            if isinstance(item, Mapping):
                yield item


def _collect_paths(raw_paths: Iterable[str]) -> list[Path]:
    items: list[Path] = []
    for raw in raw_paths:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = (Path.cwd() / candidate).resolve()
        items.append(candidate)
    return items


def _sync_workflow_preset_link(
    workflow: StrategyStudioWorkflowDefinition,
    presets_by_id: Mapping[str, StrategyStudioPreset],
) -> StrategyStudioWorkflowDefinition:
    linked = workflow.model_copy(deep=True)
    metadata = dict(linked.metadata or {})
    preset_id = (
        linked.origin.preset_id
        or str(metadata.get("presetId") or "").strip()
        or None
    )
    if not preset_id or preset_id not in presets_by_id:
        return linked
    preset = presets_by_id[preset_id]
    linked.origin.source_type = "preset"
    linked.origin.preset_id = preset.preset_id
    linked.origin.preset_version = preset.version
    linked.origin.preset_name = preset.name
    metadata.update(
        {
            "presetId": preset.preset_id,
            "presetVersion": preset.version,
            "presetRevisionNumber": preset.revision_number,
            "presetName": preset.name,
            "presetBaseName": preset.base_name,
        }
    )
    linked.metadata = metadata
    return linked


def _unwrap_workflow_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    candidate = payload.get("workflow")
    if isinstance(candidate, Mapping):
        return candidate
    return payload


def _normalize_local_mariadb_url(raw_url: str) -> str:
    parsed = urlsplit(raw_url)
    hostname = parsed.hostname or ""
    if not hostname or hostname in {"localhost", "127.0.0.1"}:
        return raw_url
    # This maintenance script runs on the host machine. When .env contains the
    # docker-compose service name, that host is only routable inside the docker network.
    if "." in hostname:
        return raw_url
    if ":" in hostname:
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


async def _build_service(env: Mapping[str, str]) -> tuple[StrategyStudioService, Any]:
    settings = load_strategy_studio_service_settings(env)
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    session_factory = engine.session_factory()

    workspace_repository = StrategyStudioWorkspaceRepository(session_factory)
    await workspace_repository.ensure_schema()
    workflow_repository = StrategyStudioWorkflowDefinitionRepository(session_factory)
    preset_repository = StrategyStudioPresetRepository(session_factory)

    workspace_store = StrategyStudioWorkspaceStore(
        resolve_strategy_studio_workspace_path(settings.workspace_path),
        repository=workspace_repository,
        defaults=StrategyStudioWorkspace(
            workspaceId=settings.default_workspace_id,
            ownerUserId=settings.default_owner_user_id,
            name=settings.default_workspace_name,
            strategyName=settings.default_workspace_strategy_name,
        ),
        multi_workspace_enabled=settings.multi_workspace_enabled,
    )
    await workspace_store.initialize()

    workflow_store = StrategyStudioWorkflowDefinitionStore(
        resolve_strategy_studio_workflow_path(),
        repository=workflow_repository,
        workspace_store=workspace_store,
    )
    await workflow_store.initialize()

    preset_store = StrategyStudioPresetStore(
        resolve_strategy_studio_preset_path(settings.preset_path),
        repository=preset_repository,
    )
    await preset_store.initialize()

    service = StrategyStudioService(
        workspace_store=workspace_store,
        workflow_store=workflow_store,
        preset_store=preset_store,
        signal_channel=settings.signal_channel,
        stage_job_channel=settings.stage_job_channel,
        workflow_run_channel=settings.workflow_run_channel,
        market_data_request_timeout=settings.market_data_request_timeout,
        bundle_signature_key_id=settings.bundle_signature_key_id,
        bundle_signature_secret=settings.bundle_signature_secret,
    )
    return service, engine


async def _main() -> int:
    args = _parse_args()
    env = _load_env()
    service, engine = await _build_service(env)
    settings = load_strategy_studio_service_settings(env)
    workspace_id = args.workspace_id or settings.default_workspace_id

    preset_items: list[Mapping[str, Any]] = []
    workflow_items: list[Mapping[str, Any]] = []

    for path in _collect_paths(args.bundle_file):
        payload = _load_json(path)
        preset_items.extend(_iter_payload_items(payload, kind="presets", allow_single_object=False))
        workflow_items.extend(_iter_payload_items(payload, kind="workflows", allow_single_object=False))
    for path in _collect_paths(args.preset_file):
        payload = _load_json(path)
        preset_items.extend(_iter_payload_items(payload, kind="presets", allow_single_object=True))
    for path in _collect_paths(args.workflow_file):
        payload = _load_json(path)
        workflow_items.extend(_iter_payload_items(payload, kind="workflows", allow_single_object=True))

    if not preset_items and not workflow_items:
        raise SystemExit("No preset or workflow payloads were found.")

    imported_presets: dict[str, StrategyStudioPreset] = {}
    preset_results: list[str] = []
    workflow_results: list[str] = []

    try:
        for item in preset_items:
            validation = service.validate_preset(
                StrategyStudioPresetImportRequest(
                    contentType="json",
                    content=dict(item),
                    conflictPolicy=args.preset_conflict_policy,
                )
            )
            if validation.normalized_preset is None:
                raise ValueError("Preset validation did not return a normalized preset.")
            normalized_preset = validation.normalized_preset
            imported_presets[normalized_preset.preset_id] = normalized_preset
            preset_results.append(f"{normalized_preset.preset_id} ({normalized_preset.version})")
            if not args.dry_run:
                response = await service.import_preset(
                    StrategyStudioPresetImportRequest(
                        contentType="json",
                        content=dict(item),
                        conflictPolicy=args.preset_conflict_policy,
                    )
                )
                imported_presets[response.preset.preset_id] = response.preset

        for item in workflow_items:
            workflow = StrategyStudioWorkflowDefinition.model_validate(
                dict(_unwrap_workflow_payload(item))
            )
            workflow = _sync_workflow_preset_link(workflow, imported_presets)
            validation = service.validate_workflow(
                StrategyStudioWorkflowValidateRequest(workflow=workflow)
            )
            blocking_issues = [issue for issue in validation.issues if issue.severity == "error"]
            if blocking_issues:
                raise ValueError(
                    f"Workflow {workflow.workflow_id} has blocking validation issues: "
                    + "; ".join(issue.message for issue in blocking_issues)
                )
            workflow_results.append(
                f"{workflow.workflow_id} -> preset={workflow.origin.preset_id or '-'}"
            )
            if not args.dry_run:
                await service.save_workflow(workflow, source_workspace_id=workspace_id)
    finally:
        await engine.dispose()

    mode = "DRY RUN" if args.dry_run else "IMPORTED"
    print(f"{mode} presets: {len(preset_results)}")
    for item in preset_results:
        print(f"  - {item}")
    print(f"{mode} workflows: {len(workflow_results)}")
    for item in workflow_results:
        print(f"  - {item}")
    print(f"workspace_id={workspace_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
