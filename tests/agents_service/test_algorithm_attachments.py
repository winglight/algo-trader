from __future__ import annotations

from src.agents_service.schemas import AgentChatSession, AgentMessage
from src.agents_service.schemas import AgentArtifact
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
        "save_artifact",
    ]


def test_workflow_generation_uses_clean_context_attachments() -> None:
    service = AgentsService.__new__(AgentsService)
    service._workflow_spec_summary = AgentsService._build_workflow_spec_summary()  # noqa: SLF001
    intent = {
        "summary": "Tension Flow BOS strategy",
        "market": {"symbols": ["MNQ"], "instrument": "futures"},
        "strategy": {"style": "trend", "direction": "long_only", "timeframe": "5m"},
        "rules": {"entry": ["Tension Flow and BOS agree"], "exit": ["RR box exit"], "risk": ["ATR stop"]},
        "constraints": {},
        "notes": [],
    }
    node_registry = [
        {
            "nodeType": "execution.trade_signal_batch",
            "inputContracts": [{"key": "decision"}],
            "outputContract": {"type": "trade_signal_batch", "publishable": True},
        }
    ]

    variables = service._build_workflow_generation_llm_variables(  # noqa: SLF001
        _session_with_pinescript_attachment(),
        strategy_intent=intent,
        workflow_id="agent-draft-test",
        workflow_name="Tension Flow",
        node_registry=node_registry,
    )

    assert [item["name"] for item in variables["files"]] == [
        "strategy_intent.json",
        "node_registry.json",
        "workflow_spec_summary.json",
    ]
    assert "strategy_intent_json" not in variables
    assert "workflow_generation_attachment_purpose" in variables
    assert "related_workflow.json" not in variables["workflow_generation_attachment_purpose"]
    assert "pinescript.pine" not in variables["attachment_context_hint"]
    assert "risk_ee_v2_operation_guide.md" not in variables["attachment_context_hint"]
    assert "strategy_studio_upgrade3.md" not in variables["attachment_context_hint"]


def test_missing_workflow_context_is_optional_for_workflow_generation() -> None:
    service = AgentsService.__new__(AgentsService)
    session = _session_with_pinescript_attachment()

    assert service._try_extract_target_context(session, "workflow") is None  # noqa: SLF001


def test_workflow_json_is_recognized_during_workflow_draft_flow() -> None:
    service = AgentsService.__new__(AgentsService)
    session = AgentChatSession(
        sessionId="agent-session-draft",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="awaiting_manual_strategy_intent",
        artifacts=[
            AgentArtifact(
                artifactId="artifact-intent",
                type="strategy_intent",
                title="Strategy Intent",
                content={"summary": "intent"},
                metadata={},
                createdAt="2026-06-22T00:00:00Z",
            )
        ],
        context={},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )
    payload = {
        "workflow": {
            "workflowId": "agent-draft-test",
            "name": "Draft",
            "nodes": [],
            "edges": [],
        }
    }

    assert service._is_workflow_draft_input_context(session) is True  # noqa: SLF001
    assert service._extract_workflow_content(payload)["workflowId"] == "agent-draft-test"  # noqa: SLF001


def test_prompt_node_registry_is_local_and_contains_trade_signal_contract() -> None:
    registry = AgentsService._build_prompt_node_registry()  # noqa: SLF001
    by_type = {item["nodeType"]: item for item in registry}

    trade_signal = by_type["execution.trade_signal_batch"]
    market_bars = by_type["source.market_bars"]

    assert "decision.coded_signal" in by_type
    assert trade_signal["inputContracts"]["decision"]["expectedObjectTypes"] == ["decision_result", "trade_signal"]
    assert trade_signal["outputContract"]["publishable"] is True
    assert trade_signal["outputContract"]["type"] == "trade_signal_batch"
    assert market_bars["outputContract"]["primaryFromPath"] == "$.data.bars"
    assert "$.data.rows" in market_bars["outputContract"]["compatibleFromPaths"]


def test_generate_strategy_intent_command_body_is_latest_user_request() -> None:
    service = AgentsService.__new__(AgentsService)
    session = AgentChatSession(
        sessionId="agent-session-command",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[
            AgentMessage(
                messageId="msg-1",
                role="user",
                content="/generate_strategy_intent\n\nUse Tension Flow with BOS filter.",
                attachments=[],
                createdAt="2026-06-22T00:00:00Z",
            )
        ],
        state="awaiting_user_input",
        artifacts=[],
        context={},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )

    assert service._latest_user_request(session) == "Use Tension Flow with BOS filter."  # noqa: SLF001
