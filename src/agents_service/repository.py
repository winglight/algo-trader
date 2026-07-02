from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from src.database import BaseRepository

from .schemas import (
    AgentActionRun,
    AgentChatSession,
    AgentDefinition,
    AgentMessage,
    AgentRunEvent,
)

_DB_AGENT_REGISTRY_KEY = "agents_service.registry"
_DB_AGENT_REGISTRY_DESCRIPTION = "Agents service registry"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _parse_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return {}
    return {}


def _normalize_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    text = str(value).strip()
    return text or None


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
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")


class AgentsRegistryRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            "ALTER TABLE config MODIFY COLUMN config_value LONGTEXT NULL"
        )

    async def load(self) -> tuple[list[AgentDefinition], str | None] | None:
        row = await self.fetch_one(
            "SELECT config_value, updated_at FROM config WHERE config_key = ?",
            (_DB_AGENT_REGISTRY_KEY,),
        )
        if row is None:
            return None
        payload = _parse_json(row.get("config_value"))
        items = payload.get("items") if isinstance(payload, Mapping) else None
        agents: list[AgentDefinition] = []
        if isinstance(items, list):
            for item in items:
                try:
                    agents.append(AgentDefinition.model_validate(item))
                except Exception:
                    continue
        return agents, _normalize_timestamp(row.get("updated_at"))

    async def save(self, items: Mapping[str, AgentDefinition]) -> str:
        serialized = json.dumps(
            {"items": [item.model_dump(by_alias=True) for item in items.values()]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        result = await self.execute(
            "UPDATE config SET config_value = ?, description = ? WHERE config_key = ?",
            (serialized, _DB_AGENT_REGISTRY_DESCRIPTION, _DB_AGENT_REGISTRY_KEY),
        )
        if getattr(result, "rowcount", 0) == 0:
            await self.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (_DB_AGENT_REGISTRY_KEY, serialized, _DB_AGENT_REGISTRY_DESCRIPTION),
            )
        row = await self.fetch_one(
            "SELECT updated_at FROM config WHERE config_key = ?",
            (_DB_AGENT_REGISTRY_KEY,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or _now()


class AgentChatSessionRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS agents_chat_sessions (
                session_id VARCHAR(64) PRIMARY KEY,
                agent_id VARCHAR(128) NOT NULL,
                title VARCHAR(255) NOT NULL,
                state VARCHAR(64) NOT NULL,
                messages_json LONGTEXT NOT NULL,
                artifacts_json LONGTEXT NOT NULL,
                context_json LONGTEXT NOT NULL,
                created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
                KEY idx_agents_chat_sessions_updated_at (updated_at),
                KEY idx_agents_chat_sessions_agent_id (agent_id)
            )
            """
        )

    async def load(self) -> tuple[list[AgentChatSession], str | None] | None:
        rows = await self.fetch_all(
            """
            SELECT session_id, agent_id, title, state, messages_json, artifacts_json, context_json, created_at, updated_at
            FROM agents_chat_sessions
            ORDER BY updated_at DESC, session_id ASC
            """
        )
        if not rows:
            return None
        items: list[AgentChatSession] = []
        updated_at: str | None = None
        for row in rows:
            try:
                session = AgentChatSession(
                    sessionId=str(row.get("session_id") or ""),
                    agentId=str(row.get("agent_id") or ""),
                    title=str(row.get("title") or ""),
                    state=str(row.get("state") or "draft"),
                    messages=_parse_json(row.get("messages_json")) or [],
                    artifacts=_parse_json(row.get("artifacts_json")) or [],
                    context=_parse_json(row.get("context_json")) or {},
                    createdAt=_normalize_timestamp(row.get("created_at")) or _now(),
                    updatedAt=_normalize_timestamp(row.get("updated_at")) or _now(),
                )
            except Exception:
                continue
            items.append(session)
            if updated_at is None:
                updated_at = session.updated_at
        return items, updated_at

    async def save_session(self, session: AgentChatSession) -> str:
        await self.execute(
            """
            INSERT INTO agents_chat_sessions
            (session_id, agent_id, title, state, messages_json, artifacts_json, context_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                agent_id = VALUES(agent_id),
                title = VALUES(title),
                state = VALUES(state),
                messages_json = VALUES(messages_json),
                artifacts_json = VALUES(artifacts_json),
                context_json = VALUES(context_json),
                updated_at = VALUES(updated_at)
            """,
            (
                session.session_id,
                session.agent_id,
                session.title,
                session.state,
                json.dumps([item.model_dump(by_alias=True) for item in session.messages], ensure_ascii=False, separators=(",", ":")),
                json.dumps([item.model_dump(by_alias=True) for item in session.artifacts], ensure_ascii=False, separators=(",", ":")),
                json.dumps(session.context, ensure_ascii=False, separators=(",", ":")),
                _to_sql_datetime(session.created_at),
                _to_sql_datetime(session.updated_at),
            ),
        )
        row = await self.fetch_one(
            "SELECT updated_at FROM agents_chat_sessions WHERE session_id = ?",
            (session.session_id,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or session.updated_at

    async def delete_session(self, session_id: str) -> str:
        await self.execute(
            "DELETE FROM agents_chat_sessions WHERE session_id = ?",
            (session_id,),
        )
        return _now()


class AgentRunRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS agents_action_runs (
                run_id VARCHAR(64) PRIMARY KEY,
                session_id VARCHAR(64) NOT NULL,
                agent_id VARCHAR(128) NOT NULL,
                action_id VARCHAR(128) NOT NULL,
                status VARCHAR(32) NOT NULL,
                progress INT NOT NULL DEFAULT 0,
                steps_json LONGTEXT NOT NULL,
                created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
                started_at DATETIME(6) NULL,
                finished_at DATETIME(6) NULL,
                estimated_duration_ms INT NULL,
                error_text TEXT NULL,
                KEY idx_agents_action_runs_session_id (session_id),
                KEY idx_agents_action_runs_updated_at (updated_at)
            )
            """
        )
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS agents_run_events (
                event_id VARCHAR(64) PRIMARY KEY,
                run_id VARCHAR(64) NOT NULL,
                kind VARCHAR(128) NOT NULL,
                message_text TEXT NOT NULL,
                payload_json LONGTEXT NOT NULL,
                created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                KEY idx_agents_run_events_run_id (run_id),
                KEY idx_agents_run_events_created_at (created_at)
            )
            """
        )

    async def load(self) -> tuple[list[AgentActionRun], dict[str, list[AgentRunEvent]], str | None] | None:
        run_rows = await self.fetch_all(
            """
            SELECT run_id, session_id, agent_id, action_id, status, progress, steps_json,
                   created_at, updated_at, started_at, finished_at, estimated_duration_ms, error_text
            FROM agents_action_runs
            ORDER BY updated_at DESC, run_id ASC
            """
        )
        if not run_rows:
            return None
        event_rows = await self.fetch_all(
            """
            SELECT event_id, run_id, kind, message_text, payload_json, created_at
            FROM agents_run_events
            ORDER BY created_at ASC, event_id ASC
            """
        )
        events: dict[str, list[AgentRunEvent]] = {}
        for row in event_rows:
            try:
                event = AgentRunEvent(
                    eventId=str(row.get("event_id") or ""),
                    runId=str(row.get("run_id") or ""),
                    kind=str(row.get("kind") or ""),
                    message=str(row.get("message_text") or ""),
                    payload=_parse_json(row.get("payload_json")) or {},
                    createdAt=_normalize_timestamp(row.get("created_at")) or _now(),
                )
            except Exception:
                continue
            events.setdefault(event.run_id, []).append(event)
        runs: list[AgentActionRun] = []
        updated_at: str | None = None
        for row in run_rows:
            try:
                run = AgentActionRun(
                    runId=str(row.get("run_id") or ""),
                    sessionId=str(row.get("session_id") or ""),
                    agentId=str(row.get("agent_id") or ""),
                    actionId=str(row.get("action_id") or ""),
                    status=str(row.get("status") or "queued"),
                    progress=int(row.get("progress") or 0),
                    steps=_parse_json(row.get("steps_json")) or [],
                    createdAt=_normalize_timestamp(row.get("created_at")) or _now(),
                    updatedAt=_normalize_timestamp(row.get("updated_at")) or _now(),
                    startedAt=_normalize_timestamp(row.get("started_at")),
                    finishedAt=_normalize_timestamp(row.get("finished_at")),
                    estimatedDurationMs=row.get("estimated_duration_ms"),
                    error=row.get("error_text"),
                )
            except Exception:
                continue
            runs.append(run)
            if updated_at is None:
                updated_at = run.updated_at
        return runs, events, updated_at

    async def save_run(self, run: AgentActionRun, events: list[AgentRunEvent]) -> str:
        await self._upsert_run(run)
        await self.execute("DELETE FROM agents_run_events WHERE run_id = ?", (run.run_id,))
        for event in events:
            await self._insert_event(event)
        row = await self.fetch_one(
            "SELECT updated_at FROM agents_action_runs WHERE run_id = ?",
            (run.run_id,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or run.updated_at

    async def update_run(self, run: AgentActionRun) -> str:
        await self._upsert_run(run)
        row = await self.fetch_one(
            "SELECT updated_at FROM agents_action_runs WHERE run_id = ?",
            (run.run_id,),
        )
        return _normalize_timestamp(row.get("updated_at") if row else None) or run.updated_at

    async def append_event(self, event: AgentRunEvent) -> str:
        await self._insert_event(event)
        row = await self.fetch_one(
            "SELECT created_at FROM agents_run_events WHERE event_id = ?",
            (event.event_id,),
        )
        return _normalize_timestamp(row.get("created_at") if row else None) or event.created_at

    async def _upsert_run(self, run: AgentActionRun) -> None:
        await self.execute(
            """
            INSERT INTO agents_action_runs
            (run_id, session_id, agent_id, action_id, status, progress, steps_json, created_at, updated_at,
             started_at, finished_at, estimated_duration_ms, error_text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                session_id = VALUES(session_id),
                agent_id = VALUES(agent_id),
                action_id = VALUES(action_id),
                status = VALUES(status),
                progress = VALUES(progress),
                steps_json = VALUES(steps_json),
                updated_at = VALUES(updated_at),
                started_at = VALUES(started_at),
                finished_at = VALUES(finished_at),
                estimated_duration_ms = VALUES(estimated_duration_ms),
                error_text = VALUES(error_text)
            """,
            (
                run.run_id,
                run.session_id,
                run.agent_id,
                run.action_id,
                run.status,
                run.progress,
                json.dumps([item.model_dump(by_alias=True) for item in run.steps], ensure_ascii=False, separators=(",", ":")),
                _to_sql_datetime(run.created_at),
                _to_sql_datetime(run.updated_at),
                _to_sql_datetime(run.started_at),
                _to_sql_datetime(run.finished_at),
                run.estimated_duration_ms,
                run.error,
            ),
        )

    async def _insert_event(self, event: AgentRunEvent) -> None:
        await self.execute(
            """
            INSERT INTO agents_run_events (event_id, run_id, kind, message_text, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                kind = VALUES(kind),
                message_text = VALUES(message_text),
                payload_json = VALUES(payload_json),
                created_at = VALUES(created_at)
            """,
            (
                event.event_id,
                event.run_id,
                event.kind,
                event.message,
                json.dumps(event.payload, ensure_ascii=False, separators=(",", ":")),
                _to_sql_datetime(event.created_at),
            ),
        )


class AgentsRegistryStore:
    def __init__(self, path: Path, *, repository: AgentsRegistryRepository | None = None) -> None:
        self._path = path
        self._repository = repository
        self._items: dict[str, AgentDefinition] = {}
        self._updated_at: str | None = None

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    async def initialize(self) -> None:
        loaded = None
        if self._repository is not None:
            await self._repository.ensure_schema()
            loaded = await self._repository.load()
            if loaded is not None:
                items, self._updated_at = loaded
                self._items = {item.agent_id: item for item in items}
        if not self._items:
            now = _now()
            self._items = {
                "strategy_studio_agent": AgentDefinition(
                    agentId="strategy_studio_agent",
                    name="Strategy Studio Agent",
                    description="Generate and operate Strategy Studio workflows.",
                    status="enabled",
                    capabilities=[
                        "strategy_intent.generate",
                        "workflow.evaluate",
                        "workflow.modify",
                        "workflow.run",
                        "strategy.bind_draft",
                    ],
                    examples=[
                        "帮我创建一个 MNQ 5m 趋势 workflow，只做多，ADX>30，最多每天 3 笔。",
                        "基于 SPY 2m 的关键位回踩生成一个 0DTE 期权 workflow。",
                    ],
                    createdAt=now,
                    updatedAt=now,
                )
            }
        if self._repository is not None and loaded is None:
            self._updated_at = await self._repository.save(self._items)

    def list_agents(self) -> list[AgentDefinition]:
        return [item.model_copy(deep=True) for item in self._items.values()]

    def get_agent(self, agent_id: str) -> AgentDefinition:
        if agent_id not in self._items:
            raise KeyError(agent_id)
        return self._items[agent_id].model_copy(deep=True)


class AgentChatSessionStore:
    def __init__(self, path: Path, *, repository: AgentChatSessionRepository | None = None) -> None:
        self._path = path
        self._repository = repository
        self._items: dict[str, AgentChatSession] = {}
        self._updated_at: str | None = None

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    async def initialize(self) -> None:
        if self._repository is None:
            return
        await self._repository.ensure_schema()
        loaded = await self._repository.load()
        if loaded is not None:
            items, self._updated_at = loaded
            self._items = {item.session_id: item for item in items}
            return

    def list_sessions(self) -> list[AgentChatSession]:
        return sorted(
            (item.model_copy(deep=True) for item in self._items.values()),
            key=lambda item: item.updated_at,
            reverse=True,
        )

    def get_session(self, session_id: str) -> AgentChatSession:
        if session_id not in self._items:
            raise KeyError(session_id)
        return self._items[session_id].model_copy(deep=True)

    async def create_session(
        self,
        *,
        agent_id: str,
        title: str,
        initial_message: str | None = None,
        context: dict[str, object] | None = None,
    ) -> AgentChatSession:
        now = _now()
        messages: list[AgentMessage] = []
        if initial_message and initial_message.strip():
            messages.append(
                AgentMessage(
                    messageId=f"msg-{uuid4().hex[:10]}",
                    role="user",
                    content=initial_message.strip(),
                    createdAt=now,
                )
            )
        session = AgentChatSession(
            sessionId=f"agent-session-{uuid4().hex[:12]}",
            agentId=agent_id,
            title=title,
            messages=messages,
            state="draft",
            artifacts=[],
            context=dict(context or {}),
            createdAt=now,
            updatedAt=now,
        )
        self._items[session.session_id] = session
        await self._persist(session)
        return session.model_copy(deep=True)

    async def append_message(self, session_id: str, message: AgentMessage) -> AgentChatSession:
        session = self.get_session(session_id)
        session.messages.append(message)
        session.updated_at = message.created_at
        self._items[session_id] = session
        await self._persist(session)
        return session.model_copy(deep=True)

    async def save_session(self, session: AgentChatSession) -> AgentChatSession:
        self._items[session.session_id] = session.model_copy(deep=True)
        await self._persist(session)
        return session.model_copy(deep=True)

    async def migrate_guest_resources_to_admin(
        self,
        *,
        target_user_id: str,
        target_tenant_id: str,
    ) -> dict[str, int]:
        migrated_sessions = 0
        for session in list(self._items.values()):
            context = dict(session.context or {})
            user_id = str(context.get("userId") or context.get("user_id") or "").strip()
            tenant_id = str(context.get("tenantId") or context.get("tenant_id") or "").strip()
            if user_id != "guest" and tenant_id != "public-cloud":
                continue
            context["userId"] = target_user_id
            context["tenantId"] = target_tenant_id
            context.pop("user_id", None)
            context.pop("tenant_id", None)
            session.context = context
            session.updated_at = _now()
            self._items[session.session_id] = session
            await self._persist(session)
            migrated_sessions += 1
        return {"sessions": migrated_sessions}

    async def delete_session(self, session_id: str) -> str:
        if session_id not in self._items:
            raise KeyError(session_id)
        self._items.pop(session_id, None)
        if self._repository is not None:
            self._updated_at = await self._repository.delete_session(session_id)
            return self._updated_at
        raise RuntimeError("AgentChatSessionStore requires a repository-backed database")

    async def _persist(self, session: AgentChatSession) -> str:
        if self._repository is not None:
            self._updated_at = await self._repository.save_session(session)
            return self._updated_at
        raise RuntimeError("AgentChatSessionStore requires a repository-backed database")


class AgentRunStore:
    def __init__(self, path: Path, *, repository: AgentRunRepository | None = None) -> None:
        self._path = path
        self._repository = repository
        self._runs: dict[str, AgentActionRun] = {}
        self._events: dict[str, list[AgentRunEvent]] = {}
        self._updated_at: str | None = None

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    async def initialize(self) -> None:
        if self._repository is None:
            return
        await self._repository.ensure_schema()
        loaded = await self._repository.load()
        if loaded is not None:
            runs, events, self._updated_at = loaded
            self._runs = {item.run_id: item for item in runs}
            self._events = {run_id: [event.model_copy(deep=True) for event in items] for run_id, items in events.items()}
            return

    def list_runs(self) -> list[AgentActionRun]:
        return sorted(
            (item.model_copy(deep=True) for item in self._runs.values()),
            key=lambda item: item.updated_at,
            reverse=True,
        )

    def get_run(self, run_id: str) -> AgentActionRun:
        if run_id not in self._runs:
            raise KeyError(run_id)
        return self._runs[run_id].model_copy(deep=True)

    def list_events(self, run_id: str) -> list[AgentRunEvent]:
        return [item.model_copy(deep=True) for item in self._events.get(run_id, [])]

    async def save_run(self, run: AgentActionRun, events: list[AgentRunEvent]) -> AgentActionRun:
        self._runs[run.run_id] = run.model_copy(deep=True)
        self._events[run.run_id] = [item.model_copy(deep=True) for item in events]
        await self._persist_run(run.run_id)
        return run.model_copy(deep=True)

    async def update_run(self, run: AgentActionRun) -> AgentActionRun:
        self._runs[run.run_id] = run.model_copy(deep=True)
        await self._persist_run(run.run_id)
        return run.model_copy(deep=True)

    async def append_event(self, run_id: str, event: AgentRunEvent) -> AgentRunEvent:
        self._events.setdefault(run_id, []).append(event.model_copy(deep=True))
        await self._persist_event(run_id, event)
        return event.model_copy(deep=True)

    async def _persist_run(self, run_id: str) -> str:
        run = self._runs[run_id]
        if self._repository is not None:
            self._updated_at = await self._repository.save_run(run, self._events.get(run_id, []))
            return self._updated_at
        raise RuntimeError("AgentRunStore requires a repository-backed database")

    async def _persist_event(self, run_id: str, event: AgentRunEvent) -> str:
        if self._repository is not None:
            self._updated_at = await self._repository.append_event(event)
            return self._updated_at
        return await self._persist_run(run_id)
