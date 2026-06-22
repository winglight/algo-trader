from __future__ import annotations

from src.agents_service.schemas import AgentChatSession, AgentMessage
from src.agents_service.service import AgentsService


def _session_with_pinescript_attachment() -> AgentChatSession:
    return AgentChatSession(
        sessionId="agent-session-test",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[
            AgentMessage(
                messageId="msg-1",
                role="user",
                content="Strategy description\nUse Tension Flow with BOS filter on NQ/MNQ.",
                attachments=[
                    {
                        "name": "pinescript.pine",
                        "content": "//@version=5\nindicator('Tension Flow')",
                        "mimeType": "text/x-pinescript",
                    },
                    {
                        "name": "pinescript(2).pine",
                        "content": "//@version=5\nindicator('Tension Flow')",
                        "mimeType": "text/x-pinescript",
                    }
                ],
                createdAt="2026-06-22T00:00:00Z",
            )
        ],
        state="awaiting_user_input",
        artifacts=[],
        context={},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )


def test_algorithm_attachment_is_not_duplicated_as_strategy_request_file() -> None:
    service = AgentsService.__new__(AgentsService)

    variables = service._build_llm_variables(_session_with_pinescript_attachment())  # noqa: SLF001

    assert variables["latest_user_request"].startswith("Strategy description")
    assert [item["name"] for item in variables["files"]] == ["pinescript.pine"]
    assert "strategy_request.md" not in variables["attachment_context_hint"]
    assert AgentsService._has_algorithm_attachment(variables) is True  # noqa: SLF001


def test_strategy_intent_builds_workflow_draft_payload() -> None:
    service = AgentsService.__new__(AgentsService)
    intent = {
        "summary": "Tension Flow BOS strategy",
        "market": {"symbols": ["MNQ"], "instrument": "futures"},
        "strategy": {"style": "trend", "direction": "long_only", "timeframe": "5m"},
        "rules": {"entry": ["Tension Flow and BOS agree"], "exit": ["RR box exit"], "risk": ["ATR stop"]},
        "constraints": {},
        "notes": [],
    }

    workflow = service._build_workflow_from_strategy_intent(intent, workflow_id="wf-test", name="Tension Flow")  # noqa: SLF001

    assert workflow["workflowId"] == "wf-test"
    assert workflow["name"] == "Tension Flow"
    assert workflow["runtimeSpecs"]["riskSpec"]
    assert workflow["runtimeSpecs"]["eeSpec"]["schemaVersion"] == "ee.v2"
    assert workflow["runtimeSpecs"]["orderSpec"]["schemaVersion"] == "order.v2"
    assert workflow["nodes"][0]["type"] == "source.market_bars"
    assert workflow["nodes"][0]["config"]["intent"] == intent


def test_generate_workflow_action_has_steps() -> None:
    service = AgentsService.__new__(AgentsService)

    steps = service._build_steps("generate_workflow")  # noqa: SLF001

    assert [step.step_id for step in steps] == [
        "load_intent",
        "generate_workflow",
        "validate_workflow",
        "save_workflow",
    ]
