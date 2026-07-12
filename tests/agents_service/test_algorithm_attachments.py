from __future__ import annotations

import asyncio
import json

import pytest

from src.agents_service.schemas import AgentActionRun, AgentChatSession, AgentMessage, AgentRunEvent, AgentRunStep
from src.agents_service.schemas import AgentArtifact
from src.agents_service.config import AgentsServiceSettings
from src.agents_service.service import AgentsService
from src.common.discovery import ServiceDiscovery, ServiceInstance
from src.common.ee_engine import SUPPORTED_EE_RULE_IDS
from src.common.node_semantics_registry import UNIMPLEMENTED_RISK_SPEC_SETTINGS
from src.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_SCOPES, SUPPORTED_RUNTIME_RISK_RULE_TYPES


def _schema_has_string_description(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            (key == "description" and isinstance(item, str)) or _schema_has_string_description(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_schema_has_string_description(item) for item in value)
    return False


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


def _session_with_workflow_command(
    content: str,
    attachments: list[dict[str, str]] | None = None,
    *,
    agent_mode: str = "modify-workflow",
) -> AgentChatSession:
    return AgentChatSession(
        sessionId="agent-session-workflow-command",
        agentId="strategy_studio_agent",
        title="Workflow Command",
        messages=[
            AgentMessage(
                messageId="msg-workflow-command",
                role="user",
                content=content,
                attachments=attachments or [],
                createdAt="2026-06-22T00:00:00Z",
            )
        ],
        state="awaiting_user_input",
        artifacts=[],
        context={"agentMode": agent_mode},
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


def test_long_strategy_idea_is_sent_as_an_attachment() -> None:
    service = AgentsService.__new__(AgentsService)
    long_idea = "Momentum breakout rules. " * 30
    session = _session_with_workflow_command(
        f"/generate_strategy_intent\n\n{long_idea}",
        agent_mode="research-workflow",
    )

    variables = service._build_llm_variables(session)  # noqa: SLF001

    assert variables["latest_user_request"] == (
        "完整 research idea 描述见附件 `idea_description.txt`；该附件是本轮意图分析的权威正文。"
    )
    idea_attachment = next(item for item in variables["files"] if item["name"] == "idea_description.txt")
    assert idea_attachment["content"] == long_idea.strip()
    assert "idea_description.txt" in variables["attachment_context_hint"]
    assert "完整内容见附件" in variables["conversation"]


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
    assert workflow["origin"]["sourceType"] == "agent_generated"


def test_workflow_draft_session_metadata_includes_research_context() -> None:
    service = AgentsService.__new__(AgentsService)
    session = AgentChatSession(
        sessionId="agent-session-research",
        agentId="strategy_studio_agent",
        title="Research Workflow",
        messages=[],
        state="workflow_draft_ready",
        artifacts=[],
        context={
            "researchIdea": {
                "sourceId": "src_idea_123",
                "sourceType": "youtube",
                "title": "Idea title",
                "url": "https://example.com/idea",
            },
            "workflow": {
                "workflowId": "wf-existing-123",
            },
        },
        createdAt="2026-07-04T00:00:00Z",
        updatedAt="2026-07-04T00:00:00Z",
    )

    metadata = service._workflow_draft_session_metadata(session)  # noqa: SLF001

    assert metadata == {
        "researchSourceId": "src_idea_123",
        "researchSourceType": "youtube",
        "researchSourceTitle": "Idea title",
        "researchSourceUrl": "https://example.com/idea",
        "linkedWorkflowId": "wf-existing-123",
    }


def test_build_workflow_from_strategy_intent_replaces_placeholder_timeframe() -> None:
    service = AgentsService.__new__(AgentsService)
    intent = {
        "summary": "Placeholder timeframe strategy",
        "market": {"symbols": ["MNQ"]},
        "strategy": {"timeframe": "chart_timeframe"},
        "rules": {},
    }

    workflow = service._build_workflow_from_strategy_intent(intent, workflow_id="wf-timeframe", name="Timeframe")  # noqa: SLF001

    assert workflow["executionProfile"]["timeframe"] == "5m"
    assert workflow["universeSpec"]["primaryTimeframe"] == "5m"
    assert workflow["nodes"][0]["config"]["timeframe"] == "5m"
    assert workflow["dataSubscriptionSpec"]["subscriptions"][0]["timeframe"] == "5m"


def test_agent_workflow_draft_normalization_rewrites_invalid_strategy_intent_origin() -> None:
    service = AgentsService.__new__(AgentsService)

    workflow = service._normalize_workflow_draft_payload(  # noqa: SLF001
        {
            "workflowId": "wrong",
            "name": "Draft",
            "origin": {"sourceType": "strategy_intent"},
            "metadata": {"existing": True},
            "nodes": [],
            "edges": [],
        },
        workflow_id="agent-draft-fixed",
        origin_source_type="agent_generated",
        metadata={"generatedFrom": "strategy_intent"},
    )

    assert workflow["workflowId"] == "agent-draft-fixed"
    assert workflow["origin"]["sourceType"] == "agent_generated"
    assert workflow["metadata"]["existing"] is True
    assert workflow["metadata"]["generatedFrom"] == "strategy_intent"


def test_agent_workflow_draft_normalization_strips_removed_metadata_keys() -> None:
    service = AgentsService.__new__(AgentsService)

    workflow = service._normalize_workflow_draft_payload(  # noqa: SLF001
        {
            "workflowId": "wrong",
            "name": "Draft",
            "metadata": {
                "sourceWorkspaceId": None,
                "sourceWorkspace": "legacy",
                "source_workspace_id": "legacy",
                "source_workspace": "legacy",
                "generatedFrom": "legacy_import",
            },
            "nodes": [],
            "edges": [],
        },
        workflow_id="agent-draft-fixed",
        origin_source_type="agent_generated",
        metadata={"generatedFromAgent": True},
    )

    assert workflow["metadata"] == {
        "generatedFrom": "legacy_import",
        "generatedFromAgent": True,
    }


def test_agent_workflow_draft_normalization_rewrites_signal_rule_engine_bars_edge() -> None:
    service = AgentsService.__new__(AgentsService)

    workflow = service._normalize_workflow_draft_payload(  # noqa: SLF001
        {
            "workflowId": "agent-draft-bad-edge",
            "name": "Liquidity Draft",
            "nodes": [
                {
                    "nodeId": "market_bars",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "enabled": True,
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
                {
                    "nodeId": "liquidity_signal_rules",
                    "type": "decision.signal_rule_engine",
                    "title": "Liquidity Signal Rules",
                    "enabled": True,
                    "config": {},
                },
            ],
            "edges": [
                {
                    "fromNodeId": "market_bars",
                    "toNodeId": "liquidity_signal_rules",
                    "toInputKey": "bars",
                    "fromPath": "$.data.bars",
                }
            ],
        },
        workflow_id="agent-draft-bad-edge",
        origin_source_type="agent_generated",
    )

    nodes_by_id = {node["nodeId"]: node for node in workflow["nodes"]}
    assert nodes_by_id["market_bars_features"]["type"] == "feature.indicator_pack"
    assert workflow["edges"] == [
        {
            "fromNodeId": "market_bars",
            "toNodeId": "market_bars_features",
            "toInputKey": "bars",
            "fromPath": "$.data.bars",
        },
        {
            "fromNodeId": "market_bars_features",
            "toNodeId": "liquidity_signal_rules",
            "toInputKey": "features",
            "fromPath": "$",
        },
    ]


def test_agent_workflow_draft_normalization_syncs_primary_timeframe_from_market_bars() -> None:
    service = AgentsService.__new__(AgentsService)

    workflow = service._normalize_workflow_draft_payload(  # noqa: SLF001
        {
            "workflowId": "agent-draft-timeframe",
            "name": "Timeframe Draft",
            "executionProfile": {"timeframe": "chart_timeframe"},
            "universeSpec": {"symbols": ["MNQ"], "primaryTimeframe": "chart_timeframe"},
            "dataSubscriptionSpec": {
                "subscriptions": [
                    {"subscriptionId": "bars:MNQ:1h", "symbol": "MNQ", "stream": "bars", "timeframe": "1h"}
                ]
            },
            "nodes": [
                {
                    "nodeId": "bars_1h",
                    "type": "source.market_bars",
                    "title": "1H Bars",
                    "config": {"symbol": "MNQ", "timeframe": "1h"},
                },
                {
                    "nodeId": "bars_5m",
                    "type": "source.market_bars",
                    "title": "5M Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
            ],
            "edges": [],
        },
        workflow_id="agent-draft-timeframe",
        origin_source_type="agent_generated",
    )

    assert workflow["executionProfile"]["timeframe"] == "5m"
    assert workflow["universeSpec"]["primaryTimeframe"] == "5m"
    assert workflow["nodes"][0]["config"]["timeframe"] == "1h"
    assert workflow["nodes"][1]["config"]["timeframe"] == "5m"


class _FakeStrategyStudioDiscovery(ServiceDiscovery):
    def __init__(self, url: str | None) -> None:
        self.url = url
        self.queries: list[str] = []

    async def get_service(self, name: str) -> ServiceInstance | None:
        self.queries.append(name)
        if name != "strategy-studio" or not self.url:
            return None
        return ServiceInstance(name=name, url=self.url, status="online")


@pytest.mark.asyncio
async def test_strategy_studio_base_url_prefers_discovered_host_docker_internal() -> None:
    discovery = _FakeStrategyStudioDiscovery("http://host.docker.internal:8112")
    service = AgentsService.__new__(AgentsService)
    service.settings = AgentsServiceSettings(strategy_studio_url="http://cloud-strategy-studio-service:8112")
    service._service_discovery = discovery  # noqa: SLF001

    urls = await service._strategy_studio_base_urls()  # noqa: SLF001

    assert urls[0] == "http://host.docker.internal:8112"
    assert "http://cloud-strategy-studio-service:8112" in urls


@pytest.mark.asyncio
async def test_strategy_studio_base_url_uses_config_when_discovery_empty() -> None:
    discovery = _FakeStrategyStudioDiscovery(None)
    service = AgentsService.__new__(AgentsService)
    service.settings = AgentsServiceSettings(strategy_studio_url="http://cloud-strategy-studio-service:8112")
    service._service_discovery = discovery  # noqa: SLF001

    urls = await service._strategy_studio_base_urls()  # noqa: SLF001

    assert urls == ["http://cloud-strategy-studio-service:8112"]


def test_workflow_name_from_intent_removes_attachment_source_prefix() -> None:
    service = AgentsService.__new__(AgentsService)
    intent = {
        "summary": "基于附件 subtitle.txt 的 hedge fund method / Markov regime idea：20日收益率三状态转移矩阵研究草案",
    }

    name = service._workflow_name_from_intent(intent)  # noqa: SLF001

    assert name == "hedge fund method / Markov regime idea：20日收益率三状态转移矩阵研究草案"
    assert "subtitle.txt" not in name
    assert not name.startswith("基于附件")


def test_generate_workflow_action_has_steps() -> None:
    service = AgentsService.__new__(AgentsService)

    steps = service._build_steps("generate_workflow")  # noqa: SLF001

    assert [step.step_id for step in steps] == [
        "load_intent",
        "generate_workflow",
        "save_artifact",
    ]


@pytest.mark.asyncio
async def test_workflow_detail_prefers_session_context(monkeypatch) -> None:
    service = AgentsService.__new__(AgentsService)
    workflow = {
        "workflowId": "wf-context",
        "name": "Context Workflow",
        "nodes": [],
        "edges": [],
    }
    session = AgentChatSession(
        sessionId="agent-session-context",
        agentId="strategy_studio_agent",
        title="Context",
        messages=[],
        state="awaiting_user_input",
        artifacts=[],
        context={"workflow": workflow},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )

    async def fail_fetch(_session, _workflow_id: str) -> dict[str, object]:
        raise AssertionError("Studio service should not be called when session context contains workflow")

    monkeypatch.setattr(service, "_fetch_workflow_detail", fail_fetch)

    detail = await service._resolve_current_workflow_detail(session, "wf-context")  # noqa: SLF001

    assert detail["workflow"] == workflow
    assert detail["workflowId"] == "wf-context"


@pytest.mark.asyncio
async def test_workflow_detail_falls_back_to_studio_when_context_is_summary(monkeypatch) -> None:
    service = AgentsService.__new__(AgentsService)
    session = AgentChatSession(
        sessionId="agent-session-summary",
        agentId="strategy_studio_agent",
        title="Context",
        messages=[],
        state="awaiting_user_input",
        artifacts=[],
        context={"workflow": {"workflowId": "wf-summary", "name": "Summary Only"}},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )
    expected = {"workflow": {"workflowId": "wf-summary", "nodes": [], "edges": []}}

    async def fetch_workflow(_session, workflow_id: str) -> dict[str, object]:
        assert workflow_id == "wf-summary"
        return expected

    monkeypatch.setattr(service, "_fetch_workflow_detail", fetch_workflow)

    detail = await service._resolve_current_workflow_detail(session, "wf-summary")  # noqa: SLF001

    assert detail == expected


def test_strategy_studio_request_headers_use_cloud_session_context() -> None:
    session = AgentChatSession(
        sessionId="agent-session-cloud",
        agentId="strategy_studio_agent",
        title="Cloud Context",
        messages=[],
        state="awaiting_user_input",
        artifacts=[],
        context={
            "__cloudUserId__": "user_1",
            "__cloudTenantId__": "tenant_1",
            "__cloudSessionId__": "session_1",
            "__cloudRoles__": "tenant_member",
            "__cloudIsAdmin__": "false",
            "__cloudUserLanguage__": "zh",
        },
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )

    headers = AgentsService._strategy_studio_request_headers(session)  # noqa: SLF001

    assert headers["X-Cloud-User-Id"] == "user_1"
    assert headers["X-Cloud-Tenant-Id"] == "tenant_1"
    assert headers["X-Cloud-Session-Id"] == "session_1"
    assert headers["X-Cloud-User-Language"] == "zh"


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
        "workflow_schema.llm.json",
    ]
    assert "strategy_intent_json" not in variables
    assert "workflow_generation_attachment_purpose" in variables
    assert "strategy_intent.json 为权威需求来源" in variables["workflow_generation_hint"]
    assert "workflow_schema.llm.json 与 node_registry.json" in variables["workflow_generation_hint"]
    assert "workflow 必填 workflowId=target_workflow_id、name=target_workflow_name" in variables["workflow_generation_hint"]
    assert "timeframe 只能从 market bars 节点和 dataSubscriptionSpec 派生并同步" in variables["workflow_generation_hint"]
    assert "runtime/order/simulation specs 可省略" in variables["workflow_generation_hint"]
    assert len(variables["workflow_generation_hint"]) < 520
    assert "字符串 value 内容避免双引号" in variables["workflow_generation_hint"]
    assert "runtimeSpecs.riskSpec 必须严格遵循" not in variables["workflow_generation_hint"]
    assert "workflow.origin.sourceType" not in variables["workflow_generation_hint"]
    assert "禁止" not in variables["workflow_generation_hint"]
    assert "不要" not in variables["workflow_generation_hint"]
    assert "不得" not in variables["workflow_generation_hint"]
    assert "SPEC V2" not in variables["workflow_generation_hint"]
    assert "decision.coded_signal" not in json.dumps(variables["files"], ensure_ascii=False)
    assert "related_workflow.json" not in variables["workflow_generation_attachment_purpose"]
    schema_file = next(item for item in variables["files"] if item["name"] == "workflow_schema.llm.json")
    schema = json.loads(schema_file["content"])
    assert "title" not in schema
    assert not _schema_has_string_description(schema)
    assert "xSafetyNotes" in schema
    assert "$schema" not in schema
    assert "$id" not in schema
    assert schema["required"] == ["workflow"]
    assert "patch" not in schema["properties"]
    assert set(schema["properties"]["workflow"]["properties"]) == {
        "nodes", "edges", "outputNodeId", "outputContract"
    }
    assert "pinescript.pine" not in variables["attachment_context_hint"]
    assert "risk_ee_v2_operation_guide.md" not in variables["attachment_context_hint"]
    assert "strategy_studio_upgrade3.md" not in variables["attachment_context_hint"]
    schema_file = next(item for item in variables["files"] if item["name"] == "workflow_schema.llm.json")
    schema = json.loads(schema_file["content"])
    node_schema = schema["properties"]["workflow"]["properties"]["nodes"]["items"]
    edge_schema = schema["properties"]["workflow"]["properties"]["edges"]["items"]
    assert node_schema["required"] == ["nodeId", "type", "title", "enabled", "config"]
    assert "workflow.subflow" not in node_schema["properties"]["type"]["enum"]
    assert "input.market_bars" not in node_schema["properties"]["type"]["enum"]
    assert "decision.ee_signal_engine" not in node_schema["properties"]["type"]["enum"]
    assert {"required": ["nodeType"]} in node_schema["not"]["anyOf"]
    assert {"required": ["id"]} in node_schema["not"]["anyOf"]
    assert edge_schema["required"] == ["fromNodeId", "toNodeId", "toInputKey", "fromPath"]
    assert {"required": ["source"]} in edge_schema["not"]["anyOf"]
    assert {"required": ["target"]} in edge_schema["not"]["anyOf"]
    signal_rule_condition = next(
        item
        for item in node_schema["allOf"]
        if item["if"]["properties"]["type"]["const"] == "decision.signal_rule_engine"
    )
    signal_rule_config_schema = signal_rule_condition["then"]["properties"]["config"]
    assert signal_rule_config_schema["required"] == ["version", "entryRules"]
    assert signal_rule_config_schema["properties"]["version"]["const"] == "signal_rule_engine.dsl.v1"
    assert signal_rule_config_schema["properties"]["entryRules"]["minItems"] == 1
    assert "description" not in signal_rule_config_schema["properties"]["entryRules"]
    rule_schema = signal_rule_config_schema["properties"]["entryRules"]["items"]
    feature_operand_condition = next(
        item for item in rule_schema["properties"]["left"]["allOf"]
        if item["if"]["properties"]["type"]["const"] == "feature"
    )
    assert feature_operand_condition["then"]["required"] == ["ref"]
    assert {"required": ["key"]} in rule_schema["properties"]["left"]["not"]["anyOf"]


def test_workflow_spec_summary_requires_market_bars_to_decision_flow() -> None:
    summary = AgentsService._build_workflow_spec_summary()  # noqa: SLF001
    graph_contract = summary["graphContract"]

    assert graph_contract["requiredFlow"] == "source.market_bars -> feature/decision nodes -> execution.trade_signal_batch"
    assert graph_contract["requiredMarketDataSourceNodeTypes"] == ["source.market_bars"]
    assert graph_contract["requiredMarketDataEdge"] == {
        "toNodeType": ["feature.indicator_pack"],
        "toInputKey": "bars",
        "preferredFromPath": "$.data.bars",
    }
    assert graph_contract["requiredDecisionFeatureEdge"] == {
        "fromNodeType": ["feature.indicator_pack"],
        "toNodeType": ["decision.signal_rule_engine"],
        "toInputKey": "features",
        "preferredFromPath": "$",
    }
    assert graph_contract["nodeConfigRequirements"]["decision.signal_rule_engine"]["required"] == [
        "config.version",
        "config.entryRules",
    ]
    assert graph_contract["generatedWorkflowNodeTypes"].startswith("Use node types from node_registry.json")
    assert "codedSignalMigration" not in graph_contract
    assert "decision.coded_signal" not in json.dumps(summary, ensure_ascii=False)
    assert "sourceWorkspaceId" not in summary["metadataAllowedKeys"]
    risk_rules = summary["runtimeSpecs"]["riskSpec"]["runtimeRules"]
    ee_rules = summary["runtimeSpecs"]["eeSpec"]["strategyEERules"]
    order_spec = summary["runtimeSpecs"]["orderSpec"]
    simulation_spec = summary["simulationSpec"]
    implemented_risk_rule_types = SUPPORTED_RUNTIME_RISK_RULE_TYPES - UNIMPLEMENTED_RISK_SPEC_SETTINGS
    assert risk_rules["runtimeRuleKey"] == "type"
    assert risk_rules["supportedRuleTypes"] == sorted(implemented_risk_rule_types)
    assert risk_rules["supportedRuleScopes"] == {
        rule_type: sorted(scopes)
        for rule_type, scopes in sorted(SUPPORTED_RUNTIME_RISK_RULE_SCOPES.items())
        if rule_type not in UNIMPLEMENTED_RISK_SPEC_SETTINGS
    }
    assert "environment_gate" in risk_rules["unsupportedExamples"]
    assert ee_rules["runtimeRuleKey"] == "ruleId"
    assert ee_rules["supportedRuleIds"] == sorted(SUPPORTED_EE_RULE_IDS)
    assert "fixed_atr_hard_stop" in ee_rules["unsupportedExamples"]
    assert order_spec["schemaVersion"] == "order.v2"
    assert "exitProtection.execution" in order_spec["mustDeclare"]
    assert simulation_spec["schemaVersion"] == "simulation.v2"


def test_llm_workflow_spec_summary_keeps_only_cross_field_runtime_semantics() -> None:
    full_summary = AgentsService._build_workflow_spec_summary()  # noqa: SLF001
    llm_summary = AgentsService._build_workflow_spec_summary_llm(  # noqa: SLF001
        full_summary,
        goal="runtime_review",
    )

    assert set(llm_summary) == {"crossFieldSemantics", "runtimeSpecs", "simulationSpec"}
    assert "metadataAllowedKeys" not in llm_summary
    assert "requiredTopLevelFields" not in llm_summary
    assert "graphContract" not in llm_summary
    assert "allowedFields" not in json.dumps(llm_summary, ensure_ascii=False)
    assert "supportedRuleScopes" not in json.dumps(llm_summary, ensure_ascii=False)
    assert len(json.dumps(llm_summary, ensure_ascii=False)) < 1800


def test_runtime_evaluation_is_the_only_workflow_flow_that_attaches_compact_spec_summary() -> None:
    service = AgentsService.__new__(AgentsService)
    service._workflow_spec_summary = AgentsService._build_workflow_spec_summary()  # noqa: SLF001
    service._workflow_schema = AgentsService._build_workflow_schema()  # noqa: SLF001
    variables = service._build_workflow_evaluation_llm_variables(  # noqa: SLF001
        _session_with_workflow_command("/evaluate_workflow\n\n评估运行配置。"),
        current_workflow={
            "workflowId": "wf-test",
            "nodes": [],
            "edges": [],
            "runtimeSpecs": {},
            "simulationSpec": {},
        },
        workflow_id="wf-test",
    )

    assert [item["name"] for item in variables["files"]] == [
        "current_workflow.json",
        "workflow_spec_summary.json",
    ]
    summary_file = next(item for item in variables["files"] if item["name"] == "workflow_spec_summary.json")
    assert len(summary_file["content"].encode("utf-8")) < 3000


def test_prompt_node_registry_requires_signal_rule_engine_dsl() -> None:
    registry = AgentsService._build_prompt_node_registry()  # noqa: SLF001
    node_types = {item["nodeType"] for item in registry}

    feature_node = next(item for item in registry if item["nodeType"] == "feature.indicator_pack")
    signal_rule_node = next(item for item in registry if item["nodeType"] == "decision.signal_rule_engine")

    assert "workflow.subflow" not in node_types
    assert "input.market_bars" not in node_types
    assert "analysis.news_sentiment" not in node_types
    assert "analysis.market_regime" not in node_types
    assert "decision.ee_signal_engine" not in node_types
    assert "exit.ee_rule" not in node_types
    assert "risk.runtime_rule" not in node_types
    assert "strategy.trend_tracker" not in node_types
    feature_schema = feature_node["configSchema"]["properties"]
    assert "featureOutputs" not in feature_schema
    assert feature_schema["indicators"]["items"]["properties"]["outputs"]["items"]["type"] == "string"
    assert "weighted_quadratic_regression" in feature_schema["indicators"]["items"]["properties"]["name"]["enum"]
    assert signal_rule_node["configSchema"]["required"] == ["version", "entryRules"]
    assert signal_rule_node["configSchema"]["properties"]["version"]["const"] == "signal_rule_engine.dsl.v1"
    assert signal_rule_node["configSchema"]["properties"]["entryRules"]["minItems"] == 1
    assert "enabled" in signal_rule_node["configSchema"]["properties"]["entryRules"]["description"]
    rule_schema = signal_rule_node["configSchema"]["properties"]["entryRules"]["items"]
    assert rule_schema["properties"]["left"]["properties"]["ref"]["type"] == "string"
    assert {"required": ["key"]} in rule_schema["properties"]["left"]["not"]["anyOf"]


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
        current_workflow={
            "workflowId": "wf-test",
            "nodes": [],
            "edges": [],
            "runtimeSpecs": {"riskSpec": {"schemaVersion": "risk.v2"}, "eeSpec": {"schemaVersion": "ee.v2"}},
            "simulationSpec": {"schemaVersion": "simulation.v2", "enabled": False},
        },
        workflow_id="wf-test",
        node_registry=[],
    )

    assert [item["name"] for item in variables["files"]] == [
        "pinescript.pine",
        "current_workflow.json",
        "node_registry.json",
        "workflow_schema.llm.json",
    ]
    assert "workflow patch" in variables["revision_generation_hint"]
    assert "workflow_schema.llm.json" in variables["revision_generation_hint"]
    assert "node_registry.json" in variables["revision_generation_hint"]
    assert "workflow_spec_summary.json" not in variables["revision_generation_hint"]
    assert "riskSpec 字段集合使用" not in variables["revision_generation_hint"]
    assert "eeSpec 显式声明 strategyEESpec" not in variables["revision_generation_hint"]
    assert "workflow.metadata 只使用 workflow_spec_summary.json 的 metadataAllowedKeys" not in variables["revision_generation_hint"]
    assert "禁止" not in variables["revision_generation_hint"]
    assert "不要" not in variables["revision_generation_hint"]
    assert "不得" not in variables["revision_generation_hint"]
    assert "SPEC V2" not in variables["revision_generation_hint"]
    current_file = next(item for item in variables["files"] if item["name"] == "current_workflow.json")
    current_payload = json.loads(current_file["content"])
    assert "nodes" in current_payload
    assert "edges" in current_payload
    assert "runtimeSpecs" not in current_payload
    assert "simulationSpec" not in current_payload
    revision_schema = json.loads(next(
        item["content"] for item in variables["files"] if item["name"] == "workflow_schema.llm.json"
    ))
    assert revision_schema["required"] == ["patch"]
    assert "runtimeSpecs" not in revision_schema["properties"]["patch"]["properties"]
    assert revision_schema["properties"]["patch"]["properties"]["nodes"]["items"]["required"] == ["nodeId"]


def test_workflow_revision_command_body_becomes_latest_user_request() -> None:
    service = AgentsService.__new__(AgentsService)
    session = _session_with_workflow_command("/optimize_ee_spec\n\n目标：优化止损和止盈，不要修改节点。")

    variables = service._build_llm_variables(session)  # noqa: SLF001

    assert variables["latest_user_request"] == "目标：优化止损和止盈，不要修改节点。"
    assert "目标：优化止损和止盈" in variables["conversation"]


def test_current_workflow_attachment_projects_named_node_and_incident_edges() -> None:
    workflow = {
        "workflowId": "wf-test",
        "nodes": [
            {"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {}},
            {"nodeId": "features", "type": "feature.indicator_pack", "title": "Features", "config": {}},
            {"nodeId": "decision", "type": "decision.signal_rule_engine", "title": "Decision", "config": {}},
            {"nodeId": "output", "type": "execution.trade_signal_batch", "title": "Output", "config": {}},
        ],
        "edges": [
            {"fromNodeId": "bars", "toNodeId": "features", "toInputKey": "bars", "fromPath": "$.data.bars"},
            {"fromNodeId": "features", "toNodeId": "decision", "toInputKey": "features", "fromPath": "$"},
            {"fromNodeId": "decision", "toNodeId": "output", "toInputKey": "decision", "fromPath": "$.data"},
        ],
    }

    payload = AgentsService._build_current_workflow_llm_attachment(  # noqa: SLF001
        workflow,
        goal="workflow_nodes",
        request="修改 feature.indicator_pack 的指标配置",
    )

    assert [node["nodeId"] for node in payload["nodes"]] == ["bars", "features", "decision"]
    assert len(payload["edges"]) == 2


def test_generated_workflow_core_graph_gets_server_owned_runtime_defaults() -> None:
    service = AgentsService.__new__(AgentsService)
    payload = service._apply_generated_workflow_template_defaults(  # noqa: SLF001
        {
            "nodes": [{"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "enabled": True, "config": {}}],
            "edges": [],
            "outputNodeId": "bars",
            "outputContract": {"type": "generic_object", "publishable": False},
        },
        strategy_intent={"summary": "Test", "symbols": ["MNQ"], "timeframe": "5m", "rules": {}},
        workflow_id="agent-draft-test",
        workflow_name="Test Workflow",
    )

    assert set(payload["runtimeSpecs"]) == {"riskSpec", "eeSpec", "orderSpec"}
    assert payload["simulationSpec"] == {"schemaVersion": "simulation.v2", "enabled": False}
    assert [node["nodeId"] for node in payload["nodes"]] == ["bars"]


def test_workflow_patch_merges_nodes_and_preserves_unmentioned_graph_items() -> None:
    revised = AgentsService._apply_workflow_patch(  # noqa: SLF001
        {
            "workflowId": "wf-test",
            "nodes": [
                {"nodeId": "bars", "type": "source.market_bars", "config": {"timeframe": "5m"}},
                {"nodeId": "decision", "type": "decision.signal_rule_engine", "config": {"version": "v1", "entryRules": []}},
            ],
            "edges": [],
        },
        {"nodes": [{"nodeId": "decision", "config": {"entryRules": [{"id": "rule-1"}]}}]},
        workflow_id="wf-test",
    )

    assert [node["nodeId"] for node in revised["nodes"]] == ["bars", "decision"]
    assert revised["nodes"][1]["type"] == "decision.signal_rule_engine"
    assert revised["nodes"][1]["config"] == {"version": "v1", "entryRules": [{"id": "rule-1"}]}


def test_risk_spec_revision_uses_minimal_workflow_attachments() -> None:
    service = AgentsService.__new__(AgentsService)
    service._workflow_spec_summary = AgentsService._build_workflow_spec_summary()  # noqa: SLF001
    service._workflow_schema = AgentsService._build_workflow_schema()  # noqa: SLF001
    service._risk_ee_operation_guide = "# should not be attached"  # noqa: SLF001
    service._upgrade3_doc = "# should not be attached"  # noqa: SLF001

    variables = service._build_workflow_revision_llm_variables(  # noqa: SLF001
        _session_with_workflow_command(
            "/recommend_risk_spec\n\n目标：推荐适合 5m MNQ 的风控。",
            attachments=[{"name": "extra.md", "content": "do not send", "mimeType": "text/markdown"}],
        ),
        current_workflow={
            "workflowId": "wf-test",
            "nodes": [],
            "edges": [],
            "runtimeSpecs": {
                "riskSpec": {"schemaVersion": "risk.v2"},
                "eeSpec": {"schemaVersion": "ee.v2"},
                "orderSpec": {"schemaVersion": "order.v2"},
            },
            "simulationSpec": {"schemaVersion": "simulation.v2", "enabled": False},
        },
        workflow_id="wf-test",
        node_registry=[{"nodeType": "source.market_bars"}],
    )

    assert variables["latest_user_request"] == "目标：推荐适合 5m MNQ 的风控。"
    assert variables["workflow_revision_goal"] == "risk_spec"
    assert [item["name"] for item in variables["files"]] == [
        "current_workflow.json",
        "workflow_schema.llm.json",
    ]
    current_file = next(item for item in variables["files"] if item["name"] == "current_workflow.json")
    current_payload = json.loads(current_file["content"])
    assert current_payload.get("runtimeSpecs") == {"riskSpec": {"schemaVersion": "risk.v2"}}
    assert "simulationSpec" not in current_payload
    risk_schema = json.loads(next(
        item["content"] for item in variables["files"] if item["name"] == "workflow_schema.llm.json"
    ))
    assert set(
        risk_schema["properties"]["workflow"]["properties"]["runtimeSpecs"]["properties"]
    ) == {"riskSpec"}
    assert "node_registry.json" not in variables["attachment_context_hint"]
    assert "risk_ee_v2_operation_guide.md" not in variables["attachment_context_hint"]
    assert "strategy_studio_upgrade3.md" not in variables["attachment_context_hint"]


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


@pytest.mark.asyncio
async def test_modify_workflow_manual_workflow_json_uses_revision_validation(monkeypatch) -> None:
    service = AgentsService.__new__(AgentsService)
    session_store = _MemorySessionStore()
    service._session_store = session_store  # noqa: SLF001
    service._publish_session_update = _noop_publish_session_update  # noqa: SLF001
    service._build_contextual_actions = lambda _session: []  # noqa: SLF001
    service._build_revision_diff_summary = lambda *_args, **_kwargs: {"changed": True, "changedPaths": []}  # noqa: SLF001

    normalized_workflow = {
        "workflowId": "wf-existing",
        "name": "Existing Workflow",
        "nodes": [
            {
                "nodeId": "star_filtered_signal",
                "type": "decision.signal_rule_engine",
                "title": "Signal",
                "enabled": True,
                "config": {
                    "version": "signal_rule_engine.dsl.v1",
                    "entryRules": [{"id": "rule-1", "left": {"type": "feature", "ref": "rmo"}, "operator": "gt", "right": {"type": "constant", "value": 0}}],
                },
            }
        ],
        "edges": [],
    }

    async def validate_workflow(_session, workflow_id: str, workflow):  # type: ignore[no-untyped-def]
        assert workflow_id == "wf-existing"
        assert workflow["nodes"][0]["config"] == {}
        return {"ok": True, "issues": [], "normalizedWorkflow": normalized_workflow}

    captured_runtime_workflow: dict[str, object] = {}

    async def validate_runtime(_session, workflow_id: str, workflow):  # type: ignore[no-untyped-def]
        captured_runtime_workflow.update(workflow)
        return {"ok": True, "issues": []}

    async def current_detail(_session, _workflow_id: str):  # type: ignore[no-untyped-def]
        return {
            "workflow": {
                "workflowId": "wf-existing",
                "name": "Before",
                "nodes": [{"nodeId": "old", "type": "source.market_bars", "title": "Old", "enabled": True, "config": {}}],
                "edges": [],
                "runtimeSpecs": {"riskSpec": {"schemaVersion": "risk.v2"}},
            }
        }

    monkeypatch.setattr(service, "_validate_workflow_content", validate_workflow)
    monkeypatch.setattr(service, "_validate_workflow_risk_ee", validate_runtime)
    monkeypatch.setattr(service, "_resolve_current_workflow_detail", current_detail)
    session = AgentChatSession(
        sessionId="agent-session-modify-manual-workflow",
        agentId="strategy_studio_agent",
        title="Workflow Revision",
        messages=[],
        state="awaiting_user_input",
        artifacts=[],
        context={
            "agentMode": "modify-workflow",
            "workflow": {
                "workflowId": "wf-existing",
            },
        },
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )
    session_store.session = session
    workflow_json = json.dumps(
        {
            "patch": {
                "nodes": [
                    {
                        "nodeId": "star_filtered_signal",
                        "type": "decision.signal_rule_engine",
                        "title": "Signal",
                        "enabled": True,
                        "config": {},
                    }
                ],
                "edges": [],
            }
        }
    )

    updated = await service._try_apply_manual_result(session, workflow_json)  # noqa: SLF001

    assert updated is not None
    assert updated.state == "workflow_revision_ready"
    assert captured_runtime_workflow["nodes"] == normalized_workflow["nodes"]
    revision_artifact = next(item for item in updated.artifacts if item.type == "workflow_revision")
    assert revision_artifact.content == normalized_workflow
    assert revision_artifact.metadata == {
        "workflowId": "wf-existing",
        "source": "manual_user_input",
    }
    assert updated.messages[-1].actions[0].action_id == "apply_workflow_revision"


class _MemorySessionStore:
    def __init__(self) -> None:
        self.session: AgentChatSession | None = None

    def get_session(self, session_id: str) -> AgentChatSession:
        if self.session is None or self.session.session_id != session_id:
            raise KeyError(session_id)
        return self.session

    async def save_session(self, session: AgentChatSession) -> AgentChatSession:
        self.session = session
        return session


async def _noop_publish_session_update(session: AgentChatSession) -> None:
    return None


class _MemoryRunStoreForCancel:
    def __init__(self, run: AgentActionRun) -> None:
        self.run = run
        self.events: list[AgentRunEvent] = []

    def get_run(self, run_id: str) -> AgentActionRun:
        if run_id != self.run.run_id:
            raise KeyError(run_id)
        return self.run.model_copy(deep=True)

    async def update_run(self, run: AgentActionRun) -> AgentActionRun:
        self.run = run.model_copy(deep=True)
        return self.run.model_copy(deep=True)

    async def append_event(self, run_id: str, event: AgentRunEvent) -> AgentRunEvent:
        self.events.append(event.model_copy(deep=True))
        return event.model_copy(deep=True)

    def list_events(self, run_id: str) -> list[AgentRunEvent]:
        if run_id != self.run.run_id:
            raise KeyError(run_id)
        return [event.model_copy(deep=True) for event in self.events]


class _MemorySessionStoreForCancel:
    def __init__(self, session: AgentChatSession) -> None:
        self.session = session

    def get_session(self, session_id: str) -> AgentChatSession:
        if session_id != self.session.session_id:
            raise KeyError(session_id)
        return self.session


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
        '"nodes":[{"nodeId":"decision","type":"decision.signal_rule_engine","title":"Decision",'
        '"enabled":true,"config":{"notes":"Use "fast" confirmation"}}],'
        '"edges":[],"runtimeSpecs":{},"outputContract":{"type":"trade_signal_batch"}}}'
    )

    updated = await service._try_apply_manual_result(session, invalid_workflow_json)  # noqa: SLF001

    assert updated is not None
    assert updated.state == "running"
    assert "Workflow" in updated.messages[-1].content
    assert "不是合法 JSON" in updated.messages[-1].content
    assert "Strategy Intent" not in updated.messages[-1].content
    assert "decision.coded_signal" not in updated.messages[-1].content
    assert "字符串 value 的内容避免双引号" in updated.messages[-1].content


@pytest.mark.asyncio
async def test_cancel_run_marks_run_cancelled_and_cancels_task() -> None:
    service = AgentsService.__new__(AgentsService)
    run = AgentActionRun(
        runId="agent-run-cancel",
        sessionId="agent-session-cancel",
        agentId="strategy_studio_agent",
        actionId="generate_workflow",
        status="running",
        progress=50,
        steps=[AgentRunStep(stepId="generate_workflow", title="Generate workflow draft", status="running")],
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )
    session = AgentChatSession(
        sessionId="agent-session-cancel",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="running",
        artifacts=[],
        context={"agentMode": "research-workflow"},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )

    async def sleeper() -> None:
        await asyncio.sleep(60)

    task = asyncio.create_task(sleeper())
    service._run_store = _MemoryRunStoreForCancel(run)  # noqa: SLF001
    service._session_store = _MemorySessionStoreForCancel(session)  # noqa: SLF001
    service._run_tasks = {run.run_id: task}  # noqa: SLF001
    service._event_publisher = None  # noqa: SLF001
    service._build_contextual_actions = lambda session: []  # noqa: SLF001

    async def fake_append_assistant_message(session: AgentChatSession, **kwargs) -> AgentChatSession:  # type: ignore[no-untyped-def]
        session.state = str(kwargs.get("state") or session.state)
        return session

    service._append_assistant_message = fake_append_assistant_message  # noqa: SLF001

    cancelled = await service.cancel_run(run.run_id)
    await asyncio.sleep(0)

    assert cancelled.status == "cancelled"
    assert cancelled.finished_at is not None
    assert service._run_tasks == {}  # noqa: SLF001
    assert task.cancelled()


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
async def test_generate_strategy_intent_command_body_accepts_workflow_json_without_intent_artifact() -> None:
    service = AgentsService.__new__(AgentsService)
    captured: dict[str, str] = {}

    async def fake_apply_manual_workflow_draft(session: AgentChatSession, workflow_payload: dict[str, object]) -> AgentChatSession:
        captured["path"] = "workflow"
        captured["workflowId"] = str(workflow_payload.get("workflowId"))
        session.state = "workflow_draft_ready"
        return session

    async def fail_queue_action_run(session: AgentChatSession, action_id: str):  # type: ignore[no-untyped-def]
        raise AssertionError("workflow JSON should not queue generate_strategy_intent")

    service._apply_manual_workflow_draft = fake_apply_manual_workflow_draft  # noqa: SLF001
    service._queue_action_run = fail_queue_action_run  # noqa: SLF001
    session = AgentChatSession(
        sessionId="agent-session-command-workflow",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="awaiting_user_input",
        artifacts=[],
        context={"agentMode": "research-workflow"},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )
    workflow_json = json.dumps({"workflow": {"workflowId": "agent-draft-from-command", "nodes": [], "edges": []}})

    updated = await service._handle_command(session, f"/generate_strategy_intent\n\n{workflow_json}")  # noqa: SLF001

    assert updated is session
    assert updated.state == "workflow_draft_ready"
    assert captured == {"path": "workflow", "workflowId": "agent-draft-from-command"}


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

    assert "decision.coded_signal" not in by_type
    assert "workflow.subflow" not in by_type
    assert "input.market_bars" not in by_type
    assert "source.market_bars" in by_type
    assert trade_signal["inputContracts"]["decision"]["expectedObjectTypes"] == ["decision_result", "trade_signal"]
    assert trade_signal["outputContract"]["publishable"] is True
    assert trade_signal["outputContract"]["type"] == "trade_signal_batch"
    assert market_bars["outputContract"]["primaryFromPath"] == "$.data.bars"
    assert "$.data.rows" in market_bars["outputContract"]["compatibleFromPaths"]


def test_prompt_node_registry_filter_rejects_manual_only_and_disabled_nodes() -> None:
    assert AgentsService._is_prompt_node_registry_item_allowed({"nodeType": "source.market_bars"}) is True  # noqa: SLF001
    assert AgentsService._is_prompt_node_registry_item_allowed({"nodeType": "decision.coded_signal"}) is False  # noqa: SLF001
    assert AgentsService._is_prompt_node_registry_item_allowed({"nodeType": "workflow.subflow"}) is False  # noqa: SLF001
    assert AgentsService._is_prompt_node_registry_item_allowed({"nodeType": "source.market_bars", "status": "disabled"}) is False  # noqa: SLF001
    assert AgentsService._is_prompt_node_registry_item_allowed({"nodeType": "source.market_bars", "status": "未实现"}) is False  # noqa: SLF001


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


def test_workflow_generation_failure_contextual_action_regenerates_workflow() -> None:
    service = AgentsService.__new__(AgentsService)
    session = AgentChatSession(
        sessionId="agent-session-workflow-failed",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="awaiting_manual_workflow_draft",
        artifacts=[
            AgentArtifact(
                artifactId="artifact-intent",
                type="strategy_intent",
                title="Strategy Intent",
                content={"summary": "Use Tension Flow with BOS filter."},
                metadata={},
                createdAt="2026-06-22T00:00:00Z",
            )
        ],
        context={"agentMode": "research-workflow"},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )

    actions = service._build_contextual_actions(session)  # noqa: SLF001

    assert any(action.action_id == "generate_workflow" and action.command == "/generate_workflow" for action in actions)
    assert not any(action.action_id == "generate_strategy_intent" for action in actions)


def test_workflow_generation_failure_state_accepts_manual_workflow_json() -> None:
    service = AgentsService.__new__(AgentsService)
    session = AgentChatSession(
        sessionId="agent-session-workflow-manual-draft",
        agentId="strategy_studio_agent",
        title="Test",
        messages=[],
        state="awaiting_manual_workflow_draft",
        artifacts=[
            AgentArtifact(
                artifactId="artifact-intent",
                type="strategy_intent",
                title="Strategy Intent",
                content={"summary": "Use Tension Flow with BOS filter."},
                metadata={},
                createdAt="2026-06-22T00:00:00Z",
            )
        ],
        context={"agentMode": "research-workflow"},
        createdAt="2026-06-22T00:00:00Z",
        updatedAt="2026-06-22T00:00:00Z",
    )

    assert service._is_workflow_draft_input_context(session) is True  # noqa: SLF001
