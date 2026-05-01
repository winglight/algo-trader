from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .schemas import (
    AgentActionRun,
    AgentChatSession,
    AgentDefinition,
    AgentMessage,
    AgentRunEvent,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class AgentsRegistryStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._items: dict[str, AgentDefinition] = {}
        self._updated_at: str | None = None
        self._load()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

    async def initialize(self) -> None:
        if not self._items:
            now = _now()
            self._items = {
                "strategy_studio_agent": AgentDefinition(
                    agentId="strategy_studio_agent",
                    name="Strategy Studio Agent",
                    description="Generate and operate Strategy Studio presets and workflows.",
                    status="enabled",
                    capabilities=[
                        "strategy_intent.generate",
                        "preset_yaml.generate",
                        "preset.validate",
                        "preset.import",
                        "workflow.from_preset",
                        "workflow.run",
                        "strategy.bind_draft",
                    ],
                    examples=[
                        "帮我创建一个 MNQ 5m 趋势 preset，只做多，ADX>30，最多每天 3 笔。",
                        "基于 SPY 2m 的关键位回踩生成一个 0DTE 期权 workflow。",
                    ],
                    createdAt=now,
                    updatedAt=now,
                )
            }
        await self._persist()

    def list_agents(self) -> list[AgentDefinition]:
        return [item.model_copy(deep=True) for item in self._items.values()]

    def get_agent(self, agent_id: str) -> AgentDefinition:
        if agent_id not in self._items:
            raise KeyError(agent_id)
        return self._items[agent_id].model_copy(deep=True)

    async def _persist(self) -> str:
        self._updated_at = _now()
        payload = {
            "items": [item.model_dump(by_alias=True) for item in self._items.values()],
            "updatedAt": self._updated_at,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._updated_at

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return
        items = payload.get("items")
        if isinstance(items, list):
            for item in items:
                try:
                    agent = AgentDefinition.model_validate(item)
                except Exception:
                    continue
                self._items[agent.agent_id] = agent
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()


class AgentChatSessionStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._items: dict[str, AgentChatSession] = {}
        self._updated_at: str | None = None
        self._load()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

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
            createdAt=now,
            updatedAt=now,
        )
        self._items[session.session_id] = session
        await self._persist()
        return session.model_copy(deep=True)

    async def append_message(self, session_id: str, message: AgentMessage) -> AgentChatSession:
        session = self.get_session(session_id)
        session.messages.append(message)
        session.updated_at = message.created_at
        self._items[session_id] = session
        await self._persist()
        return session.model_copy(deep=True)

    async def save_session(self, session: AgentChatSession) -> AgentChatSession:
        self._items[session.session_id] = session.model_copy(deep=True)
        await self._persist()
        return session.model_copy(deep=True)

    async def _persist(self) -> str:
        self._updated_at = _now()
        payload = {
            "items": [item.model_dump(by_alias=True) for item in self._items.values()],
            "updatedAt": self._updated_at,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._updated_at

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return
        items = payload.get("items")
        if isinstance(items, list):
            for item in items:
                try:
                    session = AgentChatSession.model_validate(item)
                except Exception:
                    continue
                self._items[session.session_id] = session
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()


class AgentRunStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._runs: dict[str, AgentActionRun] = {}
        self._events: dict[str, list[AgentRunEvent]] = {}
        self._updated_at: str | None = None
        self._load()

    @property
    def updated_at(self) -> str | None:
        return self._updated_at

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
        await self._persist()
        return run.model_copy(deep=True)

    async def update_run(self, run: AgentActionRun) -> AgentActionRun:
        self._runs[run.run_id] = run.model_copy(deep=True)
        await self._persist()
        return run.model_copy(deep=True)

    async def append_event(self, run_id: str, event: AgentRunEvent) -> AgentRunEvent:
        self._events.setdefault(run_id, []).append(event.model_copy(deep=True))
        await self._persist()
        return event.model_copy(deep=True)

    async def _persist(self) -> str:
        self._updated_at = _now()
        payload = {
            "runs": [item.model_dump(by_alias=True) for item in self._runs.values()],
            "events": {
                run_id: [item.model_dump(by_alias=True) for item in items]
                for run_id, items in self._events.items()
            },
            "updatedAt": self._updated_at,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return self._updated_at

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return
        runs = payload.get("runs")
        if isinstance(runs, list):
            for item in runs:
                try:
                    run = AgentActionRun.model_validate(item)
                except Exception:
                    continue
                self._runs[run.run_id] = run
        events = payload.get("events")
        if isinstance(events, dict):
            for run_id, items in events.items():
                if not isinstance(items, list):
                    continue
                self._events[run_id] = []
                for item in items:
                    try:
                        event = AgentRunEvent.model_validate(item)
                    except Exception:
                        continue
                    self._events[run_id].append(event)
        updated_at = payload.get("updatedAt")
        if isinstance(updated_at, str) and updated_at.strip():
            self._updated_at = updated_at.strip()
