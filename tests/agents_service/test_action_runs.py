from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.agents_service.schemas import AgentActionRun, AgentChatSession, AgentRunEvent
from src.agents_service.service import AgentsService


class _FakeRunStore:
    def __init__(self) -> None:
        self.runs: dict[str, AgentActionRun] = {}
        self.events: dict[str, list[AgentRunEvent]] = {}

    async def save_run(self, run: AgentActionRun, events: list[AgentRunEvent]) -> AgentActionRun:
        self.runs[run.run_id] = run.model_copy(deep=True)
        self.events[run.run_id] = [event.model_copy(deep=True) for event in events]
        return self.runs[run.run_id]

    async def update_run(self, run: AgentActionRun) -> AgentActionRun:
        self.runs[run.run_id] = run.model_copy(deep=True)
        return self.runs[run.run_id]

    async def append_event(self, run_id: str, event: AgentRunEvent) -> AgentRunEvent:
        self.events.setdefault(run_id, []).append(event.model_copy(deep=True))
        return self.events[run_id][-1]


def _build_session() -> AgentChatSession:
    return AgentChatSession(
        sessionId="agent-session-test",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="awaiting_user_input",
        artifacts=[],
        context={},
        createdAt="2026-07-04T00:00:00Z",
        updatedAt="2026-07-04T00:00:00Z",
    )


@pytest.mark.asyncio
async def test_queue_action_run_returns_queued_run_without_terminal_credit_report() -> None:
    service = AgentsService.__new__(AgentsService)
    service._run_store = _FakeRunStore()  # noqa: SLF001
    service.settings = SimpleNamespace(strategy_studio_url="http://studio.test")  # noqa: SLF001
    service._active_run_for_session_action = lambda session_id, action_id: None  # noqa: SLF001

    published: list[tuple[str, str]] = []
    terminal_reports: list[tuple[str, str | None]] = []

    async def fake_publish_run_update(run: AgentActionRun, event: AgentRunEvent) -> None:
        published.append((run.status, event.kind))

    async def fake_report_credit_terminal_state(run: AgentActionRun, *, status: str, error: str | None) -> None:
        terminal_reports.append((status, error))

    service._publish_run_update = fake_publish_run_update  # noqa: SLF001
    service._report_credit_terminal_state = fake_report_credit_terminal_state  # noqa: SLF001

    run = await service._queue_action_run(_build_session(), "generate_strategy_intent")  # noqa: SLF001

    assert run.status == "queued"
    assert published == [("queued", "run.created")]
    assert terminal_reports == []


@pytest.mark.asyncio
async def test_update_run_state_reports_terminal_credit_once_on_failed_transition() -> None:
    service = AgentsService.__new__(AgentsService)
    service._run_store = _FakeRunStore()  # noqa: SLF001

    published: list[tuple[str, str]] = []
    terminal_reports: list[tuple[str, str | None]] = []

    async def fake_publish_run_update(run: AgentActionRun, event: AgentRunEvent) -> None:
        published.append((run.status, event.kind))

    async def fake_report_credit_terminal_state(run: AgentActionRun, *, status: str, error: str | None) -> None:
        terminal_reports.append((status, error))

    service._publish_run_update = fake_publish_run_update  # noqa: SLF001
    service._report_credit_terminal_state = fake_report_credit_terminal_state  # noqa: SLF001

    run = AgentActionRun(
        runId="agent-run-1",
        sessionId="agent-session-test",
        agentId="strategy_studio_agent",
        actionId="generate_workflow",
        status="running",
        progress=10,
        steps=[],
        createdAt="2026-07-04T00:00:00Z",
        updatedAt="2026-07-04T00:00:00Z",
    )

    await service._update_run_state(  # noqa: SLF001
        run,
        status="failed",
        progress=100,
        step_index=None,
        step_status=None,
        event_kind="run.failed",
        event_message="boom",
        error_message="boom",
    )
    await service._update_run_state(  # noqa: SLF001
        run,
        status="failed",
        progress=100,
        step_index=None,
        step_status=None,
        event_kind="run.failed",
        event_message="boom again",
        error_message="boom again",
    )

    assert published == [("failed", "run.failed"), ("failed", "run.failed")]
    assert terminal_reports == [("failed", "boom")]
