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
    StrategyStudioWorkspace,
    StrategyStudioWorkspaceListResponse,
    StrategyStudioWorkspaceResponse,
    StrategyStudioWorkspaceSummary,
)

LOGGER = logging.getLogger(__name__)

_DB_CONFIG_KEY = "strategy_studio.workspace"
_DB_DESCRIPTION = "Strategy Studio workspace configuration"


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


def resolve_strategy_studio_workspace_path(path_value: str | None = None) -> Path:
    candidate = path_value or os.environ.get("STRATEGY_STUDIO_WORKSPACE_PATH") or "data/strategy_studio/workspace.json"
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
