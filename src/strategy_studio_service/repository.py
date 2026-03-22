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
    StrategyStudioWorkflowTemplate,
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
_DB_TEMPLATE_CONFIG_KEY = "strategy_studio.workflow_templates"
_DB_TEMPLATE_DESCRIPTION = "Strategy Studio workflow templates"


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

    async def save_workflow(self, workflow: StrategyStudioWorkflowDefinition, *, source_workspace_id: str) -> str:
        existing = await self.fetch_one(
            "SELECT id, current_version FROM studio_workflow_definitions WHERE workflow_id = ?",
            (workflow.workflow_id,),
        )
        current_version = int(existing.get("current_version") or 0) + 1 if existing else 1
        workflow_json = json.dumps(workflow.model_dump(by_alias=True), ensure_ascii=False, separators=(",", ":"))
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
        await self.execute(
            """
            INSERT INTO studio_workflow_versions
            (workflow_id, version, workflow_json, change_note, created_by)
            VALUES (?, ?, ?, ?, NULL)
            """,
            (
                workflow.workflow_id,
                current_version,
                workflow_json,
                "autosave",
            ),
        )
        await self.execute(
            """
            INSERT INTO config (config_key, config_value, description)
            VALUES (?, ?, ?)
            ON DUPLICATE KEY UPDATE config_value = VALUES(config_value), description = VALUES(description)
            """,
            (
                "strategy_studio.workflow_selected",
                json.dumps({"selectedWorkflowId": workflow.workflow_id}, ensure_ascii=False, separators=(",", ":")),
                "Selected Strategy Studio workflow",
            ),
        )
        row = await self.fetch_one(
            "SELECT updated_at FROM studio_workflow_definitions WHERE workflow_id = ?",
            (workflow.workflow_id,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or datetime.now(UTC).isoformat()

    async def delete_workflow(self, workflow_id: str) -> bool:
        result = await self.execute(
            "DELETE FROM studio_workflow_definitions WHERE workflow_id = ?",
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


class StrategyStudioWorkflowTemplateRepository(BaseRepository):
    async def load(self) -> tuple[dict[str, StrategyStudioWorkflowTemplate], str | None] | None:
        rows = await self.fetch_all(
            """
            SELECT template_id, name, category, description, workflow_json, parameter_schema_json,
                   preview_image, author_name, version, installed_count, tags_json, updated_at
            FROM studio_workflow_templates
            ORDER BY updated_at DESC, template_id ASC
            """
        )
        if not rows:
            return None
        items: dict[str, StrategyStudioWorkflowTemplate] = {}
        updated_at: str | None = None
        for row in rows:
            workflow_payload = _parse_config_value(row.get("workflow_json"))
            parameter_schema = _parse_config_value(row.get("parameter_schema_json"))
            tags_payload = _parse_json_value(row.get("tags_json"))
            try:
                template = StrategyStudioWorkflowTemplate(
                    templateId=str(row["template_id"]),
                    name=str(row.get("name") or "Untitled Template"),
                    category=str(row.get("category") or "general"),
                    description=row.get("description"),
                    workflowJson=StrategyStudioWorkflowDefinition.model_validate(workflow_payload),
                    parameterSchema=parameter_schema,
                    previewImage=row.get("preview_image"),
                    author=row.get("author_name"),
                    version=str(row.get("version") or "1.0.0"),
                    installCount=int(row.get("installed_count") or 0),
                    tags=list(tags_payload) if isinstance(tags_payload, list) else [],
                )
            except Exception:
                continue
            items[template.template_id] = template
            if updated_at is None:
                updated_at = _normalize_timestamp(row.get("updated_at"))
        if not items:
            return None
        return items, updated_at

    async def save_template(self, template: StrategyStudioWorkflowTemplate) -> str:
        await self.execute(
            """
            INSERT INTO studio_workflow_templates
            (template_id, name, category, description, workflow_json, parameter_schema_json,
             preview_image, author_name, version, installed_count, tags_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                name = VALUES(name),
                category = VALUES(category),
                description = VALUES(description),
                workflow_json = VALUES(workflow_json),
                parameter_schema_json = VALUES(parameter_schema_json),
                preview_image = VALUES(preview_image),
                author_name = VALUES(author_name),
                version = VALUES(version),
                installed_count = VALUES(installed_count),
                tags_json = VALUES(tags_json),
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                template.template_id,
                template.name,
                template.category,
                template.description,
                json.dumps(template.workflow_json.model_dump(by_alias=True), ensure_ascii=False, separators=(",", ":")),
                json.dumps(template.parameter_schema, ensure_ascii=False, separators=(",", ":")),
                template.preview_image,
                template.author,
                template.version,
                template.install_count,
                json.dumps(template.tags, ensure_ascii=False, separators=(",", ":")),
            ),
        )
        row = await self.fetch_one(
            "SELECT updated_at FROM studio_workflow_templates WHERE template_id = ?",
            (template.template_id,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or datetime.now(UTC).isoformat()

    async def delete_template(self, template_id: str) -> bool:
        result = await self.execute(
            "DELETE FROM studio_workflow_templates WHERE template_id = ?",
            (template_id,),
        )
        return bool(getattr(result, "rowcount", 0))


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
    ) -> None:
        self._path = path
        self._repository = repository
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
        if not remaining:
            return await self.delete_workspace(workspace_id)
        workflow_runs = {
            run_id: run
            for run_id, run in workspace.workflow_runs.items()
            if run.workflow_id != workflow_id
        }
        workspace.workflow_definitions = remaining
        workspace.workflow_runs = workflow_runs
        if workspace.selected_workflow_id == workflow_id:
            workspace.selected_workflow_id = remaining[0].workflow_id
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
    ) -> str:
        self._items[workflow.workflow_id] = (workflow.model_copy(deep=True), source_workspace_id)
        self._selected_workflow_id = workflow.workflow_id
        return await self._persist()

    async def delete_workflow(self, workflow_id: str) -> bool:
        if workflow_id not in self._items:
            return False
        del self._items[workflow_id]
        if isinstance(self._repository, StrategyStudioWorkflowDefinitionRepository):
            await self._repository.delete_workflow(workflow_id)
        self._ensure_selected_workflow()
        await self._persist()
        return True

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


class StrategyStudioWorkflowTemplateStore:
    def __init__(
        self,
        path: Path,
        *,
        repository: _StrategyStudioJsonConfigRepository | None = None,
        workflow_store: StrategyStudioWorkflowDefinitionStore | None = None,
    ) -> None:
        self._path = path
        self._repository = repository
        self._workflow_store = workflow_store
        self._templates: dict[str, StrategyStudioWorkflowTemplate] = {}
        self._updated_at: str | None = None
        self._load_from_file()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    async def initialize(self) -> None:
        if self._repository is not None:
            if isinstance(self._repository, StrategyStudioWorkflowTemplateRepository):
                loaded = await self._repository.load()
                if loaded is not None:
                    self._templates, self._updated_at = loaded
            else:
                loaded = await self._repository.load()
                if loaded is not None:
                    payload, updated_at = loaded
                    self._decode_payload(payload)
                    self._updated_at = updated_at
        if not self._templates and self._workflow_store is not None:
            self._seed_default_templates()
        await self._persist()

    def list_templates(self) -> list[StrategyStudioWorkflowTemplate]:
        return [item.model_copy(deep=True) for item in self._templates.values()]

    def get_template(self, template_id: str) -> StrategyStudioWorkflowTemplate:
        if template_id not in self._templates:
            raise KeyError(template_id)
        return self._templates[template_id].model_copy(deep=True)

    async def save_template(self, template: StrategyStudioWorkflowTemplate) -> str:
        self._templates[template.template_id] = template.model_copy(deep=True)
        return await self._persist()

    async def increment_install_count(self, template_id: str) -> None:
        template = self.get_template(template_id)
        template.install_count += 1
        self._templates[template_id] = template
        await self._persist()

    def _seed_default_templates(self) -> None:
        if self._workflow_store is None:
            return
        for workflow, _source_workspace_id in self._workflow_store.list_items():
            if workflow.workflow_id != "trend-tracker-v1":
                continue
            self._templates["tpl_trend_tracker"] = StrategyStudioWorkflowTemplate(
                templateId="tpl_trend_tracker",
                name="Trend Tracker",
                category="signal",
                description="趋势跟踪信号模板，输出 trade_signal_batch。",
                workflowJson=workflow,
                parameterSchema={
                    "fields": [
                        {"name": "symbol", "label": "Symbol", "component": "text", "default": workflow.execution_profile.symbol or "MNQ"},
                        {"name": "timeframe", "label": "Timeframe", "component": "select", "options": ["1m", "5m", "15m", "1h", "1d"], "default": workflow.execution_profile.timeframe or "5m"},
                        {"name": "duration", "label": "Duration", "component": "duration_input", "default": workflow.execution_profile.duration or "30d"},
                    ]
                },
                author="system",
                version="1.0.0",
                tags=["signal", "trend", "starter"],
            )

    def _decode_payload(self, payload: Mapping[str, Any]) -> None:
        self._templates = {}
        items = payload.get("items")
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            try:
                template = StrategyStudioWorkflowTemplate.model_validate(item)
            except Exception:
                continue
            self._templates[template.template_id] = template

    async def _persist(self) -> str:
        self._updated_at = datetime.now(UTC).isoformat()
        payload = {
            "items": [item.model_dump(by_alias=True) for item in self._templates.values()],
            "updatedAt": self._updated_at,
        }
        if self._repository is not None:
            if isinstance(self._repository, StrategyStudioWorkflowTemplateRepository):
                latest_updated_at: str | None = None
                for template in self._templates.values():
                    latest_updated_at = await self._repository.save_template(template)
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
            LOGGER.warning("Failed to load Strategy Studio templates from %s", self._path)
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
    candidate = path_value or os.environ.get("STRATEGY_STUDIO_WORKFLOW_PATH") or "data/strategy_studio/workflows.json"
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


def resolve_strategy_studio_template_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("STRATEGY_STUDIO_TEMPLATE_PATH") or "data/strategy_studio/templates.json"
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
