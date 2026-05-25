"""Persistence helpers for Strategy Studio workspaces."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from src.database import BaseRepository

from .schemas import (
    StrategyStudioBinding,
    StrategyStudioPreset,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowRunState,
    StrategyStudioWorkflowNodeRun,
    StrategyStudioWorkflowValidationIssue,
    StrategyStudioWorkspace,
    StrategyStudioWorkspaceListResponse,
    StrategyStudioWorkspaceResponse,
    StrategyStudioWorkspaceSummary,
)

LOGGER = logging.getLogger(__name__)

_DB_CONFIG_KEY = "strategy_studio.workspace"
_DB_DESCRIPTION = "Strategy Studio workspace configuration"
_DB_WORKFLOW_CONFIG_KEY = "strategy_studio.workflow_definitions"
_DB_WORKFLOW_DESCRIPTION = "Strategy Studio workflow definitions"
_DB_BINDING_CONFIG_KEY = "strategy_studio.publish_bindings"
_DB_BINDING_DESCRIPTION = "Strategy Studio publish bindings"
_DB_RUN_CONFIG_KEY = "strategy_studio.workflow_runs"
_DB_RUN_DESCRIPTION = "Strategy Studio workflow runs"
_DB_PRESET_CONFIG_KEY = "strategy_studio.workflow_presets"
_DB_PRESET_DESCRIPTION = "Strategy Studio workflow presets"


class StrategyStudioWorkspaceRepository(BaseRepository):
    async def load(self) -> tuple[dict[str, StrategyStudioWorkspace], str | None, str | None] | None:
        row = await self.fetch_one(
            "SELECT config_value, updated_at FROM config WHERE config_key = ?",
            (_DB_CONFIG_KEY,),
        )
        if row is None:
            return None
        payload = _parse_config_value(row.get("config_value"))
        workspaces, selected_workspace_id = _decode_workspace_payload(payload)
        if not workspaces:
            return None
        return workspaces, selected_workspace_id, _normalize_timestamp(row.get("updated_at"))

    async def save(
        self,
        workspaces: Mapping[str, StrategyStudioWorkspace],
        *,
        selected_workspace_id: str | None,
    ) -> str:
        serialized = json.dumps(
            {
                "selectedWorkspaceId": selected_workspace_id,
                "items": [workspace.model_dump(by_alias=True) for workspace in workspaces.values()],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        result = await self.execute(
            "UPDATE config SET config_value = ?, description = ? WHERE config_key = ?",
            (serialized, _DB_DESCRIPTION, _DB_CONFIG_KEY),
        )
        if getattr(result, "rowcount", 0) == 0:
            await self.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (_DB_CONFIG_KEY, serialized, _DB_DESCRIPTION),
            )
        row = await self.fetch_one(
            "SELECT updated_at FROM config WHERE config_key = ?",
            (_DB_CONFIG_KEY,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or datetime.now(UTC).isoformat()


class _StrategyStudioJsonConfigRepository(BaseRepository):
    def __init__(self, session_factory, *, config_key: str, description: str) -> None:
        super().__init__(session_factory)
        self._config_key = config_key
        self._description = description

    async def load(self) -> tuple[Mapping[str, Any], str | None] | None:
        row = await self.fetch_one(
            "SELECT config_value, updated_at FROM config WHERE config_key = ?",
            (self._config_key,),
        )
        if row is None:
            return None
        payload = _parse_config_value(row.get("config_value"))
        return payload, _normalize_timestamp(row.get("updated_at"))

    async def save(self, payload: Mapping[str, Any]) -> str:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        result = await self.execute(
            "UPDATE config SET config_value = ?, description = ? WHERE config_key = ?",
            (serialized, self._description, self._config_key),
        )
        if getattr(result, "rowcount", 0) == 0:
            await self.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (self._config_key, serialized, self._description),
            )
        row = await self.fetch_one(
            "SELECT updated_at FROM config WHERE config_key = ?",
            (self._config_key,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or datetime.now(UTC).isoformat()


class StrategyStudioWorkflowDefinitionRepository(BaseRepository):
    def __init__(self, session_factory) -> None:
        super().__init__(session_factory)
        self._version_schema_ready = False

    async def _ensure_workflow_version_schema(self) -> None:
        if self._version_schema_ready:
            return
        await self.execute(
            """
            ALTER TABLE studio_workflow_versions
            ADD COLUMN IF NOT EXISTS synced_to_preset TINYINT(1) NOT NULL DEFAULT 0
            """
        )
        await self.execute(
            """
            ALTER TABLE studio_workflow_versions
            ADD COLUMN IF NOT EXISTS synced_to_preset_at DATETIME NULL
            """
        )
        self._version_schema_ready = True

    async def load(self) -> tuple[list[tuple[StrategyStudioWorkflowDefinition, str]], str | None, str | None] | None:
        rows = await self.fetch_all(
            """
            SELECT workflow_id, workflow_json, source_workspace_id, updated_at
            FROM studio_workflow_definitions
            ORDER BY updated_at DESC, workflow_id ASC
            """
        )
        if not rows:
            return None
        items: list[tuple[StrategyStudioWorkflowDefinition, str]] = []
        updated_at: str | None = None
        for row in rows:
            raw_json = row.get("workflow_json")
            source_workspace_id = str(row.get("source_workspace_id") or "").strip()
            payload = _parse_config_value(raw_json)
            if not payload or not source_workspace_id:
                continue
            try:
                workflow = StrategyStudioWorkflowDefinition.model_validate(payload)
            except Exception:
                continue
            items.append((workflow, source_workspace_id))
            if updated_at is None:
                updated_at = _normalize_timestamp(row.get("updated_at"))
        if not items:
            return None
        selected_row = await self.fetch_one(
            "SELECT config_value, updated_at FROM config WHERE config_key = ?",
            ("strategy_studio.workflow_selected",),
        )
        selected_workflow_id = None
        if selected_row is not None:
            payload = _parse_config_value(selected_row.get("config_value"))
            candidate = payload.get("selectedWorkflowId")
            if isinstance(candidate, str) and candidate.strip():
                selected_workflow_id = candidate.strip()
        return items, selected_workflow_id, updated_at

    async def save_selected_workflow_id(self, workflow_id: str | None) -> None:
        payload = json.dumps({"selectedWorkflowId": workflow_id}, ensure_ascii=False, separators=(",", ":"))
        await self.execute(
            """
            INSERT INTO config (config_key, config_value, description)
            VALUES (?, ?, ?)
            ON DUPLICATE KEY UPDATE config_value = VALUES(config_value), description = VALUES(description)
            """,
            (
                "strategy_studio.workflow_selected",
                payload,
                "Selected Strategy Studio workflow",
            ),
        )

    async def save_workflow(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        source_workspace_id: str,
        record_version: bool = True,
    ) -> str:
        await self._ensure_workflow_version_schema()
        existing = await self.fetch_one(
            "SELECT id, current_version, workflow_json FROM studio_workflow_definitions WHERE workflow_id = ?",
            (workflow.workflow_id,),
        )
        previous_version = int(existing.get("current_version") or 0) if existing else 0
        current_version = previous_version + 1 if record_version or previous_version <= 0 else previous_version
        workflow_json = json.dumps(workflow.model_dump(by_alias=True), ensure_ascii=False, separators=(",", ":"))
        existing_workflow_json = str(existing.get("workflow_json") or "") if existing else ""
        layout_json = json.dumps(workflow.layout, ensure_ascii=False, separators=(",", ":"))
        settings_json = json.dumps(workflow.settings, ensure_ascii=False, separators=(",", ":"))
        if existing:
            await self.execute(
                """
                UPDATE studio_workflow_definitions
                SET name = ?, category = ?, description = ?, status = ?, entry_workflow = ?, current_version = ?,
                    workflow_json = ?, layout_json = ?, settings_json = ?, source_workspace_id = ?, updated_by = NULL
                WHERE workflow_id = ?
                """,
                (
                    workflow.name,
                    workflow.category,
                    workflow.description,
                    workflow.status,
                    1 if workflow.entry_workflow else 0,
                    current_version,
                    workflow_json,
                    layout_json,
                    settings_json,
                    source_workspace_id,
                    workflow.workflow_id,
                ),
            )
        else:
            await self.execute(
                """
                INSERT INTO studio_workflow_definitions
                (workflow_id, name, category, description, status, entry_workflow, current_version,
                 workflow_json, layout_json, settings_json, source_workspace_id, created_by, updated_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    workflow.workflow_id,
                    workflow.name,
                    workflow.category,
                    workflow.description,
                    workflow.status,
                    1 if workflow.entry_workflow else 0,
                    current_version,
                    workflow_json,
                    layout_json,
                    settings_json,
                    source_workspace_id,
                ),
            )
        if record_version and previous_version > 0:
            version_row = await self.fetch_one(
                "SELECT id FROM studio_workflow_versions WHERE workflow_id = ? AND version = ?",
                (workflow.workflow_id, previous_version),
            )
            if version_row is None and existing_workflow_json:
                await self.execute(
                    """
                    INSERT INTO studio_workflow_versions
                    (workflow_id, version, workflow_json, change_note, created_by, synced_to_preset, synced_to_preset_at)
                    VALUES (?, ?, ?, ?, NULL, 0, NULL)
                    """,
                    (
                        workflow.workflow_id,
                        previous_version,
                        existing_workflow_json,
                        "baseline",
                    ),
                )
        if record_version or previous_version <= 0:
            await self.execute(
                """
                INSERT INTO studio_workflow_versions
                (workflow_id, version, workflow_json, change_note, created_by, synced_to_preset, synced_to_preset_at)
                VALUES (?, ?, ?, ?, NULL, 0, NULL)
                """,
                (
                    workflow.workflow_id,
                    current_version,
                    workflow_json,
                    "autosave",
                ),
            )
        await self.save_selected_workflow_id(workflow.workflow_id)
        row = await self.fetch_one(
            "SELECT updated_at FROM studio_workflow_definitions WHERE workflow_id = ?",
            (workflow.workflow_id,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or datetime.now(UTC).isoformat()

    async def get_current_version_state(
        self,
        workflow_id: str,
    ) -> tuple[int | None, str | None, bool, str | None]:
        await self._ensure_workflow_version_schema()
        row = await self.fetch_one(
            """
            SELECT d.current_version, d.updated_at, v.synced_to_preset, v.synced_to_preset_at
            FROM studio_workflow_definitions d
            LEFT JOIN studio_workflow_versions v
              ON v.workflow_id = d.workflow_id AND v.version = d.current_version
            WHERE d.workflow_id = ?
            """,
            (workflow_id,),
        )
        if row is None:
            return None, None, False, None
        return (
            int(row.get("current_version")) if row.get("current_version") is not None else None,
            _normalize_timestamp(row.get("updated_at")),
            bool(row.get("synced_to_preset")),
            _normalize_timestamp(row.get("synced_to_preset_at")),
        )

    async def get_workflow_version(
        self,
        workflow_id: str,
        version: int,
    ) -> tuple[StrategyStudioWorkflowDefinition, str | None, bool, str | None]:
        await self._ensure_workflow_version_schema()
        row = await self.fetch_one(
            """
            SELECT workflow_json, created_at, synced_to_preset, synced_to_preset_at
            FROM studio_workflow_versions
            WHERE workflow_id = ? AND version = ?
            """,
            (workflow_id, version),
        )
        if row is None:
            raise KeyError(workflow_id)
        payload = _parse_config_value(row.get("workflow_json"))
        workflow = StrategyStudioWorkflowDefinition.model_validate(payload)
        return (
            workflow,
            _normalize_timestamp(row.get("created_at")),
            bool(row.get("synced_to_preset")),
            _normalize_timestamp(row.get("synced_to_preset_at")),
        )

    async def list_workflow_versions(
        self,
        workflow_id: str,
        *,
        page: int,
        page_size: int,
        exclude_synced: bool,
    ) -> tuple[list[dict[str, Any]], int]:
        await self._ensure_workflow_version_schema()
        filters = ["workflow_id = ?"]
        params: list[Any] = [workflow_id]
        if exclude_synced:
            filters.append("COALESCE(synced_to_preset, 0) = 0")
        where_clause = " AND ".join(filters)
        count_row = await self.fetch_one(
            f"SELECT COUNT(*) AS total FROM studio_workflow_versions WHERE {where_clause}",
            tuple(params),
        )
        total = int((count_row or {}).get("total") or 0)
        offset = max(page - 1, 0) * page_size
        rows = await self.fetch_all(
            f"""
            SELECT version, created_at, synced_to_preset, synced_to_preset_at
            FROM studio_workflow_versions
            WHERE {where_clause}
            ORDER BY version DESC
            LIMIT ? OFFSET ?
            """,
            tuple([*params, page_size, offset]),
        )
        items = [
            {
                "version": int(row.get("version") or 0),
                "updatedAt": _normalize_timestamp(row.get("created_at")),
                "syncedToPreset": bool(row.get("synced_to_preset")),
                "syncedToPresetAt": _normalize_timestamp(row.get("synced_to_preset_at")),
            }
            for row in rows
        ]
        return items, total

    async def mark_workflow_version_synced(self, workflow_id: str, version: int) -> None:
        await self._ensure_workflow_version_schema()
        await self.execute(
            """
            UPDATE studio_workflow_versions
            SET synced_to_preset = 1, synced_to_preset_at = CURRENT_TIMESTAMP
            WHERE workflow_id = ? AND version = ?
            """,
            (workflow_id, version),
        )

    async def delete_workflow(self, workflow_id: str) -> bool:
        result = await self.execute(
            "DELETE FROM studio_workflow_definitions WHERE workflow_id = ?",
            (workflow_id,),
        )
        await self.execute(
            "DELETE FROM studio_workflow_versions WHERE workflow_id = ?",
            (workflow_id,),
        )
        return bool(getattr(result, "rowcount", 0))


class StrategyStudioBindingRepository(BaseRepository):
    async def load(self) -> tuple[dict[str, StrategyStudioBinding], str | None] | None:
        rows = await self.fetch_all(
            """
            SELECT workflow_id, strategy_id, strategy_template, signal_contract_json, status, updated_at
            FROM studio_workflow_publish_bindings
            ORDER BY updated_at DESC, workflow_id ASC
            """
        )
        if not rows:
            return None
        items: dict[str, StrategyStudioBinding] = {}
        updated_at: str | None = None
        for row in rows:
            signal_contract = _parse_config_value(row.get("signal_contract_json"))
            items[str(row["workflow_id"])] = StrategyStudioBinding(
                strategyId=row.get("strategy_id"),
                strategyName=signal_contract.get("strategyName"),
                templateId=row.get("strategy_template"),
                online=str(row.get("status") or "").strip().lower() == "online",
                lastSyncedAt=_normalize_timestamp(row.get("updated_at")),
            )
            if updated_at is None:
                updated_at = _normalize_timestamp(row.get("updated_at"))
        return items, updated_at

    async def save_binding(self, workflow_id: str, binding: StrategyStudioBinding) -> str:
        signal_contract_json = json.dumps(
            {
                "type": "trade_signal_batch",
                "channel": "strategy_studio.trade_signals",
                "strategyName": binding.strategy_name,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        await self.execute(
            """
            INSERT INTO studio_workflow_publish_bindings
            (binding_id, workflow_id, strategy_id, strategy_template, signal_contract_json, status, published_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON DUPLICATE KEY UPDATE
                strategy_id = VALUES(strategy_id),
                strategy_template = VALUES(strategy_template),
                signal_contract_json = VALUES(signal_contract_json),
                status = VALUES(status),
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                f"bind_{workflow_id}",
                workflow_id,
                binding.strategy_id,
                binding.template_id,
                signal_contract_json,
                "online" if binding.online else "offline",
            ),
        )
        row = await self.fetch_one(
            "SELECT updated_at FROM studio_workflow_publish_bindings WHERE workflow_id = ?",
            (workflow_id,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or datetime.now(UTC).isoformat()

    async def delete_binding(self, workflow_id: str) -> bool:
        result = await self.execute(
            "DELETE FROM studio_workflow_publish_bindings WHERE workflow_id = ?",
            (workflow_id,),
        )
        return bool(getattr(result, "rowcount", 0))


class StrategyStudioPresetRepository(_StrategyStudioJsonConfigRepository):
    def __init__(self, session_factory) -> None:
        super().__init__(
            session_factory,
            config_key=_DB_PRESET_CONFIG_KEY,
            description=_DB_PRESET_DESCRIPTION,
        )


class StrategyStudioWorkflowRunRepository(BaseRepository):
    async def load(self) -> tuple[dict[str, StrategyStudioWorkflowRunState], str | None] | None:
        rows = await self.fetch_all(
            """
            SELECT run_id, workflow_id, status, runtime_context_json, summary_json, output_artifact_id,
                   error_text, started_at, finished_at
            FROM studio_workflow_runs
            ORDER BY started_at DESC, run_id ASC
            """
        )
        if not rows:
            return None
        updated_at: str | None = None
        runs: dict[str, StrategyStudioWorkflowRunState] = {}
        node_rows = await self.fetch_all(
            """
            SELECT run_id, node_id, node_type, status, input_preview_json, output_preview_json,
                   error_text, started_at, finished_at, metrics_json
            FROM studio_workflow_run_nodes
            ORDER BY started_at ASC, id ASC
            """
        )
        grouped_nodes: dict[str, list[StrategyStudioWorkflowNodeRun]] = {}
        for row in node_rows:
            input_preview = _parse_config_value(row.get("input_preview_json"))
            output_preview = _parse_json_value(row.get("output_preview_json"))
            metrics = _parse_config_value(row.get("metrics_json"))
            grouped_nodes.setdefault(str(row["run_id"]), []).append(
                StrategyStudioWorkflowNodeRun(
                    nodeId=str(row["node_id"]),
                    nodeType=str(row["node_type"]),
                    status=str(row.get("status") or "completed"),
                    inputs=input_preview,
                    output=output_preview,
                    metrics=metrics,
                    error=row.get("error_text"),
                    durationMs=_coerce_float(metrics.get("durationMs")),
                    startedAt=_normalize_timestamp(row.get("started_at")),
                    finishedAt=_normalize_timestamp(row.get("finished_at")),
                )
            )
        for row in rows:
            runtime_context = _parse_config_value(row.get("runtime_context_json"))
            summary = _parse_json_value(row.get("summary_json"))
            run_id = str(row["run_id"])
            run = StrategyStudioWorkflowRunState(
                runId=run_id,
                workflowId=str(row["workflow_id"]),
                status=str(row.get("status") or "validated"),
                startedAt=_normalize_timestamp(row.get("started_at")) or datetime.now(UTC).isoformat(),
                finishedAt=_normalize_timestamp(row.get("finished_at")),
                outputNodeId=runtime_context.get("outputNodeId"),
                output=summary,
                nodeRuns=grouped_nodes.get(run_id, []),
                validationIssues=[],
                error=row.get("error_text"),
            )
            runs[run_id] = run
            if updated_at is None:
                updated_at = _normalize_timestamp(row.get("finished_at") or row.get("started_at"))
        return runs, updated_at

    async def save_run(self, run: StrategyStudioWorkflowRunState) -> str:
        runtime_context_json = json.dumps(
            {"outputNodeId": run.output_node_id},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        summary_json = json.dumps(run.output, ensure_ascii=False, separators=(",", ":"))
        await self.execute(
            """
            INSERT INTO studio_workflow_runs
            (run_id, workflow_id, workflow_version, status, trigger_type, runtime_context_json, summary_json,
             output_artifact_id, error_text, started_at, finished_at, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL)
            ON DUPLICATE KEY UPDATE
                status = VALUES(status),
                runtime_context_json = VALUES(runtime_context_json),
                summary_json = VALUES(summary_json),
                error_text = VALUES(error_text),
                finished_at = VALUES(finished_at)
            """,
            (
                run.run_id,
                run.workflow_id,
                1,
                run.status,
                "manual",
                runtime_context_json,
                summary_json,
                run.error,
                _to_sql_datetime(run.started_at),
                _to_sql_datetime(run.finished_at),
            ),
        )
        await self.execute(
            "DELETE FROM studio_workflow_run_nodes WHERE run_id = ?",
            (run.run_id,),
        )
        for index, node_run in enumerate(run.node_runs, start=1):
            metrics_payload = dict(node_run.metrics or {})
            metrics_payload["durationMs"] = node_run.duration_ms
            metrics_payload["order"] = index
            metrics_json = json.dumps(metrics_payload, ensure_ascii=False, separators=(",", ":"))
            await self.execute(
                """
                INSERT INTO studio_workflow_run_nodes
                (node_run_id, run_id, node_id, node_type, status, attempt, input_preview_json, output_preview_json,
                 input_artifact_id, output_artifact_id, metrics_json, error_text, started_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?)
                """,
                (
                    f"{run.run_id}:{node_run.node_id}",
                    run.run_id,
                    node_run.node_id,
                    node_run.node_type,
                    node_run.status,
                    1,
                    json.dumps(node_run.inputs, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(node_run.output, ensure_ascii=False, separators=(",", ":")),
                    metrics_json,
                    node_run.error,
                    _to_sql_datetime(node_run.started_at),
                    _to_sql_datetime(node_run.finished_at),
                ),
            )
        row = await self.fetch_one(
            "SELECT finished_at, started_at FROM studio_workflow_runs WHERE run_id = ?",
            (run.run_id,),
        )
        return _normalize_timestamp((row or {}).get("finished_at") or (row or {}).get("started_at")) or datetime.now(UTC).isoformat()

    async def delete_workflow_runs(self, workflow_id: str) -> None:
        run_rows = await self.fetch_all(
            "SELECT run_id FROM studio_workflow_runs WHERE workflow_id = ?",
            (workflow_id,),
        )
        for row in run_rows:
            await self.execute("DELETE FROM studio_workflow_run_nodes WHERE run_id = ?", (row["run_id"],))
        await self.execute("DELETE FROM studio_workflow_runs WHERE workflow_id = ?", (workflow_id,))


class StrategyStudioWorkspaceStore:
    def __init__(
        self,
        path: Path,
        *,
        repository: StrategyStudioWorkspaceRepository | None = None,
        defaults: StrategyStudioWorkspace | None = None,
        multi_workspace_enabled: bool = False,
    ) -> None:
        self._path = path
        self._repository = repository
        self._multi_workspace_enabled = multi_workspace_enabled
        default_workspace = defaults or StrategyStudioWorkspace()
        self._workspaces: dict[str, StrategyStudioWorkspace] = {
            default_workspace.workspace_id: default_workspace
        }
        self._selected_workspace_id = default_workspace.workspace_id
        self._updated_at: str | None = None
        self._loaded_from_file = False
        self._load_from_file()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    @property
    def selected_workspace_id(self) -> str | None:
        return self._selected_workspace_id

    async def initialize(self) -> None:
        if self._repository is None:
            return
        loaded = await self._repository.load()
        if loaded is not None:
            self._workspaces, self._selected_workspace_id, self._updated_at = loaded
            self._loaded_from_file = False
            self._ensure_selected_workspace()
            return
        if self._loaded_from_file:
            try:
                self._updated_at = await self._repository.save(
                    self._workspaces,
                    selected_workspace_id=self._selected_workspace_id,
                )
                self._loaded_from_file = False
            except Exception:
                LOGGER.exception("Failed to migrate Strategy Studio workspaces")

    def list_workspaces(self) -> StrategyStudioWorkspaceListResponse:
        items = [
            StrategyStudioWorkspaceSummary(
                workspaceId=workspace.workspace_id,
                ownerUserId=workspace.owner_user_id,
                tenantId=workspace.tenant_id,
                name=workspace.name,
                strategyName=workspace.strategy_name,
                boundStrategyId=workspace.binding.strategy_id,
                boundStrategyName=workspace.binding.strategy_name,
                online=bool(workspace.binding.online),
                updatedAt=self._updated_at,
            )
            for workspace in self._workspaces.values()
        ]
        items.sort(key=lambda item: item.strategy_name.lower())
        return StrategyStudioWorkspaceListResponse(
            items=items,
            selectedWorkspaceId=self._selected_workspace_id,
        )

    def list_workspace_models(self) -> list[StrategyStudioWorkspace]:
        return [workspace.model_copy(deep=True) for workspace in self._workspaces.values()]

    def get_workspace(self, workspace_id: str | None = None) -> StrategyStudioWorkspace:
        resolved_id = self._resolve_workspace_id(workspace_id)
        workspace = self._workspaces.get(resolved_id)
        if workspace is None:
            raise KeyError(resolved_id)
        return workspace.model_copy(deep=True)

    async def create_workspace(
        self,
        *,
        name: str | None = None,
        strategy_name: str | None = None,
    ) -> StrategyStudioWorkspaceResponse:
        if not self._multi_workspace_enabled and self._workspaces:
            workspace = self.get_workspace()
            if isinstance(name, str) and name.strip():
                workspace.name = name.strip()
            if isinstance(strategy_name, str) and strategy_name.strip():
                workspace.strategy_name = strategy_name.strip()
            return await self.save_workspace(workspace)
        workspace = StrategyStudioWorkspace()
        suffix = f"{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:6]}"
        workspace.workspace_id = f"strategy-studio-{suffix}"
        workspace.name = name.strip() if isinstance(name, str) and name.strip() else workspace.name
        if isinstance(strategy_name, str) and strategy_name.strip():
            workspace.strategy_name = strategy_name.strip()
        else:
            workspace.strategy_name = f"Strategy Studio {suffix}"
        self._workspaces[workspace.workspace_id] = workspace
        self._selected_workspace_id = workspace.workspace_id
        self._updated_at = await self._persist()
        return StrategyStudioWorkspaceResponse(workspace=workspace, updatedAt=self._updated_at)

    async def save_workspace(
        self,
        workspace: StrategyStudioWorkspace,
    ) -> StrategyStudioWorkspaceResponse:
        self._workspaces[workspace.workspace_id] = workspace
        self._selected_workspace_id = workspace.workspace_id
        self._updated_at = await self._persist()
        return StrategyStudioWorkspaceResponse(workspace=workspace, updatedAt=self._updated_at)

    async def delete_workspace(self, workspace_id: str) -> bool:
        if not self._multi_workspace_enabled:
            return False
        if workspace_id not in self._workspaces:
            return False
        del self._workspaces[workspace_id]
        if not self._workspaces:
            default_workspace = StrategyStudioWorkspace()
            self._workspaces[default_workspace.workspace_id] = default_workspace
        self._ensure_selected_workspace(preferred=None)
        self._updated_at = await self._persist()
        return True

    async def select_workspace(self, workspace_id: str) -> StrategyStudioWorkspaceResponse:
        self._selected_workspace_id = self._resolve_workspace_id(workspace_id)
        self._updated_at = await self._persist()
        return StrategyStudioWorkspaceResponse(
            workspace=self.get_workspace(self._selected_workspace_id),
            updatedAt=self._updated_at,
        )

    async def delete_workflow(self, workspace_id: str, workflow_id: str) -> bool:
        workspace = self.get_workspace(workspace_id)
        remaining = [item for item in workspace.workflow_definitions if item.workflow_id != workflow_id]
        if len(remaining) == len(workspace.workflow_definitions):
            return False
        workflow_runs = {
            run_id: run
            for run_id, run in workspace.workflow_runs.items()
            if run.workflow_id != workflow_id
        }
        workspace.workflow_definitions = remaining
        workspace.workflow_runs = workflow_runs
        if workspace.selected_workflow_id == workflow_id:
            workspace.selected_workflow_id = remaining[0].workflow_id if remaining else None
        await self.save_workspace(workspace)
        return True

    async def update_stage_run(
        self,
        workspace_id: str,
        *,
        node_id: str,
        state: Mapping[str, Any],
    ) -> StrategyStudioWorkspaceResponse:
        workspace = self.get_workspace(workspace_id)
        stage_runs = dict(workspace.stage_runs)
        stage_runs[node_id] = state  # type: ignore[assignment]
        workspace.stage_runs = stage_runs
        return await self.save_workspace(workspace)

    def _resolve_workspace_id(self, workspace_id: str | None) -> str:
        candidate = workspace_id or self._selected_workspace_id
        if candidate and candidate in self._workspaces:
            return candidate
        self._ensure_selected_workspace(preferred=candidate)
        if self._selected_workspace_id is None:
            raise KeyError("No Strategy Studio workspace available")
        return self._selected_workspace_id

    def _ensure_selected_workspace(self, *, preferred: str | None = None) -> None:
        if preferred and preferred in self._workspaces:
            self._selected_workspace_id = preferred
            return
        if self._selected_workspace_id in self._workspaces:
            return
        self._selected_workspace_id = next(iter(self._workspaces), None)

    async def _persist(self) -> str:
        self._ensure_selected_workspace()
        self._updated_at = datetime.now(UTC).isoformat()
        if self._repository is not None:
            self._updated_at = await self._repository.save(
                self._workspaces,
                selected_workspace_id=self._selected_workspace_id,
            )
        self._persist_to_file()
        return self._updated_at

    def _persist_to_file(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "selectedWorkspaceId": self._selected_workspace_id,
            "items": [workspace.model_dump(by_alias=True) for workspace in self._workspaces.values()],
            "updatedAt": self._updated_at,
        }
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _load_from_file(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            LOGGER.warning("Failed to load Strategy Studio workspaces from %s", self._path)
            return
        if not isinstance(payload, Mapping):
            return
        workspaces, selected_workspace_id = _decode_workspace_payload(payload)
        if workspaces:
            self._workspaces = workspaces
            self._selected_workspace_id = selected_workspace_id
            self._ensure_selected_workspace()
            self._loaded_from_file = True
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()


class StrategyStudioWorkflowDefinitionStore:
    def __init__(
        self,
        path: Path,
        *,
        repository: _StrategyStudioJsonConfigRepository | None = None,
        workspace_store: StrategyStudioWorkspaceStore | None = None,
    ) -> None:
        self._path = path
        self._repository = repository
        self._workspace_store = workspace_store
        self._items: dict[str, tuple[StrategyStudioWorkflowDefinition, str]] = {}
        self._selected_workflow_id: str | None = None
        self._updated_at: str | None = None
        self._loaded_from_file = False
        if self._workspace_store is None:
            self._load_from_file()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    @property
    def selected_workflow_id(self) -> str | None:
        return self._selected_workflow_id

    async def initialize(self) -> None:
        if self._repository is not None:
            if isinstance(self._repository, StrategyStudioWorkflowDefinitionRepository):
                loaded = await self._repository.load()
                if loaded is not None:
                    items, selected_workflow_id, updated_at = loaded
                    self._items = {
                        workflow.workflow_id: (workflow, source_workspace_id)
                        for workflow, source_workspace_id in items
                    }
                    self._selected_workflow_id = selected_workflow_id
                    self._updated_at = updated_at
                    if self._items:
                        return
            else:
                loaded = await self._repository.load()
                if loaded is not None:
                    items, updated_at = loaded
                    self._decode_payload(items)
                    self._updated_at = updated_at
                    if self._items:
                        return
        if not self._items and self._workspace_store is not None:
            for workspace in self._workspace_store.list_workspace_models():
                for workflow in workspace.workflow_definitions:
                    self._items[workflow.workflow_id] = (workflow, workspace.workspace_id)
                if workspace.selected_workflow_id:
                    self._selected_workflow_id = workspace.selected_workflow_id
        if not self._items:
            default_workspace = self._workspace_store.get_workspace() if self._workspace_store is not None else StrategyStudioWorkspace()
            for workflow in default_workspace.workflow_definitions:
                self._items[workflow.workflow_id] = (workflow, default_workspace.workspace_id)
            self._selected_workflow_id = default_workspace.selected_workflow_id
        self._ensure_selected_workflow()
        await self._persist()

    def list_items(self) -> list[tuple[StrategyStudioWorkflowDefinition, str]]:
        return [(workflow.model_copy(deep=True), source_workspace_id) for workflow, source_workspace_id in self._items.values()]

    def get_workflow(self, workflow_id: str | None = None) -> tuple[StrategyStudioWorkflowDefinition, str]:
        if workflow_id is not None:
            if workflow_id not in self._items:
                raise KeyError(workflow_id)
            resolved_id = workflow_id
        else:
            resolved_id = self._selected_workflow_id
        if not resolved_id or resolved_id not in self._items:
            self._ensure_selected_workflow()
            resolved_id = self._selected_workflow_id
        if not resolved_id or resolved_id not in self._items:
            raise KeyError(workflow_id or "workflow")
        workflow, source_workspace_id = self._items[resolved_id]
        return workflow.model_copy(deep=True), source_workspace_id

    async def save_workflow(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        source_workspace_id: str,
        record_version: bool = True,
    ) -> str:
        self._items[workflow.workflow_id] = (workflow.model_copy(deep=True), source_workspace_id)
        self._selected_workflow_id = workflow.workflow_id
        if isinstance(self._repository, StrategyStudioWorkflowDefinitionRepository):
            self._updated_at = await self._repository.save_workflow(
                workflow,
                source_workspace_id=source_workspace_id,
                record_version=record_version,
            )
            await self._repository.save_selected_workflow_id(self._selected_workflow_id)
            return self._updated_at
        return await self._persist()

    async def delete_workflow(self, workflow_id: str) -> bool:
        if workflow_id not in self._items:
            return False
        del self._items[workflow_id]
        if isinstance(self._repository, StrategyStudioWorkflowDefinitionRepository):
            await self._repository.delete_workflow(workflow_id)
            self._ensure_selected_workflow()
            await self._repository.save_selected_workflow_id(self._selected_workflow_id)
            self._updated_at = datetime.now(UTC).isoformat()
            return True
        self._ensure_selected_workflow()
        await self._persist()
        return True

    async def get_current_version_state(
        self,
        workflow_id: str,
    ) -> tuple[int | None, str | None, bool, str | None]:
        if isinstance(self._repository, StrategyStudioWorkflowDefinitionRepository):
            return await self._repository.get_current_version_state(workflow_id)
        if workflow_id not in self._items:
            raise KeyError(workflow_id)
        return 1, self._updated_at, False, None

    async def get_workflow_version(
        self,
        workflow_id: str,
        version: int,
    ) -> tuple[StrategyStudioWorkflowDefinition, str | None, bool, str | None]:
        if isinstance(self._repository, StrategyStudioWorkflowDefinitionRepository):
            return await self._repository.get_workflow_version(workflow_id, version)
        workflow, _ = self.get_workflow(workflow_id)
        if version != 1:
            raise KeyError(workflow_id)
        return workflow, self._updated_at, False, None

    async def list_workflow_versions(
        self,
        workflow_id: str,
        *,
        page: int,
        page_size: int,
        exclude_synced: bool,
    ) -> tuple[list[dict[str, Any]], int]:
        if isinstance(self._repository, StrategyStudioWorkflowDefinitionRepository):
            return await self._repository.list_workflow_versions(
                workflow_id,
                page=page,
                page_size=page_size,
                exclude_synced=exclude_synced,
            )
        if workflow_id not in self._items:
            raise KeyError(workflow_id)
        if exclude_synced:
            return ([{"version": 1, "updatedAt": self._updated_at, "syncedToPreset": False, "syncedToPresetAt": None}] if page == 1 else [], 1)
        return ([{"version": 1, "updatedAt": self._updated_at, "syncedToPreset": False, "syncedToPresetAt": None}] if page == 1 else [], 1)

    async def mark_workflow_version_synced(self, workflow_id: str, version: int) -> None:
        if isinstance(self._repository, StrategyStudioWorkflowDefinitionRepository):
            await self._repository.mark_workflow_version_synced(workflow_id, version)

    def _ensure_selected_workflow(self) -> None:
        if self._selected_workflow_id in self._items:
            return
        self._selected_workflow_id = next(iter(self._items), None)

    def _decode_payload(self, payload: Mapping[str, Any]) -> None:
        self._items = {}
        selected_workflow_id = payload.get("selectedWorkflowId")
        if isinstance(selected_workflow_id, str) and selected_workflow_id.strip():
            self._selected_workflow_id = selected_workflow_id.strip()
        items = payload.get("items")
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            raw_workflow = item.get("workflow")
            source_workspace_id = item.get("sourceWorkspaceId")
            if not isinstance(raw_workflow, Mapping) or not isinstance(source_workspace_id, str) or not source_workspace_id.strip():
                continue
            try:
                workflow = StrategyStudioWorkflowDefinition.model_validate(raw_workflow)
            except Exception:
                continue
            self._items[workflow.workflow_id] = (workflow, source_workspace_id.strip())

    async def _persist(self) -> str:
        self._ensure_selected_workflow()
        self._updated_at = datetime.now(UTC).isoformat()
        payload = {
            "selectedWorkflowId": self._selected_workflow_id,
            "items": [
                {
                    "workflow": workflow.model_dump(by_alias=True),
                    "sourceWorkspaceId": source_workspace_id,
                }
                for workflow, source_workspace_id in self._items.values()
            ],
            "updatedAt": self._updated_at,
        }
        if self._repository is not None:
            if isinstance(self._repository, StrategyStudioWorkflowDefinitionRepository):
                latest_updated_at: str | None = None
                for workflow, source_workspace_id in self._items.values():
                    latest_updated_at = await self._repository.save_workflow(
                        workflow,
                        source_workspace_id=source_workspace_id,
                    )
                self._updated_at = latest_updated_at or self._updated_at
            else:
                self._updated_at = await self._repository.save(payload)
            payload["updatedAt"] = self._updated_at
        if self._workspace_store is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._updated_at

    def _load_from_file(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            LOGGER.warning("Failed to load Strategy Studio workflows from %s", self._path)
            return
        if not isinstance(payload, Mapping):
            return
        self._decode_payload(payload)
        self._loaded_from_file = True
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()


class StrategyStudioBindingStore:
    def __init__(
        self,
        path: Path,
        *,
        repository: _StrategyStudioJsonConfigRepository | None = None,
        workspace_store: StrategyStudioWorkspaceStore | None = None,
    ) -> None:
        self._path = path
        self._repository = repository
        self._workspace_store = workspace_store
        self._bindings: dict[str, StrategyStudioBinding] = {}
        self._updated_at: str | None = None
        self._load_from_file()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    async def initialize(self, workflow_store: StrategyStudioWorkflowDefinitionStore) -> None:
        if self._repository is not None:
            if isinstance(self._repository, StrategyStudioBindingRepository):
                loaded = await self._repository.load()
                if loaded is not None:
                    items, updated_at = loaded
                    self._bindings = items
                    self._updated_at = updated_at
            else:
                loaded = await self._repository.load()
                if loaded is not None:
                    payload, updated_at = loaded
                    self._decode_payload(payload)
                    self._updated_at = updated_at
        if not self._bindings and self._workspace_store is not None:
            for workflow, source_workspace_id in workflow_store.list_items():
                workspace = self._workspace_store.get_workspace(source_workspace_id)
                self._bindings[workflow.workflow_id] = workspace.binding
        await self._persist()

    def get_binding(self, workflow_id: str) -> StrategyStudioBinding:
        return self._bindings.get(workflow_id, StrategyStudioBinding()).model_copy(deep=True)

    async def save_binding(self, workflow_id: str, binding: StrategyStudioBinding) -> str:
        self._bindings[workflow_id] = binding.model_copy(deep=True)
        return await self._persist()

    async def delete_binding(self, workflow_id: str) -> bool:
        if workflow_id not in self._bindings:
            return False
        del self._bindings[workflow_id]
        if isinstance(self._repository, StrategyStudioBindingRepository):
            await self._repository.delete_binding(workflow_id)
        await self._persist()
        return True

    def _decode_payload(self, payload: Mapping[str, Any]) -> None:
        self._bindings = {}
        items = payload.get("items")
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            workflow_id = item.get("workflowId")
            raw_binding = item.get("binding")
            if not isinstance(workflow_id, str) or not isinstance(raw_binding, Mapping):
                continue
            try:
                binding = StrategyStudioBinding.model_validate(raw_binding)
            except Exception:
                continue
            self._bindings[workflow_id] = binding

    async def _persist(self) -> str:
        self._updated_at = datetime.now(UTC).isoformat()
        payload = {
            "items": [
                {"workflowId": workflow_id, "binding": binding.model_dump(by_alias=True)}
                for workflow_id, binding in self._bindings.items()
            ],
            "updatedAt": self._updated_at,
        }
        if self._repository is not None:
            if isinstance(self._repository, StrategyStudioBindingRepository):
                latest_updated_at: str | None = None
                for workflow_id, binding in self._bindings.items():
                    latest_updated_at = await self._repository.save_binding(workflow_id, binding)
                self._updated_at = latest_updated_at or self._updated_at
            else:
                self._updated_at = await self._repository.save(payload)
            payload["updatedAt"] = self._updated_at
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._updated_at

    def _load_from_file(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            LOGGER.warning("Failed to load Strategy Studio bindings from %s", self._path)
            return
        if not isinstance(payload, Mapping):
            return
        self._decode_payload(payload)
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()


class StrategyStudioWorkflowRunStore:
    def __init__(
        self,
        path: Path,
        *,
        repository: _StrategyStudioJsonConfigRepository | None = None,
        workspace_store: StrategyStudioWorkspaceStore | None = None,
    ) -> None:
        self._path = path
        self._repository = repository
        self._workspace_store = workspace_store
        self._runs: dict[str, StrategyStudioWorkflowRunState] = {}
        self._updated_at: str | None = None
        self._load_from_file()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    async def initialize(self) -> None:
        if self._repository is not None:
            if isinstance(self._repository, StrategyStudioWorkflowRunRepository):
                loaded = await self._repository.load()
                if loaded is not None:
                    runs, updated_at = loaded
                    self._runs = runs
                    self._updated_at = updated_at
                    if self._runs:
                        return
            else:
                loaded = await self._repository.load()
                if loaded is not None:
                    payload, updated_at = loaded
                    self._decode_payload(payload)
                    self._updated_at = updated_at
                    if self._runs:
                        return
        if not self._runs and self._workspace_store is not None:
            for workspace in self._workspace_store.list_workspace_models():
                for run_id, run in workspace.workflow_runs.items():
                    self._runs[run_id] = run
        await self._persist()

    def list_runs(self, workflow_id: str | None = None) -> dict[str, StrategyStudioWorkflowRunState]:
        return {
            run_id: run.model_copy(deep=True)
            for run_id, run in self._runs.items()
            if workflow_id is None or run.workflow_id == workflow_id
        }

    def get_run(self, run_id: str) -> StrategyStudioWorkflowRunState:
        if run_id not in self._runs:
            raise KeyError(run_id)
        return self._runs[run_id].model_copy(deep=True)

    async def save_run(self, run: StrategyStudioWorkflowRunState) -> str:
        self._runs[run.run_id] = run.model_copy(deep=True)
        return await self._persist()

    async def delete_workflow_runs(self, workflow_id: str) -> None:
        self._runs = {run_id: run for run_id, run in self._runs.items() if run.workflow_id != workflow_id}
        if isinstance(self._repository, StrategyStudioWorkflowRunRepository):
            await self._repository.delete_workflow_runs(workflow_id)
        await self._persist()

    def _decode_payload(self, payload: Mapping[str, Any]) -> None:
        self._runs = {}
        items = payload.get("items")
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            try:
                run = StrategyStudioWorkflowRunState.model_validate(item)
            except Exception:
                continue
            self._runs[run.run_id] = run

    async def _persist(self) -> str:
        self._updated_at = datetime.now(UTC).isoformat()
        payload = {
            "items": [run.model_dump(by_alias=True) for run in self._runs.values()],
            "updatedAt": self._updated_at,
        }
        if self._repository is not None:
            if isinstance(self._repository, StrategyStudioWorkflowRunRepository):
                latest_updated_at: str | None = None
                for run in self._runs.values():
                    latest_updated_at = await self._repository.save_run(run)
                self._updated_at = latest_updated_at or self._updated_at
            else:
                self._updated_at = await self._repository.save(payload)
            payload["updatedAt"] = self._updated_at
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._updated_at

    def _load_from_file(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            LOGGER.warning("Failed to load Strategy Studio workflow runs from %s", self._path)
            return
        if not isinstance(payload, Mapping):
            return
        self._decode_payload(payload)
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()


class StrategyStudioPresetStore:
    def __init__(
        self,
        path: Path,
        *,
        repository: _StrategyStudioJsonConfigRepository | None = None,
    ) -> None:
        self._path = path
        self._repository = repository
        self._presets: dict[str, StrategyStudioPreset] = {}
        self._updated_at: str | None = None
        self._load_from_file()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    async def initialize(self) -> None:
        if self._repository is not None:
            loaded = await self._repository.load()
            if loaded is not None:
                payload, updated_at = loaded
                self._decode_payload(payload)
                self._updated_at = updated_at
        if not self._presets:
            self._seed_default_presets_from_json()
        await self._persist()

    def list_presets(self) -> list[StrategyStudioPreset]:
        return [item.model_copy(deep=True) for item in self._presets.values()]

    def get_preset(self, preset_id: str) -> StrategyStudioPreset:
        if preset_id not in self._presets:
            raise KeyError(preset_id)
        return self._presets[preset_id].model_copy(deep=True)

    async def save_preset(self, preset: StrategyStudioPreset) -> str:
        preset.updated_at = datetime.now(UTC).isoformat()
        self._presets[preset.preset_id] = preset.model_copy(deep=True)
        return await self._persist()

    async def delete_preset(self, preset_id: str) -> bool:
        if preset_id not in self._presets:
            return False
        self._presets.pop(preset_id, None)
        await self._persist()
        return True

    async def increment_install_count(self, preset_id: str) -> None:
        preset = self.get_preset(preset_id)
        preset.install_count += 1
        preset.updated_at = datetime.now(UTC).isoformat()
        self._presets[preset_id] = preset
        await self._persist()

    def _seed_default_presets_from_json(self) -> None:
        default_path = resolve_strategy_studio_preset_path()
        if not default_path.exists() or default_path == self._path:
            return
        try:
            payload = json.loads(default_path.read_text(encoding="utf-8"))
        except Exception:
            LOGGER.warning("Failed to load Strategy Studio default presets from %s", default_path)
            return
        if not isinstance(payload, Mapping):
            return
        self._decode_payload(payload)
        for preset in self._presets.values():
            if not preset.updated_at:
                preset.updated_at = datetime.now(UTC).isoformat()

    def _decode_payload(self, payload: Mapping[str, Any]) -> None:
        self._presets = {}
        items = payload.get("items")
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            try:
                preset = _preset_from_payload(item)
            except Exception:
                continue
            self._presets[preset.preset_id] = preset

    async def _persist(self) -> str:
        self._updated_at = datetime.now(UTC).isoformat()
        payload = {
            "items": [item.model_dump(by_alias=True) for item in self._presets.values()],
            "updatedAt": self._updated_at,
        }
        if self._repository is not None:
            self._updated_at = await self._repository.save(payload)
            payload["updatedAt"] = self._updated_at
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._updated_at

    def _load_from_file(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            LOGGER.warning("Failed to load Strategy Studio presets from %s", self._path)
            return
        if not isinstance(payload, Mapping):
            return
        self._decode_payload(payload)
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()


def resolve_strategy_studio_workspace_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("STRATEGY_STUDIO_WORKSPACE_PATH") or "data/strategy_studio/workspace.json"
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def resolve_strategy_studio_workflow_path(path_value: str | None = None) -> Path:
    candidate = (
        path_value
        or os.environ.get("STRATEGY_STUDIO_WORKFLOW_PATH")
        or os.environ.get("STRATEGY_STUDIO_WORKSPACE_PATH")
        or "data/strategy_studio/workspace.json"
    )
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def resolve_strategy_studio_binding_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("STRATEGY_STUDIO_BINDING_PATH") or "data/strategy_studio/bindings.json"
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def resolve_strategy_studio_run_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("STRATEGY_STUDIO_RUN_PATH") or "data/strategy_studio/runs.json"
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def resolve_strategy_studio_preset_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("STRATEGY_STUDIO_PRESET_PATH") or "data/strategy_studio/presets.json"
    path = Path(candidate)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    return path


def _parse_config_value(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def _parse_json_value(value: Any) -> Any:
    if isinstance(value, (Mapping, list)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return value


def _preset_from_payload(payload: Mapping[str, Any]) -> StrategyStudioPreset:
    candidate = payload.get("preset") if isinstance(payload.get("preset"), Mapping) else payload
    if not isinstance(candidate, Mapping):
        raise ValueError("invalid preset payload")
    lifecycle = candidate.get("lifecycle")
    normalized = dict(candidate)
    if not isinstance(lifecycle, Mapping):
        normalized["lifecycle"] = {}
    workflow = normalized.get("workflow")
    if isinstance(workflow, Mapping) and "workflowId" not in workflow and "workflow_id" not in workflow:
        preset_id = str(normalized.get("presetId") or normalized.get("preset_id") or normalized.get("id") or "").strip()
        workflow_name = str(normalized.get("name") or preset_id or "Preset Workflow").strip() or "Preset Workflow"
        normalized["workflow"] = {
            **dict(workflow),
            "workflowId": preset_id or f"preset-{uuid4().hex[:8]}",
            "name": workflow_name,
        }
    if "presetId" not in normalized and "preset_id" not in normalized:
        raw_id = normalized.get("id")
        if raw_id is not None:
            normalized["presetId"] = raw_id
    return StrategyStudioPreset.model_validate(normalized)


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _to_sql_datetime(value: Any) -> str | None:
    normalized = _normalize_timestamp(value)
    if not normalized:
        return None
    try:
        dt = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError:
        return normalized
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _decode_workspace_payload(
    payload: Mapping[str, Any],
) -> tuple[dict[str, StrategyStudioWorkspace], str | None]:
    items_payload = payload.get("items")
    workspaces: dict[str, StrategyStudioWorkspace] = {}
    selected_workspace_id = (
        str(payload.get("selectedWorkspaceId")).strip()
        if payload.get("selectedWorkspaceId") is not None
        else None
    )
    if isinstance(items_payload, list):
        for item in items_payload:
            if not isinstance(item, Mapping):
                continue
            try:
                workspace = StrategyStudioWorkspace.model_validate(item)
            except Exception:
                continue
            workspaces[workspace.workspace_id] = workspace
    else:
        workspace_payload = payload.get("workspace", payload)
        if isinstance(workspace_payload, Mapping):
            try:
                workspace = StrategyStudioWorkspace.model_validate(workspace_payload)
                workspaces[workspace.workspace_id] = workspace
                selected_workspace_id = workspace.workspace_id
            except Exception:
                pass
    return workspaces, selected_workspace_id


def _normalize_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None
