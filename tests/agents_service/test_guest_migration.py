from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agents_service.api import router
from src.agents_service.config import AgentsServiceSettings
from src.agents_service.repository import AgentChatSessionStore, AgentRunStore, AgentsRegistryStore
from src.agents_service.schemas import AgentChatSession
from src.agents_service.service import AgentsService


class _SessionRepository:
    def __init__(self) -> None:
        self.items: dict[str, AgentChatSession] = {}

    async def ensure_schema(self) -> None:
        return None

    async def load(self) -> None:
        return None

    async def save_session(self, session: AgentChatSession) -> str:
        self.items[session.session_id] = session.model_copy(deep=True)
        return session.updated_at

    async def delete_session(self, session_id: str) -> str:
        self.items.pop(session_id, None)
        return "2026-07-02T00:00:00+00:00"


@pytest.mark.asyncio
async def test_internal_admin_agents_guest_migration_route_updates_guest_sessions(tmp_path: Path) -> None:
    registry_store = AgentsRegistryStore(tmp_path / "agents.json")
    await registry_store.initialize()
    session_store = AgentChatSessionStore(tmp_path / "sessions.json", repository=_SessionRepository())
    await session_store.initialize()
    run_store = AgentRunStore(tmp_path / "runs.json")
    await run_store.initialize()

    guest_session = await session_store.create_session(
        agent_id="strategy_studio_agent",
        title="Guest session",
        context={"tenantId": "public-cloud", "userId": "guest"},
    )
    admin_session = await session_store.create_session(
        agent_id="strategy_studio_agent",
        title="Admin session",
        context={"tenantId": "tenant_admin", "userId": "user_admin"},
    )

    app = FastAPI()
    app.state.agents_service = AgentsService(
        AgentsServiceSettings(),
        registry_store=registry_store,
        session_store=session_store,
        run_store=run_store,
        llm_service=object(),  # type: ignore[arg-type]
    )
    app.include_router(router)

    client = TestClient(app)
    response = client.post(
        "/internal/admin/agents/guest-migration",
        json={"targetUserId": "user_admin", "targetTenantId": "tenant_admin"},
    )

    assert response.status_code == 200
    assert response.json()["migratedResources"] == {"sessions": 1}
    assert session_store.get_session(guest_session.session_id).context == {
        "tenantId": "tenant_admin",
        "userId": "user_admin",
    }
    assert session_store.get_session(admin_session.session_id).context == {
        "tenantId": "tenant_admin",
        "userId": "user_admin",
    }
