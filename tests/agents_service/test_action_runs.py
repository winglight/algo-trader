from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.agents_service.schemas import AgentActionRun, AgentChatSession, AgentRunEvent
from src.agents_service.service import AgentsService


class _FakeRunStore:
    def __init__(self) -> None:
        self.runs: dict[str, AgentActionRun] = {}
        self.events: dict[str, list[AgentRunEvent]] = {}

    def list_runs(self) -> list[AgentActionRun]:
        return [item.model_copy(deep=True) for item in self.runs.values()]

    def get_run(self, run_id: str) -> AgentActionRun:
        if run_id not in self.runs:
            raise KeyError(run_id)
        return self.runs[run_id].model_copy(deep=True)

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


class _FakeSessionStore:
    def __init__(self, session: AgentChatSession) -> None:
        self.session = session

    def get_session(self, session_id: str) -> AgentChatSession:
        if session_id != self.session.session_id:
            raise KeyError(session_id)
        return self.session.model_copy(deep=True)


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


def test_humanize_error_text_maps_llm_upstream_server_errors() -> None:
    assert (
        AgentsService._humanize_error_text(  # noqa: SLF001
            "Server error '500 Internal Server Error' for url 'http://192.168.50.70:8088/chat'"
        )
        == "LLM 上游服务返回 500，请检查模型服务日志、模型路由或请求处理进程"
    )
    assert (
        AgentsService._humanize_error_text(  # noqa: SLF001
            "Server error '522 <none>' for url 'https://ai.broyustudio.com/chat'"
        )
        == "LLM 上游网关连接超时 522，请检查模型服务是否可达、网关超时或服务负载"
    )
    assert (
        AgentsService._humanize_error_text("ReadTimeout")  # noqa: SLF001
        == "LLM 服务请求超时，请稍后重试或检查模型服务负载"
    )


@pytest.mark.asyncio
async def test_execute_action_run_records_read_timeout_as_a_user_facing_failure() -> None:
    service = AgentsService.__new__(AgentsService)
    run_store = _FakeRunStore()
    session = _build_session()
    run = AgentActionRun(
        runId="agent-run-timeout",
        sessionId=session.session_id,
        agentId=session.agent_id,
        actionId="generate_strategy_intent",
        status="queued",
        progress=0,
        steps=[],
        createdAt="2026-07-04T00:00:00Z",
        updatedAt="2026-07-04T00:00:00Z",
    )
    run_store.runs[run.run_id] = run
    service._run_store = run_store  # noqa: SLF001
    service._session_store = _FakeSessionStore(session)  # noqa: SLF001

    updates: list[tuple[str, str | None]] = []
    guidance: list[str] = []

    async def fake_update_run_state(
        current_run: AgentActionRun,
        *,
        status: str,
        error_message: str | None = None,
        **_kwargs: object,
    ) -> AgentActionRun:
        current_run.status = status
        current_run.error = error_message
        run_store.runs[current_run.run_id] = current_run.model_copy(deep=True)
        updates.append((status, error_message))
        return current_run

    async def fail_intent(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("ReadTimeout")

    async def fake_append_assistant_message(
        current_session: AgentChatSession,
        *,
        content: str,
        **_kwargs: object,
    ) -> AgentChatSession:
        guidance.append(content)
        return current_session

    service._update_run_state = fake_update_run_state  # noqa: SLF001
    service._execute_generate_strategy_intent = fail_intent  # noqa: SLF001
    service._append_assistant_message = fake_append_assistant_message  # noqa: SLF001
    service._build_contextual_actions = lambda _session: []  # noqa: SLF001

    await service._execute_action_run(run.run_id)  # noqa: SLF001

    assert updates[-1] == ("failed", "LLM 服务请求超时，请稍后重试或检查模型服务负载")
    assert "LLM 服务请求超时，请稍后重试或检查模型服务负载" in guidance[-1]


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


@pytest.mark.asyncio
async def test_retry_run_queues_same_action_from_failed_run() -> None:
    service = AgentsService.__new__(AgentsService)
    run_store = _FakeRunStore()
    session = _build_session()
    service._run_store = run_store  # noqa: SLF001
    service._session_store = _FakeSessionStore(session)  # noqa: SLF001
    service.settings = SimpleNamespace(strategy_studio_url="http://studio.test")  # noqa: SLF001

    started: list[str] = []
    published: list[tuple[str, str]] = []

    async def fake_publish_run_update(run: AgentActionRun, event: AgentRunEvent) -> None:
        published.append((run.run_id, event.kind))

    service._publish_run_update = fake_publish_run_update  # noqa: SLF001
    service._start_action_run = lambda run_id: started.append(run_id)  # noqa: SLF001

    failed = AgentActionRun(
        runId="agent-run-failed",
        sessionId=session.session_id,
        agentId=session.agent_id,
        actionId="modify_workflow",
        status="failed",
        progress=100,
        steps=[],
        createdAt="2026-07-04T00:00:00Z",
        updatedAt="2026-07-04T00:00:00Z",
        error="boom",
    )
    run_store.runs[failed.run_id] = failed

    retry = await service.retry_run(failed.run_id)

    assert retry.run_id != failed.run_id
    assert retry.session_id == failed.session_id
    assert retry.action_id == failed.action_id
    assert retry.status == "queued"
    assert started == [retry.run_id]
    assert published == [(retry.run_id, "run.created")]
