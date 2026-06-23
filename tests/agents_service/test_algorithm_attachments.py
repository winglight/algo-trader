from __future__ import annotations

import json

import pytest

from src.agents_service.schemas import AgentChatSession, AgentMessage
from src.agents_service.schemas import AgentArtifact
from src.agents_service.service import AgentsService
from src.common.ee_engine import SUPPORTED_EE_RULE_IDS
from src.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_SCOPES, SUPPORTED_RUNTIME_RISK_RULE_TYPES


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
    service._workflow_schema = AgentsService._build_workflow_schema()  # noqa: SLF001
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
        "workflow_schema.json",
        "workflow_spec_summary.json",
    ]
    assert "strategy_intent_json" not in variables
    assert "workflow_generation_attachment_purpose" in variables
    assert "source.market_bars 或 input.market_bars" in variables["workflow_generation_hint"]
    assert "bars 输入" in variables["workflow_generation_hint"]
    assert "related_workflow.json" not in variables["workflow_generation_attachment_purpose"]
    assert "pinescript.pine" not in variables["attachment_context_hint"]
    assert "risk_ee_v2_operation_guide.md" not in variables["attachment_context_hint"]
    assert "strategy_studio_upgrade3.md" not in variables["attachment_context_hint"]
    schema_file = next(item for item in variables["files"] if item["name"] == "workflow_schema.json")
    schema = json.loads(schema_file["content"])
    node_schema = schema["properties"]["workflow"]["properties"]["nodes"]["items"]
    edge_schema = schema["properties"]["workflow"]["properties"]["edges"]["items"]
    risk_schema = schema["properties"]["workflow"]["properties"]["runtimeSpecs"]["properties"]["riskSpec"]
    ee_schema = schema["properties"]["workflow"]["properties"]["runtimeSpecs"]["properties"]["eeSpec"]
    order_schema = schema["properties"]["workflow"]["properties"]["runtimeSpecs"]["properties"]["orderSpec"]
    simulation_schema = schema["properties"]["workflow"]["properties"]["simulationSpec"]
    assert node_schema["required"] == ["nodeId", "type", "title", "enabled", "config"]
    assert {"required": ["nodeType"]} in node_schema["not"]["anyOf"]
    assert {"required": ["id"]} in node_schema["not"]["anyOf"]
    assert edge_schema["required"] == ["fromNodeId", "toNodeId", "toInputKey", "fromPath"]
    assert {"required": ["source"]} in edge_schema["not"]["anyOf"]
    assert {"required": ["target"]} in edge_schema["not"]["anyOf"]
    assert risk_schema["properties"]["mode"]["enum"] == ["strategy_first", "legacy_first", "global_only"]
    assert risk_schema["additionalProperties"] is False
    assert {"required": ["strategyRisk"]} in risk_schema["not"]["anyOf"]
    assert {"required": ["guards"]} in risk_schema["not"]["anyOf"]
    runtime_rule_schema = risk_schema["properties"]["rules"]["properties"]["preEntry"]["items"]
    assert runtime_rule_schema["properties"]["type"]["enum"] == sorted(SUPPORTED_RUNTIME_RISK_RULE_TYPES)
    assert runtime_rule_schema["required"] == ["type", "enabled", "params"]
    assert {"required": ["ruleId"]} in runtime_rule_schema["not"]["anyOf"]
    assert {"required": ["ruleType"]} in runtime_rule_schema["not"]["anyOf"]
    assert ee_schema["properties"]["mode"]["enum"] == ["strategy_first", "legacy_asset_only"]
    assert ee_schema["additionalProperties"] is False
    assert "fallbackPolicy" in ee_schema["required"]
    assert ee_schema["properties"]["fallbackPolicy"]["required"] == ["whenRuleUnsupported"]
    ee_rule_schema = (
        ee_schema["properties"]["strategyEESpec"]["properties"]["layers"]["properties"]["risk"]["items"]
    )
    assert ee_rule_schema["properties"]["ruleId"]["enum"] == sorted(SUPPORTED_EE_RULE_IDS)
    assert {"required": ["templates"]} in ee_schema["not"]["anyOf"]
    assert {"required": ["strategyExit"]} in ee_schema["not"]["anyOf"]
    assert order_schema["properties"]["schemaVersion"]["const"] == "order.v2"
    assert "exitProtection" in order_schema["required"]
    assert order_schema["properties"]["capabilities"]["properties"]["allowedOrderTypes"]["items"]["enum"] == ["MKT", "LMT"]
    assert simulation_schema["properties"]["schemaVersion"]["const"] == "simulation.v2"
    assert simulation_schema["required"] == ["schemaVersion", "enabled"]


def test_workflow_spec_summary_requires_market_bars_to_decision_flow() -> None:
    summary = AgentsService._build_workflow_spec_summary()  # noqa: SLF001
    graph_contract = summary["graphContract"]

    assert graph_contract["requiredFlow"] == "source.market_bars/input.market_bars -> decision node -> execution.trade_signal_batch"
    assert graph_contract["requiredMarketDataSourceNodeTypes"] == ["source.market_bars", "input.market_bars"]
    assert graph_contract["requiredMarketDataEdge"] == {
        "toNodeType": ["decision.coded_signal", "decision.signal_rule_engine"],
        "toInputKey": "bars",
        "preferredFromPath": "$.data.bars",
    }
    risk_rules = summary["runtimeSpecs"]["riskSpec"]["runtimeRules"]
    ee_rules = summary["runtimeSpecs"]["eeSpec"]["strategyEERules"]
    order_spec = summary["runtimeSpecs"]["orderSpec"]
    simulation_spec = summary["simulationSpec"]
    assert risk_rules["requiredRuleKey"] == "type"
    assert risk_rules["supportedRuleTypes"] == sorted(SUPPORTED_RUNTIME_RISK_RULE_TYPES)
    assert risk_rules["supportedRuleScopes"] == {
        rule_type: sorted(scopes) for rule_type, scopes in sorted(SUPPORTED_RUNTIME_RISK_RULE_SCOPES.items())
    }
    assert "environment_gate" in risk_rules["unsupportedExamples"]
    assert ee_rules["requiredRuleKey"] == "ruleId"
    assert ee_rules["supportedRuleIds"] == sorted(SUPPORTED_EE_RULE_IDS)
    assert "fixed_atr_hard_stop" in ee_rules["unsupportedExamples"]
    assert order_spec["schemaVersion"] == "order.v2"
    assert "exitProtection.execution" in order_spec["mustDeclare"]
    assert simulation_spec["schemaVersion"] == "simulation.v2"


def test_missing_workflow_context_is_optional_for_workflow_generation() -> None:
    service = AgentsService.__new__(AgentsService)
    session = _session_with_pinescript_attachment()

    assert service._try_extract_target_context(session, "workflow") is None  # noqa: SLF001


def test_workflow_revision_includes_schema_context_attachments() -> None:
    service = AgentsService.__new__(AgentsService)
    service._workflow_spec_summary = AgentsService._build_workflow_spec_summary()  # noqa: SLF001
    service._workflow_schema = AgentsService._build_workflow_schema()  # noqa: SLF001
    service._risk_ee_operation_guide = ""  # noqa: SLF001
    service._upgrade3_doc = ""  # noqa: SLF001

    variables = service._build_workflow_revision_llm_variables(  # noqa: SLF001
        _session_with_pinescript_attachment(),
        current_workflow={"workflowId": "wf-test", "nodes": [], "edges": []},
        workflow_id="wf-test",
        node_registry=[],
    )

    assert [item["name"] for item in variables["files"]] == [
        "pinescript.pine",
        "current_workflow.json",
        "node_registry.json",
        "workflow_schema.json",
        "workflow_spec_summary.json",
    ]
    assert "workflow_schema.json" in variables["revision_generation_hint"]
    assert "不得生成 mode=research" in variables["revision_generation_hint"]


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


class _MemorySessionStore:
    def __init__(self) -> None:
        self.session: AgentChatSession | None = None

    async def save_session(self, session: AgentChatSession) -> AgentChatSession:
        self.session = session
        return session


async def _noop_publish_session_update(session: AgentChatSession) -> None:
    return None


@pytest.mark.asyncio
async def test_invalid_workflow_json_in_draft_context_is_not_treated_as_strategy_intent() -> None:
    service = AgentsService.__new__(AgentsService)
    service._session_store = _MemorySessionStore()  # noqa: SLF001
    service._publish_session_update = _noop_publish_session_update  # noqa: SLF001
    session = AgentChatSession(
        sessionId="agent-session-draft-invalid",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="running",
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
    invalid_workflow_json = (
        '{"workflow":{"workflowId":"agent-draft-test","name":"Draft",'
        '"nodes":[{"nodeId":"decision","type":"decision.coded_signal","title":"Decision",'
        '"enabled":true,"config":{"sourceCode":"PARAMS = {"symbols": ["MNQ"]}"}}],'
        '"edges":[],"runtimeSpecs":{},"outputContract":{"type":"trade_signal_batch"}}}'
    )

    updated = await service._try_apply_manual_result(session, invalid_workflow_json)  # noqa: SLF001

    assert updated is not None
    assert updated.state == "running"
    assert "Workflow" in updated.messages[-1].content
    assert "不是合法 JSON" in updated.messages[-1].content
    assert "Strategy Intent" not in updated.messages[-1].content


@pytest.mark.asyncio
async def test_strategy_intent_json_is_manual_input_in_any_agent_state() -> None:
    service = AgentsService.__new__(AgentsService)
    captured: dict[str, str] = {}

    async def fake_apply_manual_strategy_intent(session: AgentChatSession, raw_content: str) -> AgentChatSession:
        captured["raw"] = raw_content
        session.state = "intent_ready"
        return session

    service._apply_manual_strategy_intent = fake_apply_manual_strategy_intent  # noqa: SLF001
    session = AgentChatSession(
        sessionId="agent-session-running-intent",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="running",
        artifacts=[],
        context={},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )
    intent_json = json.dumps(
        {
            "summary": "Manual Tension Flow intent",
            "market": {"symbols": ["MNQ"], "instrument": "futures"},
            "strategy": {"style": "trend", "direction": "long_short", "timeframe": "1m"},
            "rules": {"entry": ["closed bar BOS"], "exit": ["EE managed"], "risk": ["daily loss cap"]},
            "constraints": {"session": "09:29-11:00"},
            "notes": [],
        }
    )

    updated = await service._try_apply_manual_result(session, intent_json)  # noqa: SLF001

    assert updated is session
    assert updated.state == "intent_ready"
    assert captured["raw"] == intent_json


@pytest.mark.asyncio
async def test_generate_strategy_intent_command_body_prefers_manual_intent_json() -> None:
    service = AgentsService.__new__(AgentsService)
    captured: dict[str, str] = {}

    async def fake_try_apply_manual_result(session: AgentChatSession, content: str) -> AgentChatSession | None:
        captured["content"] = content
        session.state = "intent_ready"
        return session

    service._try_apply_manual_result = fake_try_apply_manual_result  # noqa: SLF001
    session = AgentChatSession(
        sessionId="agent-session-command-intent",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="awaiting_user_input",
        artifacts=[],
        context={"agentMode": "research-workflow"},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )
    intent_json = json.dumps(
        {
            "summary": "Manual Tension Flow intent",
            "market": {"symbols": ["MNQ"], "instrument": "futures"},
            "strategy": {"style": "trend", "direction": "long_short", "timeframe": "1m"},
            "rules": {"entry": ["closed bar BOS"], "exit": ["EE managed"], "risk": ["daily loss cap"]},
            "constraints": {"session": "09:29-11:00"},
            "notes": [],
        }
    )

    updated = await service._handle_command(session, f"/generate_strategy_intent\n\n{intent_json}")  # noqa: SLF001

    assert updated is session
    assert updated.state == "intent_ready"
    assert captured == {"content": intent_json}


@pytest.mark.asyncio
async def test_workflow_json_priority_is_preserved_in_workflow_draft_context() -> None:
    service = AgentsService.__new__(AgentsService)
    captured: dict[str, str] = {}

    async def fake_apply_manual_strategy_intent(session: AgentChatSession, raw_content: str) -> AgentChatSession:
        captured["path"] = "intent"
        return session

    async def fake_apply_manual_workflow_draft(session: AgentChatSession, workflow_payload: dict[str, object]) -> AgentChatSession:
        captured["path"] = "workflow"
        captured["workflowId"] = str(workflow_payload.get("workflowId"))
        session.state = "workflow_draft_ready"
        return session

    service._apply_manual_strategy_intent = fake_apply_manual_strategy_intent  # noqa: SLF001
    service._apply_manual_workflow_draft = fake_apply_manual_workflow_draft  # noqa: SLF001
    session = AgentChatSession(
        sessionId="agent-session-running-workflow",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="running",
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
    workflow_json = json.dumps({"workflow": {"workflowId": "agent-draft-test", "nodes": [], "edges": []}})

    updated = await service._try_apply_manual_result(session, workflow_json)  # noqa: SLF001

    assert updated is session
    assert updated.state == "workflow_draft_ready"
    assert captured == {"path": "workflow", "workflowId": "agent-draft-test"}


def test_prompt_node_registry_is_local_and_contains_trade_signal_contract() -> None:
    registry = AgentsService._build_prompt_node_registry()  # noqa: SLF001
    by_type = {item["nodeType"]: item for item in registry}

    trade_signal = by_type["execution.trade_signal_batch"]
    market_bars = by_type["source.market_bars"]

    assert "decision.coded_signal" in by_type
    assert by_type["decision.coded_signal"]["configSchema"]["required"] == ["sourceCode"]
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
