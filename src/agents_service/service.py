from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from .config import AgentsServiceSettings
from .repository import AgentChatSessionStore, AgentRunStore, AgentsRegistryStore
from .schemas import (
    AgentActionRun,
    AgentActionTriggerResponse,
    AgentChatSession,
    AgentChatSessionCreateRequest,
    AgentChatSessionListResponse,
    AgentChatSessionMessageCreateRequest,
    AgentDefinition,
    AgentListResponse,
    AgentMessage,
    AgentRunEvent,
    AgentRunEventListResponse,
    AgentRunListResponse,
    AgentRunStep,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class AgentsService:
    def __init__(
        self,
        settings: AgentsServiceSettings,
        *,
        registry_store: AgentsRegistryStore,
        session_store: AgentChatSessionStore,
        run_store: AgentRunStore,
    ) -> None:
        self.settings = settings
        self._registry_store = registry_store
        self._session_store = session_store
        self._run_store = run_store

    def list_agents(self) -> AgentListResponse:
        return AgentListResponse(
            items=self._registry_store.list_agents(),
            updatedAt=self._registry_store.updated_at,
        )

    def get_agent(self, agent_id: str) -> AgentDefinition:
        return self._registry_store.get_agent(agent_id)

    def list_sessions(self) -> AgentChatSessionListResponse:
        return AgentChatSessionListResponse(
            items=self._session_store.list_sessions(),
            updatedAt=self._session_store.updated_at,
        )

    def get_session(self, session_id: str) -> AgentChatSession:
        return self._session_store.get_session(session_id)

    async def create_session(self, payload: AgentChatSessionCreateRequest) -> AgentChatSession:
        self._registry_store.get_agent(payload.agent_id)
        title = (
            payload.title.strip()
            if isinstance(payload.title, str) and payload.title.strip()
            else f"New {payload.agent_id}"
        )
        return await self._session_store.create_session(
            agent_id=payload.agent_id,
            title=title,
            initial_message=payload.initial_message,
        )

    async def append_message(
        self,
        session_id: str,
        payload: AgentChatSessionMessageCreateRequest,
    ) -> AgentChatSession:
        message = AgentMessage(
            messageId=f"msg-{uuid4().hex[:10]}",
            role=payload.role,
            content=payload.content.strip(),
            createdAt=_now(),
        )
        return await self._session_store.append_message(session_id, message)

    def list_runs(self) -> AgentRunListResponse:
        return AgentRunListResponse(
            items=self._run_store.list_runs(),
            updatedAt=self._run_store.updated_at,
        )

    def get_run(self, run_id: str) -> AgentActionRun:
        return self._run_store.get_run(run_id)

    def get_run_events(self, run_id: str) -> AgentRunEventListResponse:
        self._run_store.get_run(run_id)
        return AgentRunEventListResponse(items=self._run_store.list_events(run_id))

    async def trigger_action(self, session_id: str, action_id: str) -> AgentActionTriggerResponse:
        session = self._session_store.get_session(session_id)
        self._registry_store.get_agent(session.agent_id)
        now = _now()
        steps = self._build_steps(action_id)
        run = AgentActionRun(
            runId=f"agent-run-{uuid4().hex[:12]}",
            sessionId=session.session_id,
            agentId=session.agent_id,
            actionId=action_id,
            status="queued",
            progress=0,
            steps=steps,
            createdAt=now,
            updatedAt=now,
        )
        events = [
            AgentRunEvent(
                eventId=f"evt-{uuid4().hex[:10]}",
                runId=run.run_id,
                kind="run.created",
                message=f"Queued action {action_id} for {session.agent_id}",
                payload={
                    "sessionId": session.session_id,
                    "agentId": session.agent_id,
                    "strategyStudioUrl": self.settings.strategy_studio_url,
                },
                createdAt=now,
            )
        ]
        saved = await self._run_store.save_run(run, events)
        return AgentActionTriggerResponse(run=saved)

    def _build_steps(self, action_id: str) -> list[AgentRunStep]:
        templates: dict[str, list[tuple[str, str]]] = {
            "generate_strategy_intent": [
                ("parse_intent", "Parse user intent"),
                ("draft_artifact", "Draft strategy intent artifact"),
            ],
            "generate_preset_yaml": [
                ("parse_intent", "Parse user intent"),
                ("generate_preset_yaml", "Generate preset YAML"),
                ("prepare_review", "Prepare review package"),
            ],
            "create_workflow_from_preset": [
                ("load_preset", "Load preset"),
                ("prepare_parameters", "Resolve preset parameters"),
                ("call_strategy_studio", "Call Strategy Studio"),
            ],
        }
        items = templates.get(
            action_id,
            [
                ("prepare", "Prepare action"),
                ("queue", "Queue execution"),
            ],
        )
        return [
            AgentRunStep(stepId=step_id, title=title, status="pending")
            for step_id, title in items
        ]
