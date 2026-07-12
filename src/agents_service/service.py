from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

import httpx

from src.common.discovery import ServiceDiscovery, ServiceDiscoveryError, build_service_url
from src.common.node_semantics_registry import (
    DISABLED_WORKFLOW_NODE_TYPES,
    UNIMPLEMENTED_RISK_SPEC_SETTINGS,
    UNIMPLEMENTED_WORKFLOW_NODE_TYPES,
    WORKFLOW_NODE_TYPES,
)
from src.common.schemas import build_subscription_item_id
from src.common.ee_engine import SUPPORTED_EE_RULE_IDS
from src.common.risk_ee_spec import (
    build_default_order_spec,
    build_minimal_risk_management_spec,
    build_strategy_exit_engine_spec,
)
from src.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_SCOPES, SUPPORTED_RUNTIME_RISK_RULE_TYPES
from src.common.workflow_timeframes import (
    DEFAULT_WORKFLOW_TIMEFRAME,
    normalize_workflow_payload_timeframes,
    normalize_workflow_timeframe_token,
)
from src.llm import LlmLogStore, LlmRunResult, LlmService
from src.redis_client.pubsub import PubSubChannel

from .config import AgentsServiceSettings
from .cloud_credits import report_credit_terminal_failure
from .repository import AgentChatSessionStore, AgentRunStore, AgentsRegistryStore
from .schemas import (
    AgentActionRun,
    AgentArtifact,
    AgentActionTriggerResponse,
    AgentChatSession,
    AgentChatSessionCreateRequest,
    AgentChatSessionListResponse,
    AgentChatSessionMessageCreateRequest,
    AgentDefinition,
    AgentListResponse,
    AgentLlmLog,
    AgentMessage,
    AgentRunEvent,
    AgentRunEventListResponse,
    AgentRunListResponse,
    AgentRunStep,
    AgentUiAction,
)

LOGGER = logging.getLogger(__name__)

_PROMPT_EXCLUDED_WORKFLOW_NODE_TYPES = frozenset(
    {
        "decision.coded_signal",
        "workflow.subflow",
        *DISABLED_WORKFLOW_NODE_TYPES,
        *UNIMPLEMENTED_WORKFLOW_NODE_TYPES,
    }
)

_PROMPT_NODE_OUTPUT_CONTRACT_BY_TYPE: dict[str, str] = {
    "input.market_bars": "market_bars",
    "source.market_bars": "market_bars",
    "source.market_quote": "market_snapshot",
    "source.option_chain": "market_snapshot",
    "source.realtime_subscription": "market_snapshot",
    "source.account_positions": "market_snapshot",
    "content.news_fetch": "content_bundle",
    "analysis.news_sentiment": "analysis_result",
    "analysis.market_regime": "analysis_result",
    "selector.symbol_ranker": "selection_result",
    "feature.indicator_pack": "feature_set",
    "decision.signal_rule_engine": "decision_result",
    "decision.coded_signal": "decision_result",
    "decision.ee_signal_engine": "decision_result",
    "exit.ee_rule": "exit_decision",
    "risk.signal_guardrails": "decision_result",
    "risk.trend_guardrails": "decision_result",
    "risk.runtime_rule": "decision_result",
    "risk.volatility_range_gate": "decision_result",
    "execution.trade_signal_batch": "trade_signal_batch",
    "strategy.trend_tracker": "trade_signal",
    "signal.trade_plan": "trade_signal",
}

_PROMPT_NODE_INPUT_CONTRACTS_BY_TYPE: dict[str, dict[str, dict[str, Any]]] = {
    "analysis.news_sentiment": {
        "content": {"expectedObjectTypes": ["content_bundle"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]}
    },
    "analysis.market_regime": {
        "bars": {"expectedObjectTypes": ["market_bars"], "preferredFromPaths": ["$.data.bars"], "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"]},
        "content": {"expectedObjectTypes": ["content_bundle"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
    },
    "selector.symbol_ranker": {
        "features": {"expectedObjectTypes": ["feature_set"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]},
        "analysis": {"expectedObjectTypes": ["analysis_result"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]},
    },
    "feature.indicator_pack": {
        "bars": {"expectedObjectTypes": ["market_bars"], "preferredFromPaths": ["$.data.bars"], "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"]}
    },
    "decision.signal_rule_engine": {
        "features": {"expectedObjectTypes": ["feature_set"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]}
    },
    "decision.ee_signal_engine": {
        "features": {"expectedObjectTypes": ["feature_set"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]},
        "analysis": {"expectedObjectTypes": ["analysis_result"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]},
    },
    "exit.ee_rule": {
        "position": {"expectedObjectTypes": ["generic_object", "market_snapshot"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
        "market": {"expectedObjectTypes": ["market_snapshot", "feature_set"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
        "risk": {"expectedObjectTypes": ["generic_object"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
        "state": {"expectedObjectTypes": ["generic_object"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
        "signal": {"expectedObjectTypes": ["decision_result", "trade_signal"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
    },
    "risk.signal_guardrails": {
        "decision": {"expectedObjectTypes": ["decision_result"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]},
        "market": {"expectedObjectTypes": ["market_snapshot"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
        "account": {"expectedObjectTypes": ["market_snapshot"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
    },
    "risk.trend_guardrails": {
        "decision": {"expectedObjectTypes": ["decision_result"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]},
        "features": {"expectedObjectTypes": ["feature_set"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]},
        "trendFeatures": {"expectedObjectTypes": ["feature_set"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"], "allowMultiple": True},
        "trendFeaturesList": {"expectedObjectTypes": ["feature_set"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"], "allowMultiple": True},
    },
    "risk.runtime_rule": {
        "decision": {"expectedObjectTypes": ["decision_result"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]},
        "market": {"expectedObjectTypes": ["market_snapshot"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
        "account": {"expectedObjectTypes": ["market_snapshot"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
        "context": {"expectedObjectTypes": ["generic_object", "market_snapshot"], "preferredFromPaths": ["$.data"], "acceptedFromPaths": ["$.data", "$"]},
    },
    "risk.volatility_range_gate": {
        "decision": {"expectedObjectTypes": ["decision_result"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]},
        "bars": {"expectedObjectTypes": ["market_bars"], "preferredFromPaths": ["$.data.bars"], "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"]},
    },
    "execution.trade_signal_batch": {
        "decision": {"expectedObjectTypes": ["decision_result", "trade_signal"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]}
    },
    "strategy.trend_tracker": {
        "bars": {"expectedObjectTypes": ["market_bars"], "preferredFromPaths": ["$.data.bars"], "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"]}
    },
    "signal.trade_plan": {
        "strategy": {"expectedObjectTypes": ["trade_signal_batch", "trade_signal", "generic_object"], "preferredFromPaths": ["$"], "acceptedFromPaths": ["$", "$.data"]}
    },
}


def _signal_rule_operand_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["type"],
        "properties": {
            "type": {"type": "string", "enum": ["feature", "bar", "constant", "parameter"]},
            "ref": {
                "type": "string",
                "description": "Required for feature and parameter operands. Feature operands must use ref, not key/name.",
            },
            "field": {
                "type": "string",
                "enum": ["open", "high", "low", "close", "volume", "timestamp", "time", "end", "start"],
                "description": "Required for bar operands only.",
            },
            "value": {"description": "Required for constant operands only."},
        },
        "allOf": [
            {"if": {"properties": {"type": {"const": "feature"}}}, "then": {"required": ["ref"]}},
            {"if": {"properties": {"type": {"const": "parameter"}}}, "then": {"required": ["ref"]}},
            {"if": {"properties": {"type": {"const": "bar"}}}, "then": {"required": ["field"]}},
            {"if": {"properties": {"type": {"const": "constant"}}}, "then": {"required": ["value"]}},
        ],
        "not": {
            "anyOf": [
                {"required": ["key"]},
                {"required": ["name"]},
            ]
        },
    }


def _signal_rule_dsl_rule_schema() -> dict[str, Any]:
    operand_schema = _signal_rule_operand_schema()
    return {
        "type": "object",
        "required": ["id", "left", "operator"],
        "properties": {
            "id": {"type": "string", "minLength": 1},
            "enabled": {"type": "boolean", "description": "Defaults to true. enabled=false rules are ignored."},
            "side": {"type": "string", "enum": ["long", "short", "both"]},
            "left": operand_schema,
            "operator": {
                "type": "string",
                "enum": [
                    "gt",
                    "gte",
                    "lt",
                    "lte",
                    "eq",
                    "neq",
                    "crosses_above",
                    "crosses_below",
                    "rising",
                    "falling",
                    "is_true",
                    "is_false",
                ],
            },
            "right": operand_schema,
        },
        "description": (
            "Signal Rule DSL rule. Feature operand example: "
            "{\"type\":\"feature\",\"ref\":\"starRating\"}. Do not use key/name for feature operands."
        ),
    }


_PROMPT_NODE_CONFIG_SCHEMA_BY_TYPE: dict[str, dict[str, Any]] = {
    "input.market_bars": {"required": ["symbol", "timeframe"]},
    "source.market_bars": {"required": ["symbol", "timeframe"]},
    "source.market_quote": {"required": ["symbol"]},
    "source.option_chain": {"required": ["symbol"]},
    "source.realtime_subscription": {"required": ["symbol"]},
    "content.news_fetch": {"required": []},
    "analysis.news_sentiment": {"required": []},
    "analysis.market_regime": {"required": []},
    "selector.symbol_ranker": {"required": []},
    "feature.indicator_pack": {
        "required": [],
        "properties": {
            "indicators": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "name": {
                            "type": "string",
                            "enum": ["atr", "bullish_bearish_candle_volume_ratio", "ema", "weighted_quadratic_regression"],
                        },
                        "outputs": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Feature names produced by this indicator and valid for decision.signal_rule_engine feature refs.",
                        },
                    },
                },
            },
            "features": {"type": "array"},
            "derivedFeatures": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "Derived feature expressions keyed by output name. Raw bar fields symbol, timestamp, time, timeframe, open, high, low, close and volume are available by name or as bar.<field>; time is America/New_York HH:MM:SS. Use highest/lowest(field, lookback) and [-N] for prior bars.",
            },
        },
    },
    "decision.signal_rule_engine": {
        "required": ["version", "entryRules"],
        "properties": {
            "version": {
                "type": "string",
                "const": "signal_rule_engine.dsl.v1",
                "description": "Signal Rule Engine DSL version required by vectorized execution.",
            },
            "direction": {"type": "string", "enum": ["long_only", "short_only", "long_short"]},
            "combine": {"type": "string", "enum": ["all", "any"]},
            "entryRules": {
                "type": "array",
                "minItems": 1,
                "items": _signal_rule_dsl_rule_schema(),
                "description": "Must contain at least one DSL rule whose enabled field is not false. Each rule needs id, left, operator, and right unless the operator is unary.",
            },
            "exitRules": {"type": "array", "items": _signal_rule_dsl_rule_schema()},
        },
    },
    "decision.ee_signal_engine": {"required": []},
    "exit.ee_rule": {"required": ["ruleId", "layer", "type"]},
    "risk.signal_guardrails": {"required": []},
    "risk.trend_guardrails": {"required": []},
    "risk.runtime_rule": {"required": ["scope", "type"]},
    "risk.volatility_range_gate": {"required": []},
    "execution.trade_signal_batch": {"required": []},
    "strategy.trend_tracker": {"required": ["hmaLen", "rsiLen", "autoLen"]},
    "signal.trade_plan": {"required": []},
}

_PROMPT_NODE_OUTPUT_FROM_PATHS: dict[str, tuple[str, ...]] = {
    "market_bars": ("$.data.bars", "$.data.rows", "$.data", "$"),
    "market_snapshot": ("$.data", "$"),
    "content_bundle": ("$.data", "$"),
    "feature_set": ("$", "$.data"),
    "analysis_result": ("$", "$.data"),
    "selection_result": ("$", "$.data"),
    "decision_result": ("$", "$.data"),
    "exit_decision": ("$", "$.data"),
    "trade_signal_batch": ("$", "$.data"),
    "trade_signal": ("$", "$.data"),
    "generic_object": ("$",),
}

_GENERIC_SESSION_TITLES = {
    "strategy studio v2 revision",
    "strategy studio v2 agent",
}


def _title_part(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    text = re.sub(r"\s+", " ", text)
    return (text or fallback)[:96]


def _mapping_name(value: Any) -> str | None:
    if not isinstance(value, Mapping):
        return None
    for key in ("name", "title", "workflowName"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _build_attachment_context_hint(files: list[dict[str, Any]]) -> str:
    names = [
        str(item.get("name") or item.get("filename") or "").strip()
        for item in files
        if isinstance(item, Mapping) and str(item.get("name") or item.get("filename") or "").strip()
    ]
    if not names:
        return "本次请求没有附件；仅依据正文需求和会话上下文工作。"
    formatted_names = "、".join(f"`{name}`" for name in names)
    return (
        f"本次请求包含 {len(names)} 个附件：{formatted_names}。"
        " 附件是本次任务的权威上下文；回答和输出仅引用清单中的附件。"
    )


def _build_workflow_generation_attachment_purpose(files: list[dict[str, Any]]) -> str:
    purposes = {
        "strategy_intent.json": "本次 workflow draft 的权威策略需求来源。",
        "related_workflow.json": "相关 workflow 上下文参考；新草稿使用 target_workflow_id。",
        "node_registry.json": "可用节点、inputContracts、outputContract、fromPath/toInputKey 约束。",
        "workflow_schema.llm.json": "发给 LLM 的精简 workflow JSON Schema；输出字段名以它为准，本地保留完整 schema 校验。",
    }
    lines = [
        f"- `{name}`: {purposes[name]}"
        for item in files
        for name in [str(item.get("name") or item.get("filename") or "").strip()]
        if name in purposes
    ]
    if not lines:
        return "本次请求没有 workflow generation 附件。"
    return "\n".join(lines)


def _build_workflow_generation_hint(*, has_related_workflow: bool) -> str:
    related_workflow_hint = (
        " related_workflow.json 作为相似历史参考；新草稿使用 target_workflow_id。"
        if has_related_workflow
        else ""
    )
    return (
        "按附件生成 Strategy Studio workflow 核心图。"
        " strategy_intent.json 为权威需求来源；workflow_schema.llm.json 与 node_registry.json 约束字段、节点和连线。"
        " 返回 {\"workflow\":{\"nodes\":[...],\"edges\":[...],\"outputNodeId\":\"...\",\"outputContract\":{...}}}；"
        " workflow 必填 workflowId=target_workflow_id、name=target_workflow_name。"
        " runtime/order/simulation specs 可省略，由系统默认模板补齐。"
        " timeframe 只能从 market bars 节点和 dataSubscriptionSpec 派生并同步。"
        " signal_rule_engine 必须使用 DSL v1 且 entryRules 可编译。"
        " 输出必须是可直接解析的 JSON；除 JSON 结构定界符外，key 名称和字符串 value 内容避免双引号，改用单引号或改写文本，字符串保持单行。"
        f"{related_workflow_hint}"
    )


def _split_agent_command(content: str) -> tuple[str, str] | None:
    normalized = content.strip()
    if not normalized.startswith("/"):
        return None
    first_line, _, remaining = normalized.partition("\n")
    command, _, inline_body = first_line.partition(" ")
    body = "\n".join(part for part in (inline_body.strip(), remaining.strip()) if part).strip()
    return command.lower(), body


_STRATEGY_STUDIO_V2_INTENT_MODULE = "agents_strategy_studio_v2_intent"
_STRATEGY_STUDIO_V2_INTENT_WITH_ALGORITHM_MODULE = "agents_strategy_studio_v2_intent_with_algorithm"
_STRATEGY_STUDIO_V2_WORKFLOW_GENERATION_MODULE = "agents_strategy_studio_v2_workflow_generation"
_STRATEGY_STUDIO_V2_WORKFLOW_REVISION_MODULE = "agents_strategy_studio_v2_workflow_revision"
_STRATEGY_STUDIO_V2_WORKFLOW_EVALUATION_MODULE = "agents_strategy_studio_v2_workflow_evaluation"
_WORKFLOW_METADATA_REMOVED_KEYS = frozenset(
    {
        "sourceWorkspaceId",
        "sourceWorkspace",
        "source_workspace_id",
        "source_workspace",
    }
)

_WORKFLOW_REVISION_COMMAND_GOALS = {
    "/modify_workflow": "general",
    "/modify_workflow_nodes": "workflow_nodes",
    "/optimize_ee_spec": "ee_spec",
    "/recommend_risk_spec": "risk_spec",
}
_WORKFLOW_EVALUATION_COMMAND_GOALS = {
    "/evaluate_workflow": "runtime_review",
    "/review_workflow_nodes": "workflow_logic_review",
}
_WORKFLOW_AGENT_COMMANDS = {
    *tuple(_WORKFLOW_REVISION_COMMAND_GOALS),
    *tuple(_WORKFLOW_EVALUATION_COMMAND_GOALS),
    "/generate_strategy_intent",
}
_IDEA_DESCRIPTION_ATTACHMENT_NAME = "idea_description.txt"
_IDEA_DESCRIPTION_ATTACHMENT_THRESHOLD = 500


def _now() -> str:
    return datetime.now(UTC).isoformat()


class AgentsService:
    _STRATEGY_STUDIO_DISCOVERY_NAMES = (
        "strategy-studio",
        "strategy-studio-service",
        "strategy_studio",
        "cloud-strategy-studio-service",
    )

    def __init__(
        self,
        settings: AgentsServiceSettings,
        *,
        registry_store: AgentsRegistryStore,
        session_store: AgentChatSessionStore,
        run_store: AgentRunStore,
        llm_service: LlmService,
        llm_log_store: LlmLogStore | None = None,
        event_publisher: PubSubChannel | None = None,
        service_discovery: ServiceDiscovery | None = None,
    ) -> None:
        self.settings = settings
        self._registry_store = registry_store
        self._session_store = session_store
        self._run_store = run_store
        self._llm_service = llm_service
        self._llm_log_store = llm_log_store
        self._event_publisher = event_publisher
        self._service_discovery = service_discovery
        self._repo_root = Path(__file__).resolve().parents[2]
        self._risk_ee_operation_guide = self._read_reference_doc(
            self._repo_root / "docs" / "strategy_studio" / "risk_ee_v2_operation_guide.md"
        )
        self._upgrade3_doc = self._read_reference_doc(
            self._repo_root / "docs" / "strategy_studio" / "strategy_studio_upgrade3.md"
        )
        self._workflow_spec_summary = self._build_workflow_spec_summary()
        self._workflow_schema = self._build_workflow_schema()
        self._workflow_schema_llm = self._build_llm_workflow_schema(self._workflow_schema)
        self._run_tasks: dict[str, asyncio.Task[None]] = {}

    def list_agents(self) -> AgentListResponse:
        return AgentListResponse(
            items=self._registry_store.list_agents(),
            updatedAt=self._registry_store.updated_at,
        )

    def get_agent(self, agent_id: str) -> AgentDefinition:
        return self._registry_store.get_agent(agent_id)

    def list_sessions(self) -> AgentChatSessionListResponse:
        return AgentChatSessionListResponse(
            items=[self._summarize_session(item) for item in self._session_store.list_sessions()],
            updatedAt=self._session_store.updated_at,
        )

    def get_session(self, session_id: str) -> AgentChatSession:
        return self._with_llm_logs(self._with_display_title(self._session_store.get_session(session_id)))

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        await self._session_store.delete_session(session_id)
        return {"ok": True, "sessionId": session_id, "updatedAt": self._session_store.updated_at}

    async def migrate_guest_resources_to_admin(
        self,
        *,
        target_user_id: str,
        target_tenant_id: str,
    ) -> dict[str, Any]:
        normalized_user_id = target_user_id.strip()
        normalized_tenant_id = target_tenant_id.strip()
        if not normalized_user_id or not normalized_tenant_id:
            raise ValueError("target user and tenant are required")
        migrated = await self._session_store.migrate_guest_resources_to_admin(
            target_user_id=normalized_user_id,
            target_tenant_id=normalized_tenant_id,
        )
        return {"migratedResources": migrated}

    @staticmethod
    def _summarize_session(session: AgentChatSession) -> AgentChatSession:
        session = AgentsService._with_display_title(session)
        return session.model_copy(
            deep=True,
            update={
                "messages": [],
                "artifacts": [],
                "context": {},
                "llm_logs": [],
            },
        )

    @staticmethod
    def _with_display_title(session: AgentChatSession) -> AgentChatSession:
        if session.title.strip().lower() not in _GENERIC_SESSION_TITLES:
            return session
        mode = str(session.context.get("agentMode") or "").strip()
        if mode == "modify-workflow":
            workflow_name = _mapping_name(session.context.get("workflow"))
            return session.model_copy(update={"title": f"Revision: {_title_part(workflow_name, 'Workflow')}"})
        return session

    def _with_llm_logs(self, session: AgentChatSession) -> AgentChatSession:
        if self._llm_log_store is None:
            return session
        run_ids = {
            run.run_id
            for run in self._run_store.list_runs()
            if run.session_id == session.session_id
        }
        entries = self._llm_log_store.fetch_by_request_prefixes({f"{run_id}-" for run_id in run_ids}, limit=100)
        session.llm_logs = [
            AgentLlmLog(
                id=entry.id,
                timestamp=entry.timestamp.isoformat(),
                module=entry.module,
                templateGroup=entry.template_group,
                templateId=entry.template_id,
                status=entry.status,
                durationMs=entry.duration_ms,
                requestPayload=entry.request_payload,
                responsePayload=entry.response_payload,
                error=entry.error,
                model=entry.model,
                requestId=entry.request_id,
            )
            for entry in entries
        ]
        return session

    async def create_session(self, payload: AgentChatSessionCreateRequest) -> AgentChatSession:
        self._registry_store.get_agent(payload.agent_id)
        title = (
            payload.title.strip()
            if isinstance(payload.title, str) and payload.title.strip()
            else f"New {payload.agent_id}"
        )
        session = await self._session_store.create_session(
            agent_id=payload.agent_id,
            title=title,
            initial_message=payload.initial_message,
            context=payload.context,
        )
        session.state = "awaiting_user_input"
        await self._session_store.save_session(session)
        await self._publish_session_update(session)
        return session

    async def append_message(
        self,
        session_id: str,
        payload: AgentChatSessionMessageCreateRequest,
    ) -> AgentChatSession:
        message = AgentMessage(
            messageId=f"msg-{uuid4().hex[:10]}",
            role=payload.role,
            content=payload.content.strip(),
            attachments=payload.attachments,
            createdAt=_now(),
        )
        session = await self._session_store.append_message(session_id, message)
        await self._publish_session_update(session)
        if message.role != "user":
            return session
        command = message.content.strip()
        if command.startswith("/"):
            return await self._handle_command(session, command)
        manual_override = await self._try_apply_manual_result(session, command)
        if manual_override is not None:
            return manual_override
        mode = self._session_agent_mode(session)
        if mode == "modify-workflow":
            action_id = self._select_workflow_action(command)
            run = await self._queue_action_run(session, action_id)
            self._start_action_run(run.run_id)
            if action_id == "evaluate_workflow":
                label = "Workflow 评估"
                message_text = f"已收到你的分析请求，开始生成 `{label}` 与 description 修订稿。"
            else:
                message_text = "已收到你的修改需求，开始生成 `Workflow` 修订稿。"
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content=message_text,
                state="running",
            )
        if self._uses_auto_generation_flow(session):
            run = await self._queue_action_run(session, "generate_strategy_intent")
            self._start_action_run(run.run_id)
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content="已收到你的需求，开始生成 `Strategy Intent`。",
                state="running",
            )
        return await self._append_assistant_message(
            session,
            content=(
                "已收到你的需求。我可以先生成 `Strategy Intent`。"
            ),
            actions=self._build_contextual_actions(session),
            state="ready_for_generation",
        )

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

    async def trigger_action(
        self,
        session_id: str,
        action_id: str,
        *,
        credit_context: Mapping[str, Any] | None = None,
    ) -> AgentActionTriggerResponse:
        session = self._session_store.get_session(session_id)
        self._registry_store.get_agent(session.agent_id)
        run = await self._queue_action_run(session, action_id, credit_context=credit_context)
        self._start_action_run(run.run_id)
        return AgentActionTriggerResponse(run=run)

    async def cancel_run(self, run_id: str) -> AgentActionRun:
        run = self._run_store.get_run(run_id)
        if run.status not in {"queued", "running"}:
            return run
        task = self._run_tasks.pop(run_id, None)
        if task is not None and not task.done():
            task.cancel()
        cancelled = await self._update_run_state(
            run,
            status="cancelled",
            progress=run.progress,
            step_index=None,
            step_status=None,
            event_kind="run.cancelled",
            event_message="Action cancelled by user",
        )
        latest_session = self._session_store.get_session(run.session_id)
        await self._append_assistant_message(
            latest_session,
            content=f"已取消 `{run.action_id}`。",
            actions=self._build_contextual_actions(latest_session),
            state="awaiting_user_input",
        )
        return cancelled

    async def retry_run(self, run_id: str) -> AgentActionRun:
        run = self._run_store.get_run(run_id)
        if run.status != "failed":
            return run
        session = self._session_store.get_session(run.session_id)
        retry = await self._queue_action_run(session, run.action_id)
        self._start_action_run(retry.run_id)
        return retry

    def _build_steps(self, action_id: str) -> list[AgentRunStep]:
        templates: dict[str, list[tuple[str, str]]] = {
            "generate_strategy_intent": [
                ("parse_intent", "Parse user intent"),
                ("draft_artifact", "Draft strategy intent artifact"),
            ],
            "generate_workflow": [
                ("load_intent", "Load strategy intent"),
                ("generate_workflow", "Generate workflow draft"),
                ("save_artifact", "Save workflow draft artifact"),
            ],
            "modify_workflow": [
                ("load_context", "Load current workflow context"),
                ("revise_workflow", "Generate revised workflow"),
                ("validate_workflow", "Validate revised workflow"),
            ],
            "evaluate_workflow": [
                ("load_context", "Load current workflow context"),
                ("analyze_workflow", "Analyze workflow risk and exit design"),
                ("prepare_description", "Prepare description revision"),
            ],
            "apply_workflow_revision": [
                ("load_revision", "Load revised workflow"),
                ("write_workflow", "Write workflow back to Strategy Studio"),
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

    async def _handle_command(self, session: AgentChatSession, command: str) -> AgentChatSession:
        normalized = command.strip()
        lowered = normalized.lower()
        if lowered == "/help":
            return await self._append_assistant_message(
                session,
                content=(
                    "Strategy Studio Agent 使用说明：\n"
                    "- 直接输入自然语言：生成或修改当前对象。Workflow 修改支持节点/连线，以及 `Risk Policy`、`Exit Engine`、`Order Spec`、`Simulation` 四类配置；可以只改其中一类或多类。\n"
                    "- 评估当前 Workflow：输入“评估当前 workflow”、“分析策略劣势”、“推荐风控类型”、“建议退出规则”等，Agent 会把结论写入修订稿的 `description`。\n"
                    "- `/help`：显示完整说明。\n"
                    "- `/examples`：查看示例请求。\n"
                    "- `/status`：查看当前会话状态。\n"
                    "- `/artifacts`：查看已生成的 intent、workflow revision、validation 等结果。\n"
                    "- `/generate_strategy_intent`：从需求生成 Strategy Intent。\n"
                    "- `/evaluate_workflow`：评估当前 Workflow，生成策略劣势、推荐风控类型、建议退出规则，并准备只更新 description 的修订稿。\n"
                    "- `/review_workflow_nodes`：只评估节点交易逻辑是否可行、合理、可回测。\n"
                    "- `/optimize_ee_spec`：只优化 Exit Engine Spec 是否符合当前 workflow 交易逻辑。\n"
                    "- `/recommend_risk_spec`：只优化 Risk Policy，推荐合适风控类型与规则。\n"
                    "- `/modify_workflow_nodes`：只修改 workflow 节点、连线或节点配置。\n"
                    "- `/modify_workflow`：基于当前 Workflow 生成修订稿，用于明确修改节点、runtime rules、order spec、simulation spec。"
                ),
                actions=self._build_contextual_actions(session),
                state="awaiting_user_input",
            )
        if lowered == "/examples":
            agent = self._registry_store.get_agent(session.agent_id)
            return await self._append_assistant_message(
                session,
                content="\n".join(agent.examples) or "当前 agent 没有示例。",
                actions=self._build_quick_actions(),
                state=session.state,
            )
        if lowered == "/status":
            return await self._append_assistant_message(
                session,
                content=self._build_status_text(session),
                actions=self._build_contextual_actions(session),
                state=session.state,
            )
        if lowered == "/artifacts":
            return await self._append_assistant_message(
                session,
                content=self._build_artifact_text(session),
                actions=self._build_contextual_actions(session),
                state=session.state,
            )
        command_name = lowered.split(maxsplit=1)[0]
        if command_name == "/generate_strategy_intent":
            command_body = command[len(command_name):].strip()
            if command_body:
                manual_override = await self._try_apply_manual_result(session, command_body)
                if manual_override is not None:
                    return manual_override
            action_id = command_name[1:]
            run = await self._queue_action_run(session, action_id)
            self._start_action_run(run.run_id)
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content=f"已开始执行 `{action_id}`。",
                state="running",
            )
        if command_name in _WORKFLOW_REVISION_COMMAND_GOALS or command_name in _WORKFLOW_EVALUATION_COMMAND_GOALS:
            action_id = "modify_workflow" if command_name in _WORKFLOW_REVISION_COMMAND_GOALS else "evaluate_workflow"
            run = await self._queue_action_run(session, action_id)
            self._start_action_run(run.run_id)
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content=f"已开始执行 `{action_id}`。",
                state="running",
            )
        return await self._append_assistant_message(
            session,
            content=f"未知命令：{command}",
            actions=self._build_quick_actions(),
            state=session.state,
        )

    async def _queue_action_run(
        self,
        session: AgentChatSession,
        action_id: str,
        *,
        credit_context: Mapping[str, Any] | None = None,
    ) -> AgentActionRun:
        existing_run = self._active_run_for_session_action(session.session_id, action_id)
        if existing_run is not None:
            return existing_run
        now = _now()
        run = AgentActionRun(
            runId=f"agent-run-{uuid4().hex[:12]}",
            sessionId=session.session_id,
            agentId=session.agent_id,
            actionId=action_id,
            status="queued",
            progress=0,
            steps=self._build_steps(action_id),
            createdAt=now,
            updatedAt=now,
            estimatedDurationMs=self._estimate_duration_ms(action_id),
        )
        event = AgentRunEvent(
            eventId=f"evt-{uuid4().hex[:10]}",
            runId=run.run_id,
            kind="run.created",
            message=f"Queued action {action_id} for {session.agent_id}",
            payload={
                "sessionId": session.session_id,
                "agentId": session.agent_id,
                "strategyStudioUrl": self.settings.strategy_studio_url,
                "cloudCredit": dict(credit_context or {}),
            },
            createdAt=now,
        )
        saved = await self._run_store.save_run(run, [event])
        await self._publish_run_update(saved, event)
        return saved

    async def _report_credit_terminal_state(
        self,
        run: AgentActionRun,
        *,
        status: str,
        error: str | None,
    ) -> None:
        credit_context: Mapping[str, Any] | None = None
        for event in self._run_store.list_events(run.run_id):
            if event.kind == "run.created":
                candidate = event.payload.get("cloudCredit")
                if isinstance(candidate, Mapping):
                    credit_context = candidate
                break
        if not credit_context:
            return
        try:
            await report_credit_terminal_failure(
                platform_url=self.settings.cloud_platform_url,
                service_secret=self.settings.cloud_service_shared_secret,
                credit_context=credit_context,
                status=status,
                run_id=run.run_id,
                action_id=run.action_id,
                error=error,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Agents credit terminal report failed: run_id=%s error=%s", run.run_id, str(exc), exc_info=True)

    def _active_run_for_session_action(self, session_id: str, action_id: str) -> AgentActionRun | None:
        for run in self._run_store.list_runs():
            if run.session_id == session_id and run.action_id == action_id and run.status in {"queued", "running"}:
                return run
        return None

    def _start_action_run(self, run_id: str) -> None:
        task = asyncio.create_task(self._execute_action_run(run_id))
        self._run_tasks[run_id] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            self._run_tasks.pop(run_id, None)

        task.add_done_callback(_cleanup)

    async def _execute_action_run(self, run_id: str) -> None:
        run = self._run_store.get_run(run_id)
        if run.status != "queued":
            return
        session = self._session_store.get_session(run.session_id)
        try:
            await self._update_run_state(run, status="running", progress=10, step_index=0, step_status="running", event_kind="run.started", event_message="Action started")
            if run.action_id == "generate_strategy_intent":
                await self._execute_generate_strategy_intent(run, session)
            elif run.action_id == "generate_workflow":
                await self._execute_generate_workflow(run, session)
            elif run.action_id == "modify_workflow":
                await self._execute_modify_workflow(run, session)
            elif run.action_id == "evaluate_workflow":
                await self._execute_evaluate_workflow(run, session)
            elif run.action_id == "apply_workflow_revision":
                await self._execute_apply_workflow_revision(run, session)
            else:
                raise RuntimeError(f"unsupported action: {run.action_id}")
        except asyncio.CancelledError:
            latest_run = self._run_store.get_run(run_id)
            if latest_run.status != "cancelled":
                await self._update_run_state(
                    latest_run,
                    status="cancelled",
                    progress=latest_run.progress,
                    step_index=None,
                    step_status=None,
                    event_kind="run.cancelled",
                    event_message="Action cancelled",
                )
            return
        except Exception as exc:
            failed_run = self._run_store.get_run(run_id)
            if failed_run.status == "cancelled":
                return
            humanized_error = self._humanize_error_text(str(exc))
            LOGGER.warning(
                "Agents action failed: session_id=%s run_id=%s action_id=%s error=%s",
                session.session_id,
                run_id,
                run.action_id,
                str(exc),
                exc_info=True,
            )
            await self._update_run_state(
                failed_run,
                status="failed",
                progress=100,
                step_index=None,
                step_status=None,
                event_kind="run.failed",
                event_message=humanized_error,
                error_message=humanized_error,
            )
            latest_session = self._session_store.get_session(session.session_id)
            latest_session.state = (
                "awaiting_manual_strategy_intent"
                if run.action_id == "generate_strategy_intent"
                else "awaiting_manual_workflow_draft"
                if run.action_id == "generate_workflow"
                else "awaiting_manual_workflow_revision"
                if run.action_id == "modify_workflow"
                else "awaiting_manual_workflow_evaluation"
                if run.action_id == "evaluate_workflow"
                else "failed"
            )
            await self._append_assistant_message(
                latest_session,
                content=self._build_failure_guidance(run.action_id, humanized_error),
                actions=self._build_contextual_actions(latest_session),
                state=latest_session.state,
            )

    async def _execute_generate_strategy_intent(self, run: AgentActionRun, session: AgentChatSession) -> None:
        session = await self._remove_artifact_types(
            self._session_store.get_session(session.session_id),
            {"strategy_intent", "workflow_summary"},
            state="running",
        )
        llm_variables = self._build_llm_variables(session)
        module = (
            _STRATEGY_STUDIO_V2_INTENT_WITH_ALGORITHM_MODULE
            if self._has_algorithm_attachment(llm_variables)
            else _STRATEGY_STUDIO_V2_INTENT_MODULE
        )
        prompt_result = await self._llm_service.run(
            module=module,
            variables={
                **llm_variables,
                "examples": self._registry_store.get_agent(session.agent_id).examples,
            },
            request_id=f"{run.run_id}-intent",
            max_attempts=1,
        )
        if not prompt_result.ok:
            raise RuntimeError(prompt_result.error or "strategy intent generation failed")
        payload = prompt_result.json_payload
        if not isinstance(payload, Mapping):
            raise RuntimeError("strategy intent did not return JSON object")
        artifact = AgentArtifact(
            artifactId=f"artifact-{uuid4().hex[:10]}",
            type="strategy_intent",
            title="Strategy Intent",
            content=payload,
            metadata={"model": prompt_result.model or "", "runId": run.run_id},
            createdAt=_now(),
        )
        updated_session = await self._save_artifact(session, artifact, state="intent_ready")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="completed",
            progress=100,
            step_index=len(run.steps) - 1,
            step_status="completed",
            event_kind="artifact.created",
            event_message="Strategy Intent generated",
        )
        await self._append_assistant_message(
            updated_session,
            content="已生成 `Strategy Intent`，开始生成 Workflow draft。",
            actions=[self._make_action("artifacts", "查看结果", "/artifacts")],
            state="intent_ready",
        )
        next_session = self._session_store.get_session(session.session_id)
        next_run = await self._queue_action_run(next_session, "generate_workflow")
        self._start_action_run(next_run.run_id)

    async def _execute_generate_workflow(self, run: AgentActionRun, session: AgentChatSession) -> None:
        intent = self._artifact_content(session, "strategy_intent")
        if not isinstance(intent, Mapping):
            raise RuntimeError("strategy intent artifact is missing")
        progress_session = await self._append_assistant_message(
            self._session_store.get_session(session.session_id),
            content="已采纳 `Strategy Intent`，开始向 LLM 请求生成 Workflow draft。",
            state="running",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=25,
            step_index=0,
            step_status="completed",
            event_kind="agent.workflow.intent.loaded",
            event_message="Strategy Intent loaded",
        )
        base_name = self._workflow_name_from_intent(intent)
        draft_workflow_id = f"agent-draft-{uuid4().hex[:10]}"
        node_registry = self._build_prompt_node_registry()
        related_workflow_context = self._try_extract_target_context(progress_session, "workflow")
        related_workflow = related_workflow_context if related_workflow_context else None
        llm_variables = self._build_workflow_generation_llm_variables(
            progress_session,
            strategy_intent=intent,
            workflow_id=draft_workflow_id,
            workflow_name=base_name,
            node_registry=node_registry,
            related_workflow=related_workflow,
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=50,
            step_index=1,
            step_status="running",
            event_kind="llm.requested",
            event_message="Generating workflow draft from Strategy Intent",
        )
        prompt_result = await self._llm_service.run(
            module=_STRATEGY_STUDIO_V2_WORKFLOW_GENERATION_MODULE,
            variables=llm_variables,
            request_id=f"{run.run_id}-workflow-generation",
            max_attempts=1,
        )
        if not prompt_result.ok:
            raise RuntimeError(prompt_result.error or "workflow generation failed")
        workflow_payload = self._extract_workflow_content(prompt_result.json_payload)
        if not isinstance(workflow_payload, Mapping):
            workflow_payload = self._extract_workflow_patch_content(prompt_result.json_payload)
        if not isinstance(workflow_payload, Mapping):
            raise RuntimeError("workflow generation response did not return workflow object or workflow patch")
        workflow_payload = self._apply_generated_workflow_template_defaults(
            workflow_payload,
            strategy_intent=intent,
            workflow_id=draft_workflow_id,
            workflow_name=base_name,
        )
        workflow_payload = self._normalize_workflow_draft_payload(
            workflow_payload,
            workflow_id=draft_workflow_id,
            origin_source_type="agent_generated",
            metadata={
                "generatedFromAgent": True,
                "generatedFrom": "strategy_intent",
                "strategyIntentSource": "strategy_intent",
                **self._workflow_draft_session_metadata(progress_session),
            },
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=75,
            step_index=2,
            step_status="completed",
            event_kind="agent.workflow.draft.generated",
            event_message="Workflow draft generated",
        )
        updated_session = self._session_store.get_session(session.session_id)
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_draft",
                title="Workflow Draft",
                content=workflow_payload,
                metadata={
                    "runId": run.run_id,
                    "workflowId": draft_workflow_id,
                    "source": "strategy_intent",
                    "model": prompt_result.model or "",
                },
                createdAt=_now(),
            ),
            state="workflow_draft_ready",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="completed",
            progress=100,
            step_index=len(run.steps) - 1,
            step_status="completed",
            event_kind="agent.workflow.generated",
            event_message="Workflow draft generated",
        )
        await self._append_assistant_message(
            updated_session,
            content="已基于 `Strategy Intent` 生成 Workflow draft。请确认后点击 `Save Workflow` 写入数据库。",
            actions=[
                self._make_action("save_workflow", "Save Workflow", "/save_workflow", variant="primary"),
                self._make_action("artifacts", "查看结果", "/artifacts"),
            ],
            state="workflow_draft_ready",
        )

    async def _execute_modify_workflow(self, run: AgentActionRun, session: AgentChatSession) -> None:
        target = self._extract_target_context(session, "workflow")
        workflow_id = str(target.get("workflowId") or target.get("workflow_id") or "").strip()
        if not workflow_id:
            raise RuntimeError("modify_workflow requires current workflow context with workflowId")
        workflow_detail = await self._resolve_current_workflow_detail(session, workflow_id)
        current_workflow = workflow_detail.get("workflow")
        if not isinstance(current_workflow, Mapping):
            raise RuntimeError("current workflow detail is invalid")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=25,
            step_index=0,
            step_status="completed",
            event_kind="agent.workflow.context.loaded",
            event_message="Workflow context loaded",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=40,
            step_index=min(1, len(run.steps) - 1),
            step_status="running",
            event_kind="llm.requested",
            event_message="Generating workflow revision",
        )
        node_registry = self._build_prompt_node_registry()
        llm_variables = self._build_workflow_revision_llm_variables(
            session,
            current_workflow=current_workflow,
            workflow_id=workflow_id,
            node_registry=node_registry,
        )
        prompt_result = await self._llm_service.run(
            module=_STRATEGY_STUDIO_V2_WORKFLOW_REVISION_MODULE,
            variables=llm_variables,
            request_id=f"{run.run_id}-workflow-revision",
            max_attempts=1,
        )
        if not prompt_result.ok:
            raise RuntimeError(prompt_result.error or "workflow revision generation failed")
        workflow_patch = self._extract_workflow_patch_content(prompt_result.json_payload)
        revised_workflow = (
            self._apply_workflow_patch(current_workflow, workflow_patch, workflow_id=workflow_id)
            if isinstance(workflow_patch, Mapping)
            else self._extract_workflow_content(prompt_result.json_payload)
        )
        if not isinstance(revised_workflow, Mapping):
            raise RuntimeError("workflow revision response did not return workflow patch or workflow object")
        revised_workflow = self._with_workflow_description_note(
            revised_workflow,
            self._build_workflow_revision_description_note(session),
        )
        revised_workflow = self._strip_removed_workflow_metadata(revised_workflow)
        validation = await self._validate_workflow_content(session, workflow_id, revised_workflow)
        if not bool(validation.get("ok")):
            raise RuntimeError(f"workflow revision validation failed: {validation.get('issues')}")
        revised_workflow = self._validated_workflow_content(validation, revised_workflow)
        runtime_validation = await self._validate_workflow_risk_ee(session, workflow_id, revised_workflow)
        if not bool(runtime_validation.get("ok")):
            raise RuntimeError(f"workflow revision Risk/EE validation failed: {runtime_validation.get('issues')}")
        validation = {
            **validation,
            "riskEeValidation": runtime_validation,
        }
        diff_summary = self._build_revision_diff_summary(current_workflow, revised_workflow)
        updated_session = self._session_store.get_session(session.session_id)
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_revision",
                title="Workflow Revision",
                content=revised_workflow,
                metadata={"runId": run.run_id, "workflowId": workflow_id, "model": prompt_result.model or ""},
                createdAt=_now(),
            ),
            state="workflow_revision_ready",
        )
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_revision_diff",
                title="Workflow Revision Diff",
                content=diff_summary,
                metadata={"runId": run.run_id, "workflowId": workflow_id, "contentType": "json"},
                createdAt=_now(),
            ),
            state="workflow_revision_ready",
        )
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_validation",
                title="Workflow Revision Validation",
                content=validation,
                metadata={"runId": run.run_id, "workflowId": workflow_id},
                createdAt=_now(),
            ),
            state="workflow_revision_ready",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="completed",
            progress=100,
            step_index=len(run.steps) - 1,
            step_status="completed",
            event_kind="agent.workflow.revision_ready",
            event_message="Workflow revision generated and validated",
        )
        await self._append_assistant_message(
            updated_session,
            content="已生成并校验 Workflow 修订稿。确认后可写回 Strategy Studio。",
            actions=[
                self._make_action("apply_workflow_revision", "应用 Workflow 修改", "/apply_workflow_revision", variant="primary"),
                self._make_action("artifacts", "查看修订稿", "/artifacts"),
            ],
            state="workflow_revision_ready",
        )

    async def _execute_evaluate_workflow(self, run: AgentActionRun, session: AgentChatSession) -> None:
        target = self._extract_target_context(session, "workflow")
        workflow_id = str(target.get("workflowId") or target.get("workflow_id") or "").strip()
        if not workflow_id:
            raise RuntimeError("evaluate_workflow requires current workflow context with workflowId")
        workflow_detail = await self._resolve_current_workflow_detail(session, workflow_id)
        current_workflow = workflow_detail.get("workflow")
        if not isinstance(current_workflow, Mapping):
            raise RuntimeError("current workflow detail is invalid")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=25,
            step_index=0,
            step_status="completed",
            event_kind="agent.workflow.context.loaded",
            event_message="Workflow context loaded",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=45,
            step_index=min(1, len(run.steps) - 1),
            step_status="running",
            event_kind="llm.requested",
            event_message="Evaluating workflow risk and exit design with LLM",
        )
        llm_variables = self._build_workflow_evaluation_llm_variables(
            session,
            current_workflow=current_workflow,
            workflow_id=workflow_id,
        )
        prompt_result = await self._llm_service.run(
            module=_STRATEGY_STUDIO_V2_WORKFLOW_EVALUATION_MODULE,
            variables=llm_variables,
            request_id=f"{run.run_id}-workflow-evaluation",
            max_attempts=1,
        )
        if not prompt_result.ok:
            raise RuntimeError(prompt_result.error or "workflow evaluation generation failed")
        evaluation = self._normalize_workflow_evaluation_payload(prompt_result.json_payload)
        revised_workflow = self._with_workflow_description_note(
            current_workflow,
            str(evaluation.get("descriptionNote") or ""),
        )
        revised_workflow = self._strip_removed_workflow_metadata(revised_workflow)
        validation = await self._validate_workflow_content(session, workflow_id, revised_workflow)
        if not bool(validation.get("ok")):
            raise RuntimeError(f"workflow evaluation description validation failed: {validation.get('issues')}")
        revised_workflow = self._validated_workflow_content(validation, revised_workflow)
        runtime_validation = await self._validate_workflow_risk_ee(session, workflow_id, revised_workflow)
        if not bool(runtime_validation.get("ok")):
            raise RuntimeError(f"workflow evaluation Risk/EE validation failed: {runtime_validation.get('issues')}")
        validation = {
            **validation,
            "riskEeValidation": runtime_validation,
        }
        diff_summary = self._build_revision_diff_summary(current_workflow, revised_workflow)
        updated_session = self._session_store.get_session(session.session_id)
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_evaluation",
                title="Workflow Evaluation",
                content=evaluation,
                metadata={"runId": run.run_id, "workflowId": workflow_id, "contentType": "json", "model": prompt_result.model or ""},
                createdAt=_now(),
            ),
            state="workflow_evaluation_ready",
        )
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_revision",
                title="Workflow Description Revision",
                content=revised_workflow,
                metadata={"runId": run.run_id, "workflowId": workflow_id, "source": "workflow_evaluation"},
                createdAt=_now(),
            ),
            state="workflow_evaluation_ready",
        )
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_revision_diff",
                title="Workflow Evaluation Diff",
                content=diff_summary,
                metadata={"runId": run.run_id, "workflowId": workflow_id, "contentType": "json"},
                createdAt=_now(),
            ),
            state="workflow_evaluation_ready",
        )
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_validation",
                title="Workflow Evaluation Validation",
                content=validation,
                metadata={"runId": run.run_id, "workflowId": workflow_id},
                createdAt=_now(),
            ),
            state="workflow_evaluation_ready",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="completed",
            progress=100,
            step_index=len(run.steps) - 1,
            step_status="completed",
            event_kind="agent.workflow.evaluation_ready",
            event_message="Workflow evaluation generated and validated",
        )
        await self._append_assistant_message(
            updated_session,
            content=(
                "已生成 Workflow 评估结论，并准备好只追加 `description` 的修订稿。"
                "确认后可写回 Strategy Studio。"
            ),
            actions=[
                self._make_action("apply_workflow_revision", "应用评估结论", "/apply_workflow_revision", variant="primary"),
                self._make_action("artifacts", "查看评估", "/artifacts"),
            ],
            state="workflow_evaluation_ready",
        )

    async def _execute_apply_workflow_revision(self, run: AgentActionRun, session: AgentChatSession) -> None:
        revision_artifact = self._latest_artifact(session, "workflow_revision")
        if revision_artifact is None or not isinstance(revision_artifact.content, Mapping):
            raise RuntimeError("workflow revision artifact is missing")
        workflow_id = str(revision_artifact.metadata.get("workflowId") or "").strip()
        if not workflow_id:
            raise RuntimeError("workflow revision target workflowId is missing")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=65,
            step_index=len(run.steps) - 1,
            step_status="running",
            event_kind="agent.workflow.apply.requested",
            event_message="Applying workflow revision to Strategy Studio",
        )
        updated = await self._save_workflow_content(
            session,
            workflow_id,
            revision_artifact.content,
        )
        updated_session = await self._save_artifact(
            self._session_store.get_session(session.session_id),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_apply_result",
                title="Workflow Apply Result",
                content=updated,
                metadata={"runId": run.run_id, "workflowId": workflow_id},
                createdAt=_now(),
            ),
            state="workflow_applied",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="completed",
            progress=100,
            step_index=len(run.steps) - 1,
            step_status="completed",
            event_kind="agent.workflow.applied",
            event_message="Workflow revision applied",
        )
        await self._append_assistant_message(
            updated_session,
            content=f"已将 Workflow 修订稿写回 Strategy Studio：{workflow_id}。",
            actions=[self._make_action("artifacts", "查看结果", "/artifacts")],
            state="workflow_applied",
        )

    async def _update_run_state(
        self,
        run: AgentActionRun,
        *,
        status: str,
        progress: int,
        step_index: int | None,
        step_status: str | None,
        event_kind: str,
        event_message: str,
        error_message: str | None = None,
    ) -> AgentActionRun:
        previous_status = run.status
        run.status = status
        run.progress = max(0, min(int(progress), 100))
        run.updated_at = _now()
        if status == "running" and not run.started_at:
            run.started_at = run.updated_at
        if status in {"completed", "failed", "cancelled"}:
            run.finished_at = run.updated_at
        if error_message is not None:
            run.error = error_message
        elif status != "failed":
            run.error = None
        if step_index is not None and 0 <= step_index < len(run.steps) and step_status is not None:
            for index, step in enumerate(run.steps):
                if index < step_index and step.status in {"pending", "running"}:
                    step.status = "completed"
                elif index == step_index:
                    step.status = step_status
                elif status == "failed" and step.status == "running":
                    step.status = "failed"
        elif status == "failed":
            for step in run.steps:
                if step.status == "running":
                    step.status = "failed"
                    break
        elif status == "cancelled":
            for step in run.steps:
                if step.status == "running":
                    step.status = "failed"
                    break
        saved = await self._run_store.update_run(run)
        event = await self._run_store.append_event(
            run.run_id,
            AgentRunEvent(
                eventId=f"evt-{uuid4().hex[:10]}",
                runId=run.run_id,
                kind=event_kind,
                message=event_message,
                payload={"status": status, "progress": saved.progress, "error": saved.error},
                createdAt=saved.updated_at,
            ),
        )
        await self._publish_run_update(saved, event)
        if previous_status not in {"failed", "cancelled"} and status in {"failed", "cancelled"}:
            await self._report_credit_terminal_state(saved, status=status, error=error_message or saved.error)
        return saved

    async def _append_assistant_message(
        self,
        session: AgentChatSession,
        *,
        content: str,
        actions: list[AgentUiAction] | None = None,
        state: str | None = None,
    ) -> AgentChatSession:
        message = AgentMessage(
            messageId=f"msg-{uuid4().hex[:10]}",
            role="assistant",
            content=content.strip(),
            createdAt=_now(),
            actions=self._dedupe_actions(actions or []),
        )
        session.messages.append(message)
        session.updated_at = message.created_at
        if state:
            session.state = state
        saved = await self._session_store.save_session(session)
        await self._publish_session_update(saved)
        return saved

    async def _save_artifact(
        self,
        session: AgentChatSession,
        artifact: AgentArtifact,
        *,
        state: str | None = None,
    ) -> AgentChatSession:
        session.artifacts = [
            item for item in session.artifacts
            if item.type != artifact.type
        ]
        session.artifacts.append(artifact)
        session.updated_at = artifact.created_at
        if state:
            session.state = state
        saved = await self._session_store.save_session(session)
        await self._publish_session_update(saved)
        return saved

    def _build_status_text(self, session: AgentChatSession) -> str:
        runs = [item for item in self._run_store.list_runs() if item.session_id == session.session_id]
        if not runs:
            return f"session={session.session_id}\nstate={session.state}\n暂无 action run。"
        latest = runs[0]
        error_suffix = f"\nerror={latest.error}" if latest.error else ""
        return (
            f"session={session.session_id}\nstate={session.state}\n"
            f"run={latest.run_id}\naction={latest.action_id}\nstatus={latest.status}\nprogress={latest.progress}%"
            f"{error_suffix}"
        )

    def _build_artifact_text(self, session: AgentChatSession) -> str:
        if not session.artifacts:
            return "当前 session 还没有 artifacts。"
        lines = [
            f"{item.type}: {item.title}"
            for item in session.artifacts
        ]
        return "\n".join(lines)

    def _build_quick_actions(self) -> list[AgentUiAction]:
        return [
            self._make_action("help", "帮助", "/help"),
            self._make_action("examples", "示例", "/examples"),
        ]

    def _build_contextual_actions(self, session: AgentChatSession) -> list[AgentUiAction]:
        actions: list[AgentUiAction] = []
        if self._latest_artifact(session, "workflow_revision") is not None:
            actions.append(
                self._make_action(
                    "apply_workflow_revision",
                    "应用 Workflow 修改",
                    "/apply_workflow_revision",
                    variant="primary",
                ),
            )
        if session.artifacts:
            actions.append(self._make_action("artifacts", "查看 Artifacts", "/artifacts"))
        if session.state == "failed":
            actions.append(
                self._make_action("generate_strategy_intent", "生成 Strategy Intent", "/generate_strategy_intent", variant="primary")
            )
        if session.state == "awaiting_manual_strategy_intent":
            actions.extend(
                [
                    self._make_action("generate_strategy_intent", "重新生成 Strategy Intent", "/generate_strategy_intent", variant="primary"),
                    self._make_action("examples", "查看示例", "/examples"),
                ]
            )
        if session.state == "awaiting_manual_workflow_draft":
            actions.extend(
                [
                    self._make_action("generate_workflow", "重新生成 Workflow", "/generate_workflow", variant="primary"),
                    self._make_action("artifacts", "查看 Artifacts", "/artifacts"),
                ]
            )
        if session.state == "awaiting_manual_workflow_revision":
            actions.extend(
                [
                    self._make_action("modify_workflow", "重新生成 Workflow 修订稿", "/modify_workflow", variant="primary"),
                    self._make_action("artifacts", "查看 Artifacts", "/artifacts"),
                ]
            )
        if session.state == "awaiting_manual_workflow_evaluation":
            actions.extend(
                [
                    self._make_action("evaluate_workflow", "重新生成 Workflow 评估", "/evaluate_workflow", variant="primary"),
                    self._make_action("artifacts", "查看 Artifacts", "/artifacts"),
                ]
            )
        return self._dedupe_actions(actions)

    async def _remove_artifact_types(
        self,
        session: AgentChatSession,
        artifact_types: set[str],
        *,
        state: str | None = None,
    ) -> AgentChatSession:
        if not artifact_types:
            return session
        filtered = [item for item in session.artifacts if item.type not in artifact_types]
        if len(filtered) == len(session.artifacts):
            if state:
                session.state = state
            return session
        session.artifacts = filtered
        session.updated_at = _now()
        if state:
            session.state = state
        saved = await self._session_store.save_session(session)
        await self._publish_session_update(saved)
        return saved

    @staticmethod
    def _uses_auto_generation_flow(session: AgentChatSession) -> bool:
        return session.agent_id == "strategy_studio_agent" and AgentsService._session_agent_mode(session) in {None, "generate"}

    @staticmethod
    def _session_agent_mode(session: AgentChatSession) -> str | None:
        raw_mode = session.context.get("agentMode")
        if isinstance(raw_mode, str):
            normalized = raw_mode.strip().lower().replace("_", "-")
            if normalized in {"generate", "modify-workflow", "research-workflow"}:
                return normalized
        latest_request = session.messages[0].content if session.messages else ""
        if latest_request:
            match = re.search(r"\bMode:\s*(generate|modify[-_]workflow|research[-_]workflow)\b", latest_request, re.IGNORECASE)
            if match:
                normalized = match.group(1).strip().lower().replace("_", "-")
                if normalized in {"generate", "modify-workflow", "research-workflow"}:
                    return normalized
        title = (session.title or "").strip().lower()
        if "workflow" in title and "revision" in title:
            return "modify-workflow"
        return None

    def _make_action(
        self,
        action_id: str,
        label: str,
        command: str,
        *,
        requires_confirmation: bool = False,
        variant: str = "secondary",
    ) -> AgentUiAction:
        return AgentUiAction(
            actionId=action_id,
            label=label,
            command=command,
            requiresConfirmation=requires_confirmation,
            variant=variant,
        )

    def _latest_user_request(self, session: AgentChatSession) -> str:
        for message in reversed(session.messages):
            if message.role != "user":
                continue
            content = message.content.strip()
            if not content:
                continue
            command_parts = _split_agent_command(content)
            if command_parts is not None and command_parts[0] in _WORKFLOW_AGENT_COMMANDS:
                command_body = command_parts[1]
                if command_body:
                    return command_body
                continue
            if not content.startswith("/"):
                return content
        return ""

    @staticmethod
    def _latest_workflow_command_goal(session: AgentChatSession) -> str:
        for message in reversed(session.messages):
            if message.role != "user":
                continue
            command_parts = _split_agent_command(message.content)
            if command_parts is None:
                continue
            command = command_parts[0]
            if command in _WORKFLOW_REVISION_COMMAND_GOALS:
                return _WORKFLOW_REVISION_COMMAND_GOALS[command]
            if command in _WORKFLOW_EVALUATION_COMMAND_GOALS:
                return _WORKFLOW_EVALUATION_COMMAND_GOALS[command]
        return "general"

    @staticmethod
    def _workflow_revision_goal_hint(goal: str) -> str:
        hints = {
            "ee_spec": (
                "本次只优化 runtimeSpecs.eeSpec，判断当前 Exit Engine 是否符合 workflow 的交易逻辑。"
                " 用户明确要求时可同步调整节点、边、riskSpec、orderSpec 或 simulationSpec。"
            ),
            "risk_spec": (
                "本次只优化 runtimeSpecs.riskSpec，推荐适合该交易逻辑和标的/timeframe 的风控类型与规则。"
                " 用户明确要求时可同步调整节点、边、eeSpec、orderSpec 或 simulationSpec。"
            ),
            "workflow_nodes": (
                "本次聚焦 workflow 节点与边，检查交易逻辑是否可行、合理、可回测，并只修改必要的节点/连线/节点配置。"
                " 节点逻辑需要同步 runtimeSpecs 时，同时更新 Risk/EE/Order/Simulation 配置。"
            ),
            "workflow_logic_review": (
                "本次只评估 workflow 节点交易逻辑是否具有可行性、合理性和可回测性，并给出修改建议。输出保持评估结论。"
            ),
            "runtime_review": (
                "本次只评估 Risk Policy、Exit Engine、Order Spec、Simulation 四类运行配置是否匹配当前 workflow。输出保持评估结论。"
            ),
        }
        return hints.get(
            goal,
            "本次按用户命令后的目标正文执行定向 workflow 修订，只修改明确要求的节点、边或 SPEC 配置。",
        )

    @staticmethod
    def _workflow_revision_needs_node_registry(goal: str) -> bool:
        return goal in {"general", "workflow_nodes"}

    def _latest_user_request_attachments(self, session: AgentChatSession) -> list[dict[str, Any]]:
        for message in reversed(session.messages):
            if message.role != "user":
                continue
            content = message.content.strip()
            command_parts = _split_agent_command(content)
            if command_parts is not None and command_parts[0] in _WORKFLOW_AGENT_COMMANDS and command_parts[1]:
                if command_parts[0] == "/generate_strategy_intent" or self._session_agent_mode(session) == "research-workflow":
                    return list(message.attachments or [])
                return []
            if content and not content.startswith("/"):
                return list(message.attachments or [])
        return []

    def _render_conversation(self, session: AgentChatSession) -> str:
        lines: list[str] = []
        user_index = 1
        for message in session.messages[-12:]:
            if message.role != "user":
                continue
            content = message.content.strip()
            command_parts = _split_agent_command(content)
            if command_parts is not None and command_parts[0] in _WORKFLOW_AGENT_COMMANDS:
                content = command_parts[1]
            if not content or content.startswith("/"):
                continue
            if self._should_attach_request(content):
                first_line = next((line.strip() for line in content.splitlines() if line.strip()), "详见附件")
                lines.append(f"user[{user_index}]: {first_line}（完整内容见附件）")
            else:
                lines.append(f"user[{user_index}]: {content}")
            user_index += 1
        return "\n".join(lines)

    def _build_llm_variables(self, session: AgentChatSession) -> dict[str, Any]:
        latest_request = self._latest_user_request(session)
        files: list[dict[str, Any]] = []
        for entry in self._latest_user_request_attachments(session):
            if not isinstance(entry, Mapping):
                continue
            name = str(entry.get("name") or "").strip()
            content = str(entry.get("content") or "")
            if not name or not content:
                continue
            files.append(
                {
                    "name": name,
                    "content": content,
                    "mime_type": str(entry.get("mime_type") or entry.get("mimeType") or "text/plain"),
                }
            )
        if len(latest_request) > _IDEA_DESCRIPTION_ATTACHMENT_THRESHOLD:
            files.insert(
                0,
                {
                    "name": _IDEA_DESCRIPTION_ATTACHMENT_NAME,
                    "content": latest_request,
                    "mime_type": "text/plain",
                },
            )
            latest_request = (
                f"完整 research idea 描述见附件 `{_IDEA_DESCRIPTION_ATTACHMENT_NAME}`；"
                "该附件是本轮意图分析的权威正文。"
            )
        deduped_files: list[dict[str, Any]] = []
        seen_file_contents: set[str] = set()
        for item in files:
            content_key = str(item.get("content") or "")
            if content_key in seen_file_contents:
                continue
            seen_file_contents.add(content_key)
            deduped_files.append(item)
        files = deduped_files
        request_context_hint = _build_attachment_context_hint(files)
        user_language = str(session.context.get("user_language") or "").strip().lower()
        if user_language not in {"en", "zh"}:
            user_language = "en"
        return {
            "latest_user_request": latest_request,
            "conversation": self._render_conversation(session),
            "request_context_hint": request_context_hint,
            "attachment_context_hint": request_context_hint,
            "user_language": user_language,
            "response_language": "Chinese" if user_language == "zh" else "English",
            "files": files,
        }

    @staticmethod
    def _has_algorithm_attachment(variables: Mapping[str, Any]) -> bool:
        files = variables.get("files")
        if not isinstance(files, list):
            return False
        for item in files:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "").strip().lower()
            mime_type = str(item.get("mime_type") or item.get("mimeType") or "").strip().lower()
            if name.endswith(".pine") or "pinescript" in name or "pine" in mime_type:
                return True
        return False

    def _build_workflow_revision_llm_variables(
        self,
        session: AgentChatSession,
        *,
        current_workflow: Mapping[str, Any],
        workflow_id: str,
        node_registry: list[dict[str, Any]],
    ) -> dict[str, Any]:
        variables = self._build_llm_variables(session)
        workflow_goal = self._latest_workflow_command_goal(session)
        files = list(variables.get("files") or [])
        current_workflow_attachment = self._build_current_workflow_llm_attachment(
            current_workflow,
            goal=workflow_goal,
            request=str(variables.get("latest_user_request") or ""),
        )
        files.append(
            {
                "name": "current_workflow.json",
                "content": json.dumps(current_workflow_attachment, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            }
        )
        if self._workflow_revision_needs_node_registry(workflow_goal):
            files.append(
                {
                    "name": "node_registry.json",
                    "content": json.dumps(node_registry, ensure_ascii=False, indent=2),
                    "mime_type": "application/json",
                }
            )
        files.append(
            {
                "name": "workflow_schema.llm.json",
                "content": json.dumps(
                    self._build_llm_workflow_schema(self._workflow_schema, goal=workflow_goal),
                    ensure_ascii=False,
                    indent=2,
                ),
                "mime_type": "application/schema+json",
            }
        )
        attachment_context_hint = _build_attachment_context_hint(files)
        return {
            **variables,
            "target_workflow_id": workflow_id,
            "workflow_revision_goal": workflow_goal,
            "workflow_revision_goal_hint": self._workflow_revision_goal_hint(workflow_goal),
            "files": files,
            "request_context_hint": attachment_context_hint,
            "attachment_context_hint": attachment_context_hint,
            "revision_generation_hint": (
                "对 current_workflow.json 做定向修改，只返回 workflow patch，不返回完整 workflow。"
                " 附件是字段、节点、运行规格和安全语义的权威来源；无需在正文中复述附件内容。"
                " patch 只包含 changed paths；未涉及字段由系统从当前 workflow 保留。"
                " nodes 按 nodeId、edges 按 fromNodeId/toNodeId/toInputKey 合并；只返回变更项，删除项设置 _delete=true。"
                " 只有优化 Risk/EE 时才包含对应 runtimeSpecs.riskSpec 或 runtimeSpecs.eeSpec。"
                " 节点类型只使用 node_registry.json 中出现的类型，附件未列出的节点不新增；连线遵循 registry contract；字段约束遵循 workflow_schema.llm.json；"
                " derivedFeatures 遵循 schema 中的统一 bar-expression 契约：time 是纽约 HH:MM:SS，timestamp 是 UTC；raw bar field 可写作 bare name 或 bar.<field>。"
                " 输出必须是可直接解析的 JSON；除 JSON 结构定界符外，key 名称和字符串 value 内容避免双引号，改用单引号或改写文本，字符串保持单行。"
                " 如变更 symbol/timeframe 或运行模板，补充 migrationDiff.changedPaths/warnings/requiresReview。"
            ),
        }

    def _build_workflow_generation_llm_variables(
        self,
        session: AgentChatSession,
        *,
        strategy_intent: Mapping[str, Any],
        workflow_id: str,
        workflow_name: str,
        node_registry: list[dict[str, Any]],
        related_workflow: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        files: list[dict[str, Any]] = [
            {
                "name": "strategy_intent.json",
                "content": json.dumps(strategy_intent, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            },
            {
                "name": "node_registry.json",
                "content": json.dumps(node_registry, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            },
            {
                "name": "workflow_schema.llm.json",
                "content": json.dumps(
                    self._build_llm_workflow_schema(self._workflow_schema, goal="core_graph"),
                    ensure_ascii=False,
                    indent=2,
                ),
                "mime_type": "application/schema+json",
            },
        ]
        if isinstance(related_workflow, Mapping) and related_workflow:
            files.append(
                {
                    "name": "related_workflow.json",
                    "content": json.dumps(related_workflow, ensure_ascii=False, indent=2),
                    "mime_type": "application/json",
                }
            )
        attachment_context_hint = _build_attachment_context_hint(files)
        return {
            "latest_user_request": self._latest_user_request(session),
            "conversation": self._render_conversation(session),
            "target_workflow_id": workflow_id,
            "target_workflow_name": workflow_name,
            "files": files,
            "request_context_hint": attachment_context_hint,
            "attachment_context_hint": attachment_context_hint,
            "workflow_generation_attachment_purpose": _build_workflow_generation_attachment_purpose(files),
            "workflow_generation_hint": _build_workflow_generation_hint(
                has_related_workflow=isinstance(related_workflow, Mapping) and bool(related_workflow)
            ),
        }

    @staticmethod
    def _build_workflow_schema() -> dict[str, Any]:
        supported_risk_rule_types = sorted(SUPPORTED_RUNTIME_RISK_RULE_TYPES - UNIMPLEMENTED_RISK_SPEC_SETTINGS)
        supported_ee_rule_ids = sorted(SUPPORTED_EE_RULE_IDS)
        supported_node_types = sorted(WORKFLOW_NODE_TYPES - UNIMPLEMENTED_WORKFLOW_NODE_TYPES - {"decision.coded_signal"})
        risk_runtime_rule_schema = {
            "type": "object",
            "additionalProperties": True,
            "required": ["type", "enabled", "params"],
            "properties": {
                "type": {"type": "string", "enum": supported_risk_rule_types},
                "enabled": {"type": "boolean"},
                "scope": {"type": ["string", "null"], "enum": ["preEntry", "order", "position", "account", "global", None]},
                "params": {"type": "object"},
                "description": {"type": ["string", "null"]},
            },
            "not": {
                "anyOf": [
                    {"required": ["ruleType"]},
                    {"required": ["ruleId"]},
                ]
            },
        }
        risk_rule_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["ruleId", "scope", "config"],
            "properties": {
                "ruleId": {"type": "string", "enum": supported_risk_rule_types},
                "scope": {"type": "string", "enum": ["strategy", "asset", "global"]},
                "symbol": {"type": ["string", "null"]},
                "config": {"type": "object"},
            },
        }
        risk_spec_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["schemaVersion", "enabled", "mode", "scope", "target", "fallbackPolicy", "rules"],
            "properties": {
                "schemaVersion": {"type": "string", "const": "risk.v2"},
                "riskSpecId": {"type": ["string", "null"]},
                "enabled": {"type": "boolean"},
                "mode": {"type": "string", "enum": ["strategy_first", "legacy_first", "global_only"]},
                "scope": {"type": ["string", "null"], "enum": ["strategy", "asset", "global", None]},
                "target": {"type": "object"},
                "fallbackPolicy": {
                    "type": "object",
                    "required": ["whenStrategyRiskMissing"],
                    "properties": {
                        "whenStrategyRiskMissing": {"type": "string"},
                        "whenSameSymbolConflicts": {"type": "string"},
                        "whenRuleUnsupported": {"type": "string"},
                        "emitAuditEvent": {"type": "boolean"},
                    },
                    "additionalProperties": True,
                },
                "rules": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        group: {"type": "array", "items": risk_runtime_rule_schema}
                        for group in ("preEntry", "order", "position", "account", "global")
                    },
                    "description": "Executable runtime risk rule groups. Each rule must use type from supportedRuleTypes.",
                },
                "arbitration": {"type": "object"},
                "telemetry": {"type": "object"},
                "strategyRules": {"type": "array", "items": risk_rule_schema},
                "assetRules": {"type": "array", "items": risk_rule_schema},
                "globalRules": {"type": "array", "items": risk_rule_schema},
            },
            "not": {
                "anyOf": [
                    {"required": ["strategyRisk"]},
                    {"required": ["guards"]},
                    {"required": ["riskGuards"]},
                    {"required": ["policy"]},
                ]
            },
        }
        ee_rule_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["ruleId", "layer", "type"],
            "properties": {
                "ruleId": {"type": "string", "enum": supported_ee_rule_ids},
                "layer": {"type": "string", "enum": ["risk", "profit", "state"]},
                "type": {"type": "string", "minLength": 1},
                "enabled": {"type": "boolean"},
                "params": {"type": "object"},
            },
        }
        ee_layers_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["risk", "profit", "state"],
            "properties": {
                "risk": {"type": "array", "items": ee_rule_schema},
                "profit": {"type": "array", "items": ee_rule_schema},
                "state": {"type": "array", "items": ee_rule_schema},
            },
        }
        strategy_ee_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["scope", "target", "runtime", "layers"],
            "properties": {
                "templateId": {"type": ["string", "null"]},
                "scope": {"type": "string", "enum": ["strategy_position", "asset", "strategy"]},
                "target": {"type": "object"},
                "runtime": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "evaluationFrequency": {"type": "string", "enum": ["on_bar_close", "on_tick", "on_price_update"]},
                        "timeframe": {"type": ["string", "null"]},
                        "priceSource": {"type": "string", "enum": ["last", "mid", "bid", "ask", "close"]},
                        "allowIntrabarRiskExit": {"type": "boolean"},
                        "allowIntrabarProfitUpdate": {"type": "boolean"},
                    },
                },
                "layers": ee_layers_schema,
                "arbitration": {"type": "object"},
                "telemetry": {"type": "object"},
            },
        }
        ee_spec_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["schemaVersion", "enabled", "mode", "fallbackPolicy"],
            "properties": {
                "schemaVersion": {"type": "string", "const": "ee.v2"},
                "eeSpecId": {"type": ["string", "null"]},
                "enabled": {"type": "boolean"},
                "mode": {"type": "string", "enum": ["strategy_first"]},
                "strategyEESpec": strategy_ee_schema,
                "fallbackPolicy": {
                    "type": "object",
                    "required": ["whenRuleUnsupported"],
                    "properties": {
                        "whenRuleUnsupported": {"type": "string"},
                        "whenSameSymbolConflicts": {"type": "string"},
                        "whenStrategyEEMissing": {"type": "string"},
                        "emitAuditEvent": {"type": "boolean"},
                    },
                    "additionalProperties": True,
                },
            },
            "anyOf": [
                {"required": ["strategyEESpec"]},
            ],
            "not": {
                "anyOf": [
                    {"required": ["templates"]},
                    {"required": ["exits"]},
                    {"required": ["guards"]},
                    {"required": ["strategyExit"]},
                    {"required": ["exitRules"]},
                ]
            },
        }
        order_spec_schema = {
            "type": "object",
            "additionalProperties": True,
            "required": ["schemaVersion", "enabled", "mode", "defaults", "capabilities", "exitProtection"],
            "properties": {
                "schemaVersion": {"type": "string", "const": "order.v2"},
                "enabled": {"type": "boolean"},
                "mode": {"type": "string"},
                "defaults": {
                    "type": "object",
                    "required": ["orderType", "timeInForce", "allowLiveOrders", "requiresHumanReview"],
                    "properties": {
                        "orderType": {"type": "string"},
                        "timeInForce": {"type": "string"},
                        "allowLiveOrders": {"type": "boolean"},
                        "requiresHumanReview": {"type": "boolean"},
                    },
                    "additionalProperties": True,
                },
                "capabilities": {
                    "type": "object",
                    "required": ["allowedOrderTypes"],
                    "properties": {
                        "allowedOrderTypes": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["MKT", "LMT"]},
                        },
                    },
                    "additionalProperties": True,
                },
                "exitProtection": {
                    "type": "object",
                    "required": ["enabled", "trigger", "execution"],
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "trigger": {"type": "object"},
                        "execution": {"type": "object"},
                    },
                    "additionalProperties": True,
                },
            },
        }
        simulation_spec_schema = {
            "type": "object",
            "additionalProperties": True,
            "required": ["schemaVersion", "enabled"],
            "properties": {
                "schemaVersion": {"type": "string", "const": "simulation.v2"},
                "enabled": {"type": "boolean"},
                "defaultProfileId": {"type": ["string", "null"]},
                "profiles": {"type": "array", "items": {"type": "object"}},
            },
        }
        origin_schema = {
            "type": "object",
            "additionalProperties": True,
            "properties": {
                "sourceType": {"type": "string", "enum": ["manual", "agent_generated", "imported"]},
                "agentId": {"type": ["string", "null"]},
            },
        }
        workflow_metadata_schema = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "generatedFromAgent": {"type": "boolean"},
                "generatedFrom": {"type": "string"},
                "strategyIntentSource": {"type": "string"},
                "strategyIntentSummary": {"type": "string"},
                "researchSourceId": {"type": "string"},
                "researchSourceType": {"type": "string"},
                "researchSourceTitle": {"type": "string"},
                "researchSourceUrl": {"type": "string"},
                "researchEvaluationId": {"type": ["string", "null"]},
                "generatedFromResearch": {"type": "boolean"},
                "linkedWorkflowId": {"type": "string"},
                "sourceDraftWorkflowId": {"type": "string"},
                "provisionedDefault": {"type": "string"},
                "sourceWorkflowId": {"type": "string"},
            },
        }
        node_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["nodeId", "type", "title", "enabled", "config"],
            "properties": {
                "nodeId": {"type": "string", "minLength": 1},
                "type": {"type": "string", "enum": supported_node_types, "description": "Must match a node_registry.json item nodeType."},
                "title": {"type": "string", "minLength": 1},
                "description": {"type": ["string", "null"]},
                "enabled": {"type": "boolean"},
                "config": {"type": "object"},
            },
            "not": {
                "anyOf": [
                    {"required": ["id"]},
                    {"required": ["nodeType"]},
                    {"required": ["name"]},
                ]
            },
            "allOf": [
                {
                    "if": {"properties": {"type": {"const": "decision.signal_rule_engine"}}, "required": ["type"]},
                    "then": {
                        "properties": {
                            "config": {
                                "type": "object",
                                "required": ["version", "entryRules"],
                                "properties": {
                                    "version": {"type": "string", "const": "signal_rule_engine.dsl.v1"},
                                    "entryRules": {
                                        "type": "array",
                                        "minItems": 1,
                                        "items": _signal_rule_dsl_rule_schema(),
                                        "description": (
                                            "Must contain at least one enabled DSL rule. enabled defaults to true; "
                                            "a rule with enabled=false does not satisfy this requirement."
                                        ),
                                    },
                                    "exitRules": {"type": "array", "items": _signal_rule_dsl_rule_schema()},
                                    "direction": {"type": "string", "enum": ["long_only", "short_only", "long_short"]},
                                    "combine": {"type": "string", "enum": ["all", "any"]},
                                },
                            }
                        }
                    },
                }
            ],
        }
        edge_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["fromNodeId", "toNodeId", "toInputKey", "fromPath"],
            "properties": {
                "fromNodeId": {"type": "string", "minLength": 1},
                "toNodeId": {"type": "string", "minLength": 1},
                "toInputKey": {"type": "string", "minLength": 1},
                "fromPath": {"type": "string", "minLength": 1},
            },
            "not": {
                "anyOf": [
                    {"required": ["source"]},
                    {"required": ["target"]},
                    {"required": ["sourceNodeId"]},
                    {"required": ["targetNodeId"]},
                    {"required": ["inputKey"]},
                    {"required": ["targetInputKey"]},
                ]
            },
        }
        subscription_schema = {
            "type": "object",
            "required": ["symbol", "stream"],
            "properties": {
                "subscriptionId": {"type": ["string", "null"]},
                "symbol": {"type": "string", "minLength": 1},
                "stream": {"type": "string", "enum": ["bars", "ticker", "dom", "news", "calendar", "custom"]},
                "timeframe": {"type": ["string", "null"]},
                "historyLookback": {"type": ["string", "null"]},
                "realtimeRequired": {"type": "boolean"},
                "metadata": {"type": "object"},
            },
        }
        return {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://strategy-studio.local/schemas/current-workflow.schema.json",
            "title": "Strategy Studio Current Workflow",
            "type": "object",
            "additionalProperties": True,
            "required": ["workflow"],
            "properties": {
                "workflow": {
                    "type": "object",
                    "additionalProperties": True,
                    "required": [
                        "workflowId",
                        "name",
                        "category",
                        "tags",
                        "status",
                        "executionProfile",
                        "workflowConfig",
                        "universeSpec",
                        "dataSubscriptionSpec",
                        "outputContract",
                        "runtimeSpecs",
                        "simulationSpec",
                        "nodes",
                        "edges",
                        "outputNodeId",
                    ],
                    "properties": {
                        "workflowId": {"type": "string", "minLength": 1},
                        "name": {"type": "string", "minLength": 1},
                        "category": {"type": "string", "minLength": 1},
                        "description": {"type": ["string", "null"]},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "status": {"type": "string", "enum": ["draft", "active", "archived"]},
                        "executionProfile": {
                            "type": "object",
                            "required": ["mode", "timeframe", "timezone"],
                            "properties": {
                                "mode": {"type": "string", "enum": ["research", "backtest", "paper", "live", "replay"]},
                                "symbol": {"type": ["string", "null"]},
                                "timeframe": {"type": ["string", "null"]},
                                "duration": {"type": ["string", "null"]},
                                "timezone": {"type": ["string", "null"]},
                                "maxConcurrency": {"type": ["number", "null"]},
                                "subscriptionTargets": {"type": "array", "items": subscription_schema},
                            },
                        },
                        "workflowConfig": {"type": "object"},
                        "universeSpec": {
                            "type": "object",
                            "required": ["symbols", "primaryTimeframe"],
                            "properties": {
                                "symbols": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                                "instrumentType": {"type": ["string", "null"]},
                                "exchange": {"type": ["string", "null"]},
                                "currency": {"type": ["string", "null"]},
                                "primaryTimeframe": {"type": ["string", "null"]},
                            },
                        },
                        "dataSubscriptionSpec": {
                            "type": "object",
                            "required": ["subscriptions"],
                            "properties": {"subscriptions": {"type": "array", "items": subscription_schema}},
                        },
                        "outputContract": {
                            "type": "object",
                            "required": ["type", "publishable"],
                            "properties": {
                                "type": {"type": "string"},
                                "publishable": {"type": "boolean"},
                            },
                        },
                        "runtimeSpecs": {
                            "type": "object",
                            "required": ["riskSpec", "eeSpec", "orderSpec"],
                            "properties": {
                                "riskSpec": risk_spec_schema,
                                "eeSpec": ee_spec_schema,
                                "orderSpec": order_spec_schema,
                            },
                        },
                        "simulationSpec": simulation_spec_schema,
                        "nodes": {"type": "array", "minItems": 1, "items": node_schema},
                        "edges": {"type": "array", "items": edge_schema},
                        "outputNodeId": {"type": ["string", "null"]},
                        "layout": {"type": "object"},
                        "uiLayout": {"type": "object"},
                        "settings": {"type": "object"},
                        "metadata": workflow_metadata_schema,
                        "origin": origin_schema,
                        "packageBinding": {"type": "object"},
                    },
                },
                "summary": {"type": "string"},
                "changeSummary": {"type": "array", "items": {"type": "string"}},
            },
        }

    @classmethod
    def _build_llm_workflow_schema(cls, schema: Mapping[str, Any], *, goal: str = "general") -> dict[str, Any]:
        allowed_keys = {
            "$defs",
            "$ref",
            "additionalProperties",
            "allOf",
            "anyOf",
            "const",
            "else",
            "enum",
            "exclusiveMaximum",
            "exclusiveMinimum",
            "format",
            "if",
            "items",
            "maximum",
            "maxItems",
            "maxLength",
            "maxProperties",
            "minimum",
            "minItems",
            "minLength",
            "minProperties",
            "multipleOf",
            "not",
            "oneOf",
            "pattern",
            "patternProperties",
            "properties",
            "propertyNames",
            "required",
            "then",
            "type",
            "uniqueItems",
        }

        def prune(value: Any, *, preserve_member_names: bool = False) -> Any:
            if isinstance(value, Mapping):
                pruned: dict[str, Any] = {}
                for key, item in value.items():
                    key_text = str(key)
                    if preserve_member_names:
                        pruned[key_text] = prune(item)
                    elif key in {"$defs", "properties"}:
                        pruned[key_text] = prune(item, preserve_member_names=True)
                    elif key in allowed_keys:
                        pruned[key_text] = prune(item)
                return pruned
            if isinstance(value, list):
                return [prune(item) for item in value]
            return value

        result = prune(schema)
        if isinstance(result, dict):
            properties = result.get("properties")
            workflow_schema = properties.get("workflow") if isinstance(properties, Mapping) else None
            if isinstance(workflow_schema, Mapping):
                compact_workflow_schema = copy.deepcopy(dict(workflow_schema))
                workflow_properties = compact_workflow_schema.get("properties")
                nodes_schema = workflow_properties.get("nodes") if isinstance(workflow_properties, Mapping) else None
                node_items = nodes_schema.get("items") if isinstance(nodes_schema, Mapping) else None
                node_properties = node_items.get("properties") if isinstance(node_items, Mapping) else None
                node_type_schema = node_properties.get("type") if isinstance(node_properties, Mapping) else None
                node_type_enum = node_type_schema.get("enum") if isinstance(node_type_schema, Mapping) else None
                if isinstance(node_type_enum, list) and isinstance(node_type_schema, dict):
                    node_type_schema["enum"] = [
                        node_type for node_type in node_type_enum if node_type not in _PROMPT_EXCLUDED_WORKFLOW_NODE_TYPES
                    ]
                required = compact_workflow_schema.get("required")
                if isinstance(required, list):
                    compact_workflow_schema["required"] = [
                        key for key in required if key in {"nodes", "edges", "outputNodeId", "outputContract"}
                    ]
                if isinstance(properties, dict):
                    properties["workflow"] = compact_workflow_schema
                    workflow_properties = compact_workflow_schema.get("properties")
                    patch_properties = {
                        key: {"$ref": f"#/properties/workflow/properties/{key}"}
                        for key in workflow_properties
                        if key not in {"workflowId", "nodes", "edges"}
                    } if isinstance(workflow_properties, Mapping) else {}
                    node_type_schema = (
                        workflow_properties.get("nodes", {}).get("items", {}).get("properties", {}).get("type", {})
                        if isinstance(workflow_properties, Mapping)
                        else {}
                    )
                    patch_properties["nodes"] = {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["nodeId"],
                            "properties": {
                                "nodeId": {"type": "string", "minLength": 1},
                                "type": copy.deepcopy(node_type_schema),
                                "title": {"type": "string", "minLength": 1},
                                "description": {"type": ["string", "null"]},
                                "enabled": {"type": "boolean"},
                                "config": {"type": "object"},
                                "_delete": {"type": "boolean"},
                            },
                        },
                    }
                    patch_properties["edges"] = {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["fromNodeId", "toNodeId", "toInputKey"],
                            "properties": {
                                "fromNodeId": {"type": "string", "minLength": 1},
                                "toNodeId": {"type": "string", "minLength": 1},
                                "toInputKey": {"type": "string", "minLength": 1},
                                "fromPath": {"type": "string", "minLength": 1},
                                "_delete": {"type": "boolean"},
                            },
                        },
                    }
                    patch_schema = {
                        "type": "object",
                        "additionalProperties": False,
                        "minProperties": 1,
                        "properties": patch_properties,
                    }
                    properties["patch"] = patch_schema
                result["anyOf"] = [{"required": ["workflow"]}, {"required": ["patch"]}]
                result.pop("required", None)
                allowed_fields_by_goal = {
                    "core_graph": {"nodes", "edges", "outputNodeId", "outputContract"},
                    "risk_spec": {
                        "executionProfile", "workflowConfig", "universeSpec", "dataSubscriptionSpec",
                        "nodes", "edges", "outputNodeId", "outputContract", "runtimeSpecs",
                    },
                    "ee_spec": {
                        "executionProfile", "workflowConfig", "universeSpec", "dataSubscriptionSpec",
                        "nodes", "edges", "outputNodeId", "outputContract", "runtimeSpecs",
                    },
                }
                if goal in {"general", "workflow_nodes", "workflow_logic_review"}:
                    allowed_fields = set(compact_workflow_schema.get("properties") or {}) - {
                        "runtimeSpecs", "simulationSpec"
                    }
                else:
                    allowed_fields = allowed_fields_by_goal.get(goal)
                if allowed_fields is not None:
                    compact_properties = compact_workflow_schema.get("properties")
                    if isinstance(compact_properties, dict):
                        compact_workflow_schema["properties"] = {
                            key: value for key, value in compact_properties.items() if key in allowed_fields
                        }
                    compact_required = compact_workflow_schema.get("required")
                    if isinstance(compact_required, list):
                        compact_workflow_schema["required"] = [
                            key for key in compact_required if key in allowed_fields
                        ]
                    patch_properties = patch_schema.get("properties")
                    if isinstance(patch_properties, dict):
                        patch_schema["properties"] = {
                            key: value for key, value in patch_properties.items() if key in allowed_fields
                        }
                if goal in {"risk_spec", "ee_spec"}:
                    runtime_schema = compact_workflow_schema.get("properties", {}).get("runtimeSpecs")
                    runtime_properties = runtime_schema.get("properties") if isinstance(runtime_schema, Mapping) else None
                    if isinstance(runtime_properties, dict):
                        target_key = "riskSpec" if goal == "risk_spec" else "eeSpec"
                        runtime_schema["properties"] = {
                            target_key: runtime_properties[target_key]
                        }
                        runtime_schema["required"] = [target_key]
                if goal == "core_graph":
                    properties.pop("patch", None)
                    result.pop("anyOf", None)
                    result["required"] = ["workflow"]
                elif goal != "runtime_review":
                    result.pop("anyOf", None)
                    result["required"] = ["patch"]
            result["xSafetyNotes"] = [
                "LLM may omit runtimeSpecs/orderSpec/eeSpec/riskSpec/simulationSpec for new workflow drafts; the server applies safe defaults.",
                "Workflow revisions should return patch objects and only include runtimeSpecs or simulationSpec when the request targets those specs.",
                "Patch nodes merge by nodeId and patch edges merge by fromNodeId/toNodeId/toInputKey; use _delete=true for explicit removal.",
                "Node and edge types must match node_registry.json; disabled/manual-only nodes are absent from LLM node_registry.json.",
            ]
        return result if isinstance(result, dict) else {}

    @staticmethod
    def _build_current_workflow_llm_attachment(
        workflow: Mapping[str, Any],
        *,
        goal: str,
        request: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for key in (
            "workflowId",
            "name",
            "category",
            "description",
            "tags",
            "status",
            "executionProfile",
            "workflowConfig",
            "universeSpec",
            "dataSubscriptionSpec",
            "nodes",
            "edges",
            "outputNodeId",
            "outputContract",
            "metadata",
        ):
            if key in workflow:
                payload[key] = copy.deepcopy(workflow[key])
        nodes = payload.get("nodes")
        edges = payload.get("edges")
        request_text = request.casefold().strip()
        if request_text and isinstance(nodes, list) and isinstance(edges, list):
            matched_ids = {
                str(node.get("nodeId") or "")
                for node in nodes
                if isinstance(node, Mapping)
                and any(
                    candidate and candidate.casefold() in request_text
                    for candidate in (
                        str(node.get("nodeId") or "").strip(),
                        str(node.get("type") or "").strip(),
                        str(node.get("title") or "").strip(),
                    )
                )
            }
            if matched_ids:
                selected_edges = [
                    edge
                    for edge in edges
                    if isinstance(edge, Mapping)
                    and (
                        str(edge.get("fromNodeId") or "") in matched_ids
                        or str(edge.get("toNodeId") or "") in matched_ids
                    )
                ]
                selected_ids = set(matched_ids)
                for edge in selected_edges:
                    selected_ids.add(str(edge.get("fromNodeId") or ""))
                    selected_ids.add(str(edge.get("toNodeId") or ""))
                payload["nodes"] = [
                    node
                    for node in nodes
                    if isinstance(node, Mapping) and str(node.get("nodeId") or "") in selected_ids
                ]
                payload["edges"] = selected_edges
        runtime_specs = workflow.get("runtimeSpecs")
        if isinstance(runtime_specs, Mapping):
            selected_runtime: dict[str, Any] = {}
            runtime_keys_by_goal = {
                "risk_spec": ("riskSpec",),
                "ee_spec": ("eeSpec",),
                "runtime_review": ("riskSpec", "eeSpec", "orderSpec"),
            }
            for key in runtime_keys_by_goal.get(goal, ()):
                if key in runtime_specs:
                    selected_runtime[key] = copy.deepcopy(runtime_specs[key])
            if selected_runtime:
                payload["runtimeSpecs"] = selected_runtime
        if goal == "runtime_review" and "simulationSpec" in workflow:
            payload["simulationSpec"] = copy.deepcopy(workflow["simulationSpec"])
        return payload

    @staticmethod
    def _build_workflow_spec_summary_llm(summary: Mapping[str, Any], *, goal: str) -> dict[str, Any]:
        graph = summary.get("graphContract")
        graph_payload = graph if isinstance(graph, Mapping) else {}
        timeframe_rules = graph_payload.get("timeframeRules")
        timeframe_payload = timeframe_rules if isinstance(timeframe_rules, Mapping) else {}
        payload: dict[str, Any] = {
            "crossFieldSemantics": {
                "publishableOutputNodeType": graph_payload.get("finalOutputNodeType"),
                "timeframeSourceOfTruth": timeframe_payload.get("sourceOfTruth"),
                "timeframeConflictPolicy": timeframe_payload.get("conflictPolicy"),
            }
        }
        runtime_specs = summary.get("runtimeSpecs")
        runtime_payload = runtime_specs if isinstance(runtime_specs, Mapping) else {}
        selected_runtime: dict[str, Any] = {}
        if goal in {"risk_spec", "runtime_review"}:
            risk = runtime_payload.get("riskSpec")
            if isinstance(risk, Mapping):
                runtime_rules = risk.get("runtimeRules")
                rules_payload = runtime_rules if isinstance(runtime_rules, Mapping) else {}
                selected_runtime["riskSpec"] = {
                    "schemaVersion": risk.get("schemaVersion"),
                    "supportedRuleTypes": rules_payload.get("supportedRuleTypes"),
                }
        if goal in {"ee_spec", "runtime_review"}:
            ee = runtime_payload.get("eeSpec")
            if isinstance(ee, Mapping):
                strategy_rules = ee.get("strategyEERules")
                rules_payload = strategy_rules if isinstance(strategy_rules, Mapping) else {}
                selected_runtime["eeSpec"] = {
                    "schemaVersion": ee.get("schemaVersion"),
                    "supportedRuleIds": rules_payload.get("supportedRuleIds"),
                }
        if goal == "runtime_review":
            order = runtime_payload.get("orderSpec")
            if isinstance(order, Mapping):
                selected_runtime["orderSpec"] = {
                    "schemaVersion": order.get("schemaVersion"),
                    "allowedOrderTypes": order.get("allowedOrderTypes"),
                    "brokerStopTakeProfitSupport": order.get("brokerStopTakeProfitSupport"),
                }
            simulation = summary.get("simulationSpec")
            if isinstance(simulation, Mapping):
                payload["simulationSpec"] = {
                    "schemaVersion": simulation.get("schemaVersion"),
                    "purpose": simulation.get("purpose"),
                }
        if selected_runtime:
            payload["runtimeSpecs"] = selected_runtime
        return payload

    @staticmethod
    def _build_workflow_spec_summary() -> dict[str, Any]:
        supported_risk_rule_types = sorted(SUPPORTED_RUNTIME_RISK_RULE_TYPES - UNIMPLEMENTED_RISK_SPEC_SETTINGS)
        supported_risk_rule_scopes = {
            rule_type: sorted(scopes)
            for rule_type, scopes in sorted(SUPPORTED_RUNTIME_RISK_RULE_SCOPES.items())
            if rule_type not in UNIMPLEMENTED_RISK_SPEC_SETTINGS
        }
        return {
            "schema": "Strategy Studio current workflow draft",
            "workflowSchemaFamily": "current_strategy_studio_workflow",
            "metadataAllowedKeys": [
                "generatedFromAgent",
                "generatedFrom",
                "strategyIntentSource",
                "strategyIntentSummary",
                "researchSourceId",
                "researchSourceType",
                "researchSourceTitle",
                "researchSourceUrl",
                "researchEvaluationId",
                "generatedFromResearch",
                "linkedWorkflowId",
                "sourceDraftWorkflowId",
                "provisionedDefault",
                "sourceWorkflowId",
            ],
            "requiredTopLevelFields": [
                "workflowId",
                "name",
                "category",
                "executionProfile",
                "workflowConfig",
                "universeSpec",
                "dataSubscriptionSpec",
                "nodes",
                "edges",
                "outputNodeId",
                "outputContract",
                "runtimeSpecs",
                "simulationSpec",
            ],
            "graphContract": {
                "preferredFlow": "source.market_bars -> feature.indicator_pack -> decision.signal_rule_engine -> execution.trade_signal_batch",
                "requiredFlow": "source.market_bars -> feature/decision nodes -> execution.trade_signal_batch",
                "requiredMarketDataSourceNodeTypes": ["source.market_bars"],
                "requiredMarketDataEdge": {
                    "toNodeType": ["feature.indicator_pack"],
                    "toInputKey": "bars",
                    "preferredFromPath": "$.data.bars",
                },
                "requiredDecisionFeatureEdge": {
                    "fromNodeType": ["feature.indicator_pack"],
                    "toNodeType": ["decision.signal_rule_engine"],
                    "toInputKey": "features",
                    "preferredFromPath": "$",
                },
                "finalOutputNodeType": "execution.trade_signal_batch",
                "outputContract": {"type": "trade_signal_batch", "publishable": True},
                "decisionNodesAreNotFinalOutputs": [
                    "decision.signal_rule_engine",
                ],
                "generatedWorkflowNodeTypes": "Use node types from node_registry.json; agent-created research/backtest workflows use feature.indicator_pack plus decision.signal_rule_engine for vectorized signal computation.",
                "nodeConfigRequirements": {
                    "feature.indicator_pack": {
                        "featureRefs": (
                            "Feature names usable by decision.signal_rule_engine must be explicit output keys from the feature_set. "
                            "Declare custom indicator outputs in config.featureOutputs, config.outputFeatures, config.indicators[].outputs, "
                            "config.features[].outputs, or config.derivedFeatures keys. If a feature ref is not declared or computable, do not "
                            "invent it; record the unsupported logic in migrationDiff.requiresReview instead."
                        ),
                        "derivedExpressions": (
                            "Derived expressions may use raw bar fields symbol, timestamp, time, timeframe, open, high, low, close and volume "
                            "by bare name or bar.<field>. time is America/New_York HH:MM:SS; timestamp remains the original UTC instant. "
                            "Use highest/lowest(field, lookback) and [-N] for previous bars."
                        ),
                    },
                    "decision.signal_rule_engine": {
                        "required": ["config.version", "config.entryRules"],
                        "version": "Must be signal_rule_engine.dsl.v1.",
                        "entryRules": (
                            "Required machine-executable DSL rules; at least one rule must be enabled or omit enabled. "
                            "Each enabled rule needs id, left operand, operator, and right operand where needed. "
                            "Feature operands must be objects like {\"type\":\"feature\",\"ref\":\"starRating\"}; never use key/name for feature operands. "
                            "The ref value must match a built-in feature name or a declared feature.indicator_pack output key. "
                            "Supported operands are feature, bar, constant, and parameter; supported operators are gt/gte/lt/lte/eq/neq/"
                            "crosses_above/crosses_below/rising/falling/is_true/is_false."
                        ),
                    }
                },
                "edgeRules": [
                    "Every edge must set fromNodeId, toNodeId, toInputKey, and fromPath.",
                    "fromPath must match the source outputContract and target inputContracts in node_registry.json.",
                    "Only inputs with allowMultiple=true or maxConnections>1 may receive repeated edges for the same toInputKey.",
                ],
                "timeframeRules": {
                    "validExamples": ["1m", "5m", "15m", "1h", "1d"],
                    "disallowedPlaceholders": ["chart_timeframe", "timeframe", "primary_timeframe"],
                    "sourceOfTruth": "source.market_bars and dataSubscriptionSpec.subscriptions are the only business source for workflow timeframe.",
                    "derivedFields": [
                        "executionProfile.timeframe",
                        "executionProfile.subscriptionTargets[].timeframe",
                        "universeSpec.primaryTimeframe",
                        "runtimeSpecs.riskSpec.*.timeframe",
                        "runtimeSpecs.riskSpec.*.requiredTimeframe",
                        "runtimeSpecs.eeSpec.strategyEESpec.runtime.timeframe",
                        "runtimeSpecs.eeSpec.strategyEESpec.layers.*[].params.timeframe",
                        "runtimeSpecs.eeSpec.strategyEESpec.layers.*[].params.monitorTimeframe",
                        "simulationSpec.*.timeframe",
                    ],
                    "conflictPolicy": "Primary timeframe comes from matching market bars nodes and dataSubscriptionSpec. When field values disagree, report exact field paths as validation/migrationDiff errors.",
                    "defaultWhenUnknown": DEFAULT_WORKFLOW_TIMEFRAME,
                },
            },
            "runtimeSpecs": {
                "riskSpec": {
                    "required": True,
                    "schemaVersion": "risk.v2",
                    "allowedMode": ["strategy_first", "legacy_first", "global_only"],
                    "allowedFields": [
                        "schemaVersion",
                        "riskSpecId",
                        "enabled",
                        "mode",
                        "scope",
                        "target",
                        "fallbackPolicy",
                        "rules",
                        "arbitration",
                        "telemetry",
                        "strategyRules",
                        "assetRules",
                        "globalRules",
                    ],
                    "fieldSet": "schemaVersion, riskSpecId, enabled, mode, scope, target, fallbackPolicy, rules, arbitration, telemetry, strategyRules, assetRules, globalRules",
                    "mustDeclare": ["fallbackPolicy.whenStrategyRiskMissing"],
                    "runtimeRules": {
                        "field": "rules",
                        "runtimeRuleKey": "type",
                        "supportedRuleTypes": supported_risk_rule_types,
                        "supportedRuleScopes": supported_risk_rule_scopes,
                        "unsupportedExamples": [
                            "environment_gate",
                            "bar_confirmation_gate",
                            "session_gate",
                            "max_concurrent_positions",
                            "pyramiding_disabled",
                            "signal_cooldown",
                            "allowed_order_types",
                        ],
                    },
                },
                "eeSpec": {
                    "required": True,
                    "schemaVersion": "ee.v2",
                    "allowedMode": ["strategy_first"],
                    "mustDeclareOneOf": ["strategyEESpec"],
                    "mustDeclare": ["fallbackPolicy.whenRuleUnsupported"],
                    "strategyEERules": {
                        "field": "strategyEESpec.layers",
                        "runtimeRuleKey": "ruleId",
                        "supportedRuleIds": sorted(SUPPORTED_EE_RULE_IDS),
                        "unsupportedExamples": ["fixed_atr_hard_stop", "fixed_one_r_take_profit"],
                    },
                    "fieldSet": "schemaVersion, eeSpecId, enabled, mode, strategyEESpec, fallbackPolicy",
                },
                "orderSpec": {
                    "required": True,
                    "schemaVersion": "order.v2",
                    "allowedOrderTypes": ["MKT", "LMT"],
                    "brokerStopTakeProfitSupport": False,
                    "mustDeclare": [
                        "defaults.orderType",
                        "defaults.timeInForce",
                        "capabilities.allowedOrderTypes",
                        "exitProtection.trigger",
                        "exitProtection.execution",
                    ],
                },
            },
            "simulationSpec": {
                "required": True,
                "schemaVersion": "simulation.v2",
                "purpose": "research/backtest initial screening",
            },
            "safety": [
                "Generated drafts use research-safe runtime settings.",
                "Generated drafts express stop and take-profit behavior through Risk/EE/Simulation specs.",
                "Reviewed production constraints come from explicit Strategy Intent inputs.",
            ],
            "versioning": [
                "Workflow names describe the strategy idea and market context.",
                "workflow.workflowId must equal target_workflow_id.",
            ],
        }

    @staticmethod
    def _build_prompt_node_registry() -> list[dict[str, Any]]:
        registry: list[dict[str, Any]] = []
        for node_type in sorted(WORKFLOW_NODE_TYPES):
            if node_type in _PROMPT_EXCLUDED_WORKFLOW_NODE_TYPES:
                continue
            output_type = _PROMPT_NODE_OUTPUT_CONTRACT_BY_TYPE.get(node_type, "generic_object")
            compatible_paths = _PROMPT_NODE_OUTPUT_FROM_PATHS.get(output_type, ("$",))
            input_contracts = _PROMPT_NODE_INPUT_CONTRACTS_BY_TYPE.get(node_type, {})
            registry.append(
                {
                    "nodeType": node_type,
                    "category": node_type.split(".", 1)[0],
                    "configSchema": _PROMPT_NODE_CONFIG_SCHEMA_BY_TYPE.get(node_type, {"required": []}),
                    "inputContracts": input_contracts,
                    "outputContract": {
                        "objectType": output_type,
                        "primaryFromPath": compatible_paths[0],
                        "compatibleFromPaths": list(compatible_paths),
                        "type": "trade_signal_batch" if output_type == "trade_signal_batch" else "generic_object",
                        "publishable": output_type == "trade_signal_batch",
                    },
                }
            )
        return registry

    @staticmethod
    def _is_prompt_node_registry_item_allowed(item: Mapping[str, Any]) -> bool:
        node_type = str(item.get("nodeType") or item.get("node_type") or "").strip()
        if not node_type or node_type in _PROMPT_EXCLUDED_WORKFLOW_NODE_TYPES:
            return False
        status = str(item.get("status") or "").strip().lower()
        return status not in {"disabled", "deprecated", "未实现"}

    def _build_workflow_evaluation_llm_variables(
        self,
        session: AgentChatSession,
        *,
        current_workflow: Mapping[str, Any],
        workflow_id: str,
    ) -> dict[str, Any]:
        variables = self._build_llm_variables(session)
        workflow_goal = self._latest_workflow_command_goal(session)
        files = list(variables.get("files") or [])
        current_workflow_attachment = self._build_current_workflow_llm_attachment(
            current_workflow,
            goal=workflow_goal,
            request=str(variables.get("latest_user_request") or ""),
        )
        files.append(
            {
                "name": "current_workflow.json",
                "content": json.dumps(current_workflow_attachment, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            }
        )
        files.append(
            {
                "name": "workflow_spec_summary.json",
                "content": json.dumps(
                    self._build_workflow_spec_summary_llm(self._workflow_spec_summary, goal=workflow_goal),
                    ensure_ascii=False,
                    indent=2,
                ),
                "mime_type": "application/json",
            }
        )
        attachment_context_hint = _build_attachment_context_hint(files)
        return {
            **variables,
            "target_workflow_id": workflow_id,
            "workflow_evaluation_goal": workflow_goal,
            "workflow_evaluation_goal_hint": self._workflow_revision_goal_hint(workflow_goal),
            "files": files,
            "request_context_hint": attachment_context_hint,
            "attachment_context_hint": attachment_context_hint,
            "evaluation_generation_hint": (
                "基于 current_workflow.json 做结构化评估。"
                " 全量评估覆盖 Risk、EE、Order、Simulation；按输出 schema 填写建议数组和 descriptionNote。"
                " 结论保持评估建议语义，后续 apply_workflow_revision 负责写回。"
            ),
        }

    @staticmethod
    def _select_workflow_action(content: str) -> str:
        normalized = (content or "").strip().lower()
        if normalized.startswith("/modify_workflow"):
            return "modify_workflow"
        if normalized.startswith("/evaluate_workflow"):
            return "evaluate_workflow"
        evaluate_terms = (
            "评估",
            "分析",
            "推荐",
            "建议",
            "劣势",
            "风险类型",
            "风控类型",
            "退出规则",
            "evaluate",
            "assess",
            "analyze",
            "recommend",
            "suggest",
            "weakness",
        )
        modify_terms = (
            "修改",
            "改成",
            "调整为",
            "设置",
            "启用",
            "禁用",
            "新增",
            "删除",
            "update",
            "change",
            "set ",
            "enable",
            "disable",
            "add ",
            "remove",
            "tighten",
        )
        wants_evaluation = any(term in normalized for term in evaluate_terms)
        wants_modification = any(term in normalized for term in modify_terms)
        return "evaluate_workflow" if wants_evaluation and not wants_modification else "modify_workflow"

    def _build_generated_workflow_description_note(self, strategy_intent: Mapping[str, Any]) -> str:
        summary = self._string_value(strategy_intent.get("summary"), fallback="Agent generated strategy workflow.")
        risk_rules = self._collect_rule_items(strategy_intent, "risk")
        exit_rules = self._collect_rule_items(strategy_intent, "exit")
        risk_text = "; ".join(risk_rules[:3]) if risk_rules else "Use explicit position sizing, max loss, and order guardrails before live trading."
        exit_text = "; ".join(exit_rules[:3]) if exit_rules else "Use hard stop plus profit-taking rules aligned with the strategy timeframe."
        return (
            f"Agent conclusion ({_now()}): {summary} "
            f"Recommended risk controls: {risk_text} "
            f"Suggested exit rules: {exit_text} "
            "Review market regime fit, slippage assumptions, and live-order permissions before live deployment."
        )

    def _build_workflow_from_strategy_intent(
        self,
        strategy_intent: Mapping[str, Any],
        *,
        workflow_id: str,
        name: str,
    ) -> dict[str, Any]:
        symbols = self._strategy_intent_symbols(strategy_intent)
        primary_symbol = symbols[0]
        timeframe = self._strategy_intent_timeframe(strategy_intent)
        summary = self._string_value(strategy_intent.get("summary"), fallback=name)
        risk_spec = build_minimal_risk_management_spec(
            workflow_id=workflow_id,
            strategy_id=workflow_id,
            symbols=symbols,
            asset_class="NON_OPTION",
        )
        ee_spec = build_strategy_exit_engine_spec(
            workflow_id=workflow_id,
            strategy_id=workflow_id,
            symbols=symbols,
            timeframe=timeframe,
        ).model_dump(by_alias=True, mode="json")
        order_spec = build_default_order_spec()
        return {
            "workflowId": workflow_id,
            "name": name,
            "category": "research",
            "description": self._build_generated_workflow_description_note(strategy_intent),
            "tags": ["agent-generated", "strategy-intent"],
            "status": "draft",
            "executionProfile": {
                "mode": "research",
                "symbol": primary_symbol,
                "timeframe": timeframe,
                "duration": "180d",
                "timezone": "America/New_York",
            },
            "workflowConfig": {
                "runtimeMode": "research",
                "timezone": "America/New_York",
                "liveTradingEnabled": False,
            },
            "universeSpec": {
                "symbols": symbols,
                "primaryTimeframe": timeframe,
                "currency": "USD",
            },
            "dataSubscriptionSpec": {
                "subscriptions": [
                    {
                        "subscriptionId": f"bars:{primary_symbol}:{timeframe}",
                        "symbol": primary_symbol,
                        "stream": "bars",
                        "timeframe": timeframe,
                        "historyLookback": "180d",
                        "realtimeRequired": True,
                        "metadata": {"source": "agent_strategy_intent"},
                    }
                ]
            },
            "outputContract": {"type": "generic_object", "publishable": False},
            "runtimeSpecs": {
                "riskSpec": risk_spec,
                "eeSpec": ee_spec,
                "orderSpec": order_spec,
            },
            "simulationSpec": {"schemaVersion": "simulation.v2", "enabled": False},
            "nodes": [
                {
                    "nodeId": "market_bars",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "description": summary,
                    "config": {
                        "symbol": primary_symbol,
                        "timeframe": timeframe,
                        "lookbackBars": 180,
                        "source": "agent_strategy_intent",
                        "intent": strategy_intent,
                        "entryRules": self._collect_rule_items(strategy_intent, "entry"),
                        "exitRules": self._collect_rule_items(strategy_intent, "exit"),
                        "riskRules": self._collect_rule_items(strategy_intent, "risk"),
                    },
                }
            ],
            "edges": [],
            "outputNodeId": "market_bars",
            "metadata": {
                "generatedFromAgent": True,
                "strategyIntentSummary": summary,
            },
            "origin": {"sourceType": "agent_generated"},
        }

    @staticmethod
    def _string_value(value: Any, *, fallback: str = "") -> str:
        return str(value).strip() if isinstance(value, str) and value.strip() else fallback

    def _collect_rule_items(self, strategy_intent: Mapping[str, Any], key: str) -> list[str]:
        rules = strategy_intent.get("rules")
        if not isinstance(rules, Mapping):
            return []
        values = rules.get(key)
        if not isinstance(values, list):
            return []
        return [str(item).strip() for item in values if str(item).strip()]

    def _strategy_intent_symbols(self, strategy_intent: Mapping[str, Any]) -> list[str]:
        market = strategy_intent.get("market")
        values = market.get("symbols") if isinstance(market, Mapping) else None
        symbols = [str(item).strip().upper() for item in values if str(item).strip()] if isinstance(values, list) else []
        return symbols or ["MNQ"]

    @staticmethod
    def _strategy_intent_timeframe(strategy_intent: Mapping[str, Any]) -> str:
        strategy = strategy_intent.get("strategy")
        timeframe = strategy.get("timeframe") if isinstance(strategy, Mapping) else None
        return normalize_workflow_timeframe_token(timeframe) or DEFAULT_WORKFLOW_TIMEFRAME

    def _workflow_name_from_intent(self, strategy_intent: Mapping[str, Any]) -> str:
        summary = self._string_value(strategy_intent.get("summary"), fallback="Agent Generated Workflow")
        name = self._clean_generated_workflow_name(summary)
        return name[:96] or "Agent Generated Workflow"

    @staticmethod
    def _clean_generated_workflow_name(value: str) -> str:
        name = re.sub(r"\s+", " ", str(value or "")).strip()
        attachment_prefix_pattern = re.compile(
            r"^(?:"
            r"基于\s*(?:已?附加资料|附件|文件)?\s*(?:subtitle\.txt|pinescript\.pine|idea\.json)?\s*(?:的|中)?\s*"
            r"|根据\s*(?:已?附加资料|附件|文件)?\s*(?:subtitle\.txt|pinescript\.pine|idea\.json)?\s*(?:的|中)?\s*"
            r"|from\s+(?:the\s+)?(?:attachment\s+)?(?:subtitle\.txt|pinescript\.pine|idea\.json)\s*[:：-]?\s*"
            r"|based\s+on\s+(?:the\s+)?(?:attachment\s+)?(?:subtitle\.txt|pinescript\.pine|idea\.json)\s*[:：-]?\s*"
            r")",
            flags=re.IGNORECASE,
        )
        previous = None
        while previous != name:
            previous = name
            name = attachment_prefix_pattern.sub("", name).strip()
            name = re.sub(r"^[：:，,、\\-\\s]+", "", name).strip()
        name = re.sub(r"\b(?:subtitle\.txt|pinescript\.pine|idea\.json)\b", "", name, flags=re.IGNORECASE)
        name = re.sub(r"\s+", " ", name).strip(" ：:，,、-")
        return name

    def _build_workflow_revision_description_note(self, session: AgentChatSession) -> str:
        request = self._latest_user_request(session)
        request = re.sub(r"\s+", " ", request).strip()
        if not request or request.startswith("/"):
            request = "Workflow revision requested from the agent dialog."
        if len(request) > 360:
            request = request[:359].rstrip() + "…"
        return (
            f"Agent conclusion ({_now()}): {request} "
            "The revision should be reviewed for strategy weaknesses, risk policy fit, exit-rule coverage, order safety, and simulation assumptions before live deployment."
        )

    def _normalize_workflow_evaluation_payload(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise RuntimeError("workflow evaluation response did not return JSON object")
        required_string_fields = ("summary", "recommendedRiskType", "suggestedExitRule", "descriptionNote")
        result: dict[str, Any] = dict(payload)
        for field in required_string_fields:
            value = result.get(field)
            if not isinstance(value, str) or not value.strip():
                raise RuntimeError(f"workflow evaluation response missing `{field}`")
            result[field] = value.strip()
        for field in ("weaknesses", "reviewRisks", "recommendedRiskRules", "recommendedExitRules", "recommendedOrderRules", "recommendedSimulationRules"):
            value = result.get(field)
            if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
                raise RuntimeError(f"workflow evaluation response missing `{field}`")
            result[field] = [item.strip() for item in value]
        current_runtime = result.get("currentRuntime")
        if current_runtime is not None and not isinstance(current_runtime, Mapping):
            raise RuntimeError("workflow evaluation response `currentRuntime` must be an object")
        if len(result["descriptionNote"]) < 80:
            raise RuntimeError("workflow evaluation `descriptionNote` is too short")
        return result

    @staticmethod
    def _looks_like_workflow_evaluation_payload(payload: Mapping[str, Any]) -> bool:
        evaluation_fields = {
            "summary",
            "recommendedRiskType",
            "suggestedExitRule",
            "weaknesses",
            "recommendedRiskRules",
            "recommendedExitRules",
            "recommendedOrderRules",
            "recommendedSimulationRules",
            "reviewRisks",
            "currentRuntime",
            "descriptionNote",
        }
        workflow_fields = {"workflowId", "workflow_id", "nodes", "edges", "runtimeSpecs", "workflowConfig"}
        keys = set(payload.keys())
        if keys & workflow_fields:
            return False
        return len(keys & evaluation_fields) >= 2

    @staticmethod
    def _workflow_symbols(workflow: Mapping[str, Any]) -> list[str]:
        values: list[Any] = []
        universe = workflow.get("universeSpec")
        if isinstance(universe, Mapping) and isinstance(universe.get("symbols"), list):
            values.extend(universe.get("symbols") or [])
        profile = workflow.get("executionProfile")
        if isinstance(profile, Mapping):
            values.append(profile.get("symbol"))
            targets = profile.get("subscriptionTargets")
            if isinstance(targets, list):
                for target in targets:
                    if isinstance(target, Mapping):
                        values.append(target.get("symbol"))
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            if not isinstance(value, str) or not value.strip():
                continue
            symbol = value.strip().upper()
            if symbol in seen:
                continue
            seen.add(symbol)
            result.append(symbol)
        return result

    @staticmethod
    def _recommend_risk_type(risk_spec: Mapping[str, Any], workflow: Mapping[str, Any]) -> str:
        symbols = AgentsService._workflow_symbols(workflow)
        symbol_text = " ".join(symbols)
        if any(symbol in symbol_text for symbol in ("MNQ", "NQ", "MES", "ES", "YM", "RTY")):
            return "futures intraday guardrails: max risk per trade, max daily loss, position scope limit, slippage guard, and cooldown after loss."
        if any(symbol in symbol_text for symbol in ("SPY", "QQQ", "IWM")):
            return "liquid ETF risk controls: fixed fractional sizing, max notional exposure, volatility-aware stop, and daily drawdown cap."
        mode = str(risk_spec.get("mode") or "").strip()
        if mode and mode != "strategy_first":
            return f"keep {mode} risk mode, but add explicit per-trade risk, account drawdown, and order slippage limits."
        return "strategy-first layered guardrails: per-trade loss cap, account drawdown cap, max concurrent positions, and order rejection guard."

    @staticmethod
    def _recommend_exit_rule(ee_spec: Mapping[str, Any], workflow: Mapping[str, Any]) -> str:
        profile = workflow.get("executionProfile")
        timeframe = ""
        if isinstance(profile, Mapping):
            timeframe = str(profile.get("timeframe") or "").strip().lower()
        if timeframe.endswith("m") or timeframe in {"1h", "2h", "4h"}:
            return "hard stop plus R-multiple take profit, time stop for stale intraday signals, and breakeven/trailing rule after favorable movement."
        if ee_spec.get("strategyEESpec"):
            return "retain strategy exit engine, but verify each risk/profit/state layer has deterministic priority and a max holding-time exit."
        return "fixed hard stop, 2R partial/complete take profit, and state-based exit when trend or signal validity breaks."

    @staticmethod
    def _workflow_weaknesses(
        risk_spec: Mapping[str, Any],
        ee_spec: Mapping[str, Any],
        order_spec: Mapping[str, Any],
        simulation_spec: Mapping[str, Any],
    ) -> list[str]:
        weaknesses: list[str] = []
        if not risk_spec.get("fallbackPolicy"):
            weaknesses.append("risk fallback policy is missing")
        if not ee_spec.get("strategyEESpec") and not ee_spec.get("legacyAssetEESpec"):
            weaknesses.append("exit engine has no strategy or legacy asset spec")
        if not order_spec:
            weaknesses.append("order spec is missing")
        risk_guards = order_spec.get("riskGuards") if isinstance(order_spec, Mapping) else None
        if not isinstance(risk_guards, Mapping) or risk_guards.get("maxSlippageTicks") in {None, ""}:
            weaknesses.append("order slippage guard is not explicit")
        if not bool(simulation_spec.get("enabled", False)):
            weaknesses.append("simulation is disabled, so recommendations are not backtested")
        return weaknesses or ["no critical structural weakness detected from the current SPEC fields"]

    @staticmethod
    def _append_description_note(description: Any, note: str) -> str:
        existing = str(description or "").strip()
        normalized_note = note.strip()
        if not normalized_note:
            return existing
        if normalized_note in existing:
            return existing
        if not existing:
            return normalized_note
        return f"{existing}\n\n{normalized_note}"

    def _with_workflow_description_note(
        self,
        workflow: Mapping[str, Any],
        note: str,
    ) -> dict[str, Any]:
        updated = copy.deepcopy(dict(workflow))
        updated["description"] = self._append_description_note(updated.get("description"), note)
        return self._strip_removed_workflow_metadata(updated)

    @staticmethod
    def _should_attach_request(content: str) -> bool:
        return (
            len(content) > _IDEA_DESCRIPTION_ATTACHMENT_THRESHOLD
            or len([line for line in content.splitlines() if line.strip()]) > 1
        )

    @staticmethod
    def _estimate_duration_ms(action_id: str) -> int:
        estimates = {
            "generate_strategy_intent": 12_000,
            "generate_workflow": 12_000,
            "modify_workflow": 24_000,
            "evaluate_workflow": 8_000,
            "apply_workflow_revision": 12_000,
        }
        return estimates.get(action_id, 15_000)

    def _latest_artifact(self, session: AgentChatSession, artifact_type: str) -> AgentArtifact | None:
        for artifact in reversed(session.artifacts):
            if artifact.type == artifact_type:
                return artifact
        return None

    def _artifact_content(self, session: AgentChatSession, artifact_type: str) -> Any:
        artifact = self._latest_artifact(session, artifact_type)
        return artifact.content if artifact is not None else None

    async def _try_apply_manual_result(
        self,
        session: AgentChatSession,
        content: str,
    ) -> AgentChatSession | None:
        normalized = (content or "").strip()
        if not normalized:
            return None
        parsed_payload = self._parse_manual_json_object(normalized)
        workflow_payload = self._extract_workflow_content(parsed_payload) if parsed_payload is not None else None
        if isinstance(workflow_payload, Mapping) and self._accepts_manual_workflow_draft(session):
            return await self._apply_manual_workflow_draft(session, workflow_payload)
        if self._is_strategy_intent_payload(parsed_payload):
            return await self._apply_manual_strategy_intent(session, normalized)
        if parsed_payload is None and self._is_workflow_draft_input_context(session) and self._looks_like_workflow_json_text(normalized):
            return await self._append_assistant_message(
                session,
                content=(
                    "手工 `Workflow` JSON 解析失败：内容看起来是 Workflow，但不是合法 JSON。"
                    f" 错误：{self._manual_json_parse_error(normalized) or 'JSON parse failed'}。"
                    " 请重新发送合法的 Workflow JSON。JSON 字段名仍需使用结构性双引号；"
                    " key 名称和字符串 value 的内容避免双引号，必要时改用单引号或改写文本；字符串保持单行。"
                ),
                actions=self._build_contextual_actions(session),
                state=session.state,
            )
        if session.state == "awaiting_manual_strategy_intent":
            return await self._apply_manual_strategy_intent(session, normalized)
        if session.state == "awaiting_manual_workflow_evaluation":
            evaluation_payload = parsed_payload
            if evaluation_payload is not None:
                return await self._apply_manual_workflow_evaluation(session, evaluation_payload)
        if session.state == "awaiting_manual_workflow_revision" or self._session_agent_mode(session) == "modify-workflow":
            workflow_payload = parsed_payload
            if workflow_payload is not None:
                if self._looks_like_workflow_evaluation_payload(workflow_payload):
                    return await self._apply_manual_workflow_evaluation(session, workflow_payload)
                return await self._apply_manual_workflow_revision(session, workflow_payload)
        return None

    @classmethod
    def _is_strategy_intent_payload(cls, payload: Any) -> bool:
        return cls._validate_strategy_intent_payload(payload) is None

    async def _apply_manual_strategy_intent(
        self,
        session: AgentChatSession,
        raw_content: str,
    ) -> AgentChatSession:
        payload = self._parse_manual_json_object(raw_content)
        if payload is None:
            return await self._append_assistant_message(
                session,
                content=(
                    "手工 `Strategy Intent` 解析失败：内容不是合法 JSON。"
                    f" 错误：{self._manual_json_parse_error(raw_content) or 'JSON parse failed'}。"
                    "请直接发送符合预期结构的 JSON 字符串。"
                ),
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_strategy_intent",
            )
        validation_error = self._validate_strategy_intent_payload(payload)
        if validation_error is not None:
            return await self._append_assistant_message(
                session,
                content=(
                    "手工 `Strategy Intent` 校验失败："
                    f"{validation_error}。请修改后重新发送 JSON。"
                ),
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_strategy_intent",
            )
        updated_session = await self._save_artifact(
            session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="strategy_intent",
                title="Strategy Intent",
                content=payload,
                metadata={"source": "manual_user_input"},
                createdAt=_now(),
            ),
            state="intent_ready",
        )
        updated_session = await self._append_assistant_message(
            updated_session,
            content="已采纳你手工输入的 `Strategy Intent`，开始生成 Workflow draft。",
            state="intent_ready",
        )
        next_session = self._session_store.get_session(updated_session.session_id)
        next_run = await self._queue_action_run(next_session, "generate_workflow")
        self._start_action_run(next_run.run_id)
        return next_session

    def _is_workflow_draft_input_context(self, session: AgentChatSession) -> bool:
        if session.state in {
            "intent_ready",
            "running",
            "workflow_draft_ready",
            "awaiting_manual_strategy_intent",
            "awaiting_manual_workflow_draft",
        }:
            return self._latest_artifact(session, "strategy_intent") is not None
        return False

    def _accepts_manual_workflow_draft(self, session: AgentChatSession) -> bool:
        if self._is_workflow_draft_input_context(session):
            return True
        return self._session_agent_mode(session) in {"generate", "research-workflow"}

    async def _apply_manual_workflow_draft(
        self,
        session: AgentChatSession,
        workflow_payload: Mapping[str, Any],
    ) -> AgentChatSession:
        workflow_id = self._string_value(workflow_payload.get("workflowId"), fallback=f"agent-draft-{uuid4().hex[:10]}")
        workflow = self._normalize_workflow_draft_payload(
            workflow_payload,
            workflow_id=workflow_id,
            origin_source_type="manual",
            metadata={
                "generatedFromAgent": False,
                "generatedFrom": "manual_user_input",
                **self._workflow_draft_session_metadata(session),
            },
        )
        metadata = {"workflowId": workflow_id, "source": "manual_user_input"}
        updated_session = await self._save_artifact(
            session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_draft",
                title="Workflow Draft",
                content=workflow,
                metadata=metadata,
                createdAt=_now(),
            ),
            state="workflow_draft_ready",
        )
        return await self._append_assistant_message(
            updated_session,
            content="已识别并采纳你手工输入的 `Workflow` JSON。请确认后点击 `Save Workflow` 写入数据库。",
            actions=[
                self._make_action("save_workflow", "Save Workflow", "/save_workflow", variant="primary"),
                self._make_action("artifacts", "查看结果", "/artifacts"),
            ],
            state="workflow_draft_ready",
        )

    async def _apply_manual_workflow_revision(
        self,
        session: AgentChatSession,
        payload: Mapping[str, Any],
    ) -> AgentChatSession:
        target = self._extract_target_context(session, "workflow")
        workflow_id = str(target.get("workflowId") or target.get("workflow_id") or "").strip()
        if not workflow_id:
            return await self._append_assistant_message(
                session,
                content="手工 `Workflow` 导入失败：当前会话缺少目标 workflowId，请从目标 Workflow 的修改入口重新打开会话。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_revision",
            )
        workflow_patch = self._extract_workflow_patch_content(payload)
        workflow_content = self._extract_workflow_content(payload)
        current_workflow_for_diff: Mapping[str, Any] | None = None
        if isinstance(workflow_patch, Mapping):
            try:
                current_detail = await self._resolve_current_workflow_detail(session, workflow_id)
                current_workflow = current_detail.get("workflow")
            except Exception:
                current_workflow = None
            if not isinstance(current_workflow, Mapping):
                return await self._append_assistant_message(
                    session,
                    content="手工 `Workflow` patch 导入失败：无法读取当前 workflow 作为 patch 基线。",
                    actions=self._build_contextual_actions(session),
                    state="awaiting_manual_workflow_revision",
                )
            current_workflow_for_diff = current_workflow
            workflow_content = self._apply_workflow_patch(current_workflow, workflow_patch, workflow_id=workflow_id)
        if not isinstance(workflow_content, Mapping):
            if self._looks_like_workflow_evaluation_payload(payload):
                return await self._apply_manual_workflow_evaluation(session, payload)
            return await self._append_assistant_message(
                session,
                content="手工 `Workflow` 导入失败：JSON 顶层必须是 workflow 对象、包含 `workflow` 对象，或包含 `patch` 对象。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_revision",
            )
        workflow_content = self._strip_removed_workflow_metadata(workflow_content)
        validation = await self._validate_workflow_content(session, workflow_id, workflow_content)
        if not bool(validation.get("ok")):
            return await self._append_assistant_message(
                session,
                content=f"手工 `Workflow` 校验失败：{validation.get('issues')}。请修正后重新发送完整 JSON。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_revision",
            )
        workflow_content = self._validated_workflow_content(validation, workflow_content)
        runtime_validation = await self._validate_workflow_risk_ee(session, workflow_id, workflow_content)
        if not bool(runtime_validation.get("ok")):
            return await self._append_assistant_message(
                session,
                content=f"手工 `Workflow` Risk/EE 校验失败：{runtime_validation.get('issues')}。请补齐 runtimeSpecs.riskSpec / runtimeSpecs.eeSpec 后重新发送完整 JSON。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_revision",
            )
        validation = {
            **validation,
            "riskEeValidation": runtime_validation,
        }
        if current_workflow_for_diff is None:
            try:
                current_detail = await self._resolve_current_workflow_detail(session, workflow_id)
                current_workflow_for_diff = current_detail.get("workflow") if isinstance(current_detail.get("workflow"), Mapping) else None
            except Exception:
                current_workflow_for_diff = None
        diff_summary = (
            self._build_revision_diff_summary(current_workflow_for_diff, workflow_content)
            if isinstance(current_workflow_for_diff, Mapping)
            else {"changed": True, "changedPaths": [], "changedPathCount": 0, "summary": "Manual workflow JSON validated."}
        )
        artifacts = [
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_revision",
                title="Workflow Revision",
                content=dict(workflow_content),
                metadata={"workflowId": workflow_id, "source": "manual_user_input"},
                createdAt=_now(),
            ),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_revision_diff",
                title="Workflow Revision Diff",
                content=diff_summary,
                metadata={"workflowId": workflow_id, "source": "manual_user_input", "contentType": "json"},
                createdAt=_now(),
            ),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_validation",
                title="Workflow Revision Validation",
                content=validation,
                metadata={"workflowId": workflow_id, "source": "manual_user_input"},
                createdAt=_now(),
            ),
        ]
        updated_session = self._session_store.get_session(session.session_id)
        for artifact in artifacts:
            updated_session = await self._save_artifact(updated_session, artifact, state="workflow_revision_ready")
        return await self._append_assistant_message(
            updated_session,
            content="已识别并校验你手工输入的 `Workflow` JSON。确认后可写回 Strategy Studio。",
            actions=[
                self._make_action("apply_workflow_revision", "应用 Workflow 修改", "/apply_workflow_revision", variant="primary"),
                self._make_action("artifacts", "查看修订稿", "/artifacts"),
            ],
            state="workflow_revision_ready",
        )

    async def _apply_manual_workflow_evaluation(
        self,
        session: AgentChatSession,
        payload: Mapping[str, Any],
    ) -> AgentChatSession:
        target = self._extract_target_context(session, "workflow")
        workflow_id = str(target.get("workflowId") or target.get("workflow_id") or "").strip()
        if not workflow_id:
            return await self._append_assistant_message(
                session,
                content="手工 `Workflow Evaluation` 导入失败：当前会话缺少目标 workflowId，请从目标 Workflow 的修改入口重新打开会话。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_evaluation",
            )
        try:
            evaluation = self._normalize_workflow_evaluation_payload(payload)
        except RuntimeError as exc:
            return await self._append_assistant_message(
                session,
                content=f"手工 `Workflow Evaluation` 校验失败：{exc}。请粘贴符合 Workflow Evaluation schema 的 JSON。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_evaluation",
            )
        try:
            workflow_detail = await self._resolve_current_workflow_detail(session, workflow_id)
            current_workflow = workflow_detail.get("workflow")
        except Exception as exc:
            return await self._append_assistant_message(
                session,
                content=f"手工 `Workflow Evaluation` 导入失败：无法读取当前 Workflow，错误：{exc}。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_evaluation",
            )
        if not isinstance(current_workflow, Mapping):
            return await self._append_assistant_message(
                session,
                content="手工 `Workflow Evaluation` 导入失败：当前 Workflow 内容无效。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_evaluation",
            )
        revised_workflow = self._with_workflow_description_note(
            current_workflow,
            str(evaluation.get("descriptionNote") or ""),
        )
        validation = await self._validate_workflow_content(session, workflow_id, revised_workflow)
        if not bool(validation.get("ok")):
            return await self._append_assistant_message(
                session,
                content=f"手工 `Workflow Evaluation` 生成的 description 修订稿校验失败：{validation.get('issues')}。请修正后重新发送 JSON。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_evaluation",
            )
        revised_workflow = self._validated_workflow_content(validation, revised_workflow)
        runtime_validation = await self._validate_workflow_risk_ee(session, workflow_id, revised_workflow)
        if not bool(runtime_validation.get("ok")):
            return await self._append_assistant_message(
                session,
                content=f"手工 `Workflow Evaluation` Risk/EE 校验失败：{runtime_validation.get('issues')}。请修正后重新发送 JSON。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_evaluation",
            )
        validation = {
            **validation,
            "riskEeValidation": runtime_validation,
        }
        diff_summary = self._build_revision_diff_summary(current_workflow, revised_workflow)
        artifacts = [
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_evaluation",
                title="Workflow Evaluation",
                content=evaluation,
                metadata={"workflowId": workflow_id, "source": "manual_user_input", "contentType": "json"},
                createdAt=_now(),
            ),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_revision",
                title="Workflow Description Revision",
                content=revised_workflow,
                metadata={"workflowId": workflow_id, "source": "manual_workflow_evaluation"},
                createdAt=_now(),
            ),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_revision_diff",
                title="Workflow Evaluation Diff",
                content=diff_summary,
                metadata={"workflowId": workflow_id, "source": "manual_workflow_evaluation", "contentType": "json"},
                createdAt=_now(),
            ),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_validation",
                title="Workflow Evaluation Validation",
                content=validation,
                metadata={"workflowId": workflow_id, "source": "manual_workflow_evaluation"},
                createdAt=_now(),
            ),
        ]
        updated_session = self._session_store.get_session(session.session_id)
        for artifact in artifacts:
            updated_session = await self._save_artifact(updated_session, artifact, state="workflow_evaluation_ready")
        return await self._append_assistant_message(
            updated_session,
            content="已识别并校验你手工输入的 `Workflow Evaluation` JSON，并准备好只追加 `description` 的修订稿。确认后可写回 Strategy Studio。",
            actions=[
                self._make_action("apply_workflow_revision", "应用评估结论", "/apply_workflow_revision", variant="primary"),
                self._make_action("artifacts", "查看评估", "/artifacts"),
            ],
            state="workflow_evaluation_ready",
        )

    @staticmethod
    def _validate_strategy_intent_payload(payload: Any) -> str | None:
        if not isinstance(payload, Mapping):
            return "顶层必须是 JSON 对象"
        required_mapping_fields = ("market", "strategy", "rules", "constraints")
        for field in required_mapping_fields:
            if not isinstance(payload.get(field), Mapping):
                return f"`{field}` 必须是对象"
        if not isinstance(payload.get("summary"), str):
            return "`summary` 必须是字符串"
        if not isinstance(payload.get("notes"), list):
            return "`notes` 必须是数组"
        rules = payload.get("rules")
        if isinstance(rules, Mapping):
            for field in ("entry", "exit", "risk"):
                if field in rules and not isinstance(rules.get(field), list):
                    return f"`rules.{field}` 必须是数组"
        return None

    @staticmethod
    def _manual_json_candidate(raw_content: str) -> str | None:
        normalized = raw_content.strip()
        if not normalized:
            return None
        fence_match = re.search(r"```(?:json)?\s*([\s\S]+?)```", normalized, re.IGNORECASE)
        candidate = fence_match.group(1).strip() if fence_match else normalized
        return candidate if candidate.startswith("{") else None

    @classmethod
    def _parse_manual_json_object(cls, raw_content: str) -> Mapping[str, Any] | None:
        candidate = cls._manual_json_candidate(raw_content)
        if candidate is None:
            return None
        if not candidate.startswith("{"):
            return None
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, Mapping) else None

    @classmethod
    def _manual_json_parse_error(cls, raw_content: str) -> str | None:
        candidate = cls._manual_json_candidate(raw_content)
        if candidate is None:
            return None
        try:
            json.loads(candidate)
        except json.JSONDecodeError as exc:
            return f"{exc.msg} at line {exc.lineno} column {exc.colno}"
        return None

    @classmethod
    def _looks_like_workflow_json_text(cls, raw_content: str) -> bool:
        normalized = cls._manual_json_candidate(raw_content) or raw_content.strip()
        if not normalized:
            return False
        markers = (
            '"workflow"',
            '"workflowId"',
            '"nodes"',
            '"edges"',
            '"runtimeSpecs"',
            '"outputContract"',
            '"executionProfile"',
            '"workflowConfig"',
        )
        return normalized.startswith("{") and sum(1 for marker in markers if marker in normalized) >= 3

    def _extract_target_context(
        self,
        session: AgentChatSession,
        target: str,
    ) -> Mapping[str, Any]:
        payload = self._try_extract_target_context(session, target)
        if isinstance(payload, Mapping):
            return payload
        raise RuntimeError(f"{target} context marker is missing from latest request")

    def _try_extract_target_context(
        self,
        session: AgentChatSession,
        target: str,
    ) -> Mapping[str, Any] | None:
        session_context = session.context.get(target)
        if isinstance(session_context, Mapping):
            return session_context
        latest_request = self._latest_user_request(session)
        marker = "Current workflow context:"
        if marker not in latest_request:
            return None
        raw_context = latest_request.split(marker, 1)[1].strip()
        if not raw_context:
            raise RuntimeError(f"{target} context payload is empty")
        try:
            payload = json.loads(raw_context)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{target} context JSON is invalid: {exc.msg}") from exc
        if not isinstance(payload, Mapping):
            raise RuntimeError(f"{target} context must be a JSON object")
        return payload

    def _build_revision_diff_summary(
        self,
        current_value: Mapping[str, Any],
        revised_value: Mapping[str, Any],
    ) -> dict[str, Any]:
        changed_paths = self._collect_changed_paths(current_value, revised_value)
        return {
            "changed": bool(changed_paths),
            "changedPaths": changed_paths[:200],
            "changedPathCount": len(changed_paths),
            "summary": (
                "No structural changes detected."
                if not changed_paths
                else f"Detected {len(changed_paths)} changed path(s)."
            ),
        }

    @classmethod
    def _collect_changed_paths(cls, left: Any, right: Any, *, prefix: str = "") -> list[str]:
        if type(left) is not type(right):
            return [prefix or "$"]
        if isinstance(left, Mapping) and isinstance(right, Mapping):
            paths: list[str] = []
            left_keys = {str(key) for key in left.keys()}
            right_keys = {str(key) for key in right.keys()}
            for key in sorted(left_keys | right_keys):
                next_prefix = f"{prefix}.{key}" if prefix else key
                if key not in left or key not in right:
                    paths.append(next_prefix)
                    continue
                paths.extend(cls._collect_changed_paths(left[key], right[key], prefix=next_prefix))
            return paths
        if isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                return [prefix or "$"]
            paths: list[str] = []
            for index, (left_item, right_item) in enumerate(zip(left, right, strict=False)):
                next_prefix = f"{prefix}[{index}]" if prefix else f"[{index}]"
                paths.extend(cls._collect_changed_paths(left_item, right_item, prefix=next_prefix))
            return paths
        return [] if left == right else [prefix or "$"]

    @staticmethod
    def _extract_workflow_content(payload: Any) -> Mapping[str, Any] | None:
        if not isinstance(payload, Mapping):
            return None
        workflow = payload.get("workflow")
        if isinstance(workflow, Mapping):
            return workflow
        if isinstance(payload.get("nodes"), list) and isinstance(payload.get("edges"), list):
            return payload
        return None

    @staticmethod
    def _extract_workflow_patch_content(payload: Any) -> Mapping[str, Any] | None:
        if not isinstance(payload, Mapping):
            return None
        for key in ("patch", "workflowPatch", "workflow_patch"):
            value = payload.get(key)
            if isinstance(value, Mapping):
                return value
        if isinstance(payload.get("workflow"), Mapping):
            return None
        patch_keys = {
            "nodes",
            "edges",
            "outputNodeId",
            "outputContract",
            "runtimeSpecs",
            "simulationSpec",
            "executionProfile",
            "workflowConfig",
            "universeSpec",
            "dataSubscriptionSpec",
            "metadata",
        }
        if any(key in payload for key in patch_keys):
            return payload
        return None

    @classmethod
    def _merge_workflow_patch_value(cls, current: Any, patch: Any) -> Any:
        if isinstance(current, Mapping) and isinstance(patch, Mapping):
            merged = copy.deepcopy(dict(current))
            for key, value in patch.items():
                if key == "_delete":
                    continue
                merged[key] = cls._merge_workflow_patch_value(merged.get(key), value)
            return merged
        return copy.deepcopy(patch)

    @classmethod
    def _merge_workflow_patch_items(
        cls,
        current_items: Any,
        patch_items: Any,
        *,
        identity_keys: tuple[str, ...],
    ) -> list[Any]:
        current = copy.deepcopy(current_items) if isinstance(current_items, list) else []
        if not isinstance(patch_items, list):
            return copy.deepcopy(patch_items)

        def identity(item: Any) -> tuple[str, ...] | None:
            if not isinstance(item, Mapping):
                return None
            values = tuple(str(item.get(key) or "") for key in identity_keys)
            return values if all(values) else None

        positions = {item_id: index for index, item in enumerate(current) if (item_id := identity(item)) is not None}
        deleted: set[int] = set()
        for item_patch in patch_items:
            item_id = identity(item_patch)
            if item_id is None:
                current.append(copy.deepcopy(item_patch))
                continue
            position = positions.get(item_id)
            if bool(item_patch.get("_delete")):
                if position is not None:
                    deleted.add(position)
                continue
            if position is None:
                positions[item_id] = len(current)
                current.append(cls._merge_workflow_patch_value({}, item_patch))
            else:
                current[position] = cls._merge_workflow_patch_value(current[position], item_patch)
        return [item for index, item in enumerate(current) if index not in deleted]

    @classmethod
    def _apply_workflow_patch(cls, current_workflow: Mapping[str, Any], patch: Mapping[str, Any], *, workflow_id: str) -> dict[str, Any]:
        workflow = copy.deepcopy(dict(current_workflow))
        workflow["workflowId"] = workflow_id
        for key, value in patch.items():
            if key in {"workflowId", "workflow_id", "_delete"}:
                continue
            if key == "nodes":
                workflow[key] = cls._merge_workflow_patch_items(
                    workflow.get(key), value, identity_keys=("nodeId",)
                )
            elif key == "edges":
                workflow[key] = cls._merge_workflow_patch_items(
                    workflow.get(key), value, identity_keys=("fromNodeId", "toNodeId", "toInputKey")
                )
            else:
                workflow[key] = cls._merge_workflow_patch_value(workflow.get(key), value)
        return workflow

    def _normalize_workflow_draft_payload(
        self,
        workflow_payload: Mapping[str, Any],
        *,
        workflow_id: str,
        origin_source_type: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        workflow = copy.deepcopy(dict(workflow_payload))
        workflow["workflowId"] = workflow_id
        origin = workflow.get("origin")
        origin_payload = dict(origin) if isinstance(origin, Mapping) else {}
        if origin_source_type not in {"manual", "agent_generated", "imported"}:
            origin_source_type = "agent_generated"
        origin_payload["sourceType"] = origin_source_type
        workflow["origin"] = origin_payload
        existing_metadata = workflow.get("metadata")
        metadata_payload = dict(existing_metadata) if isinstance(existing_metadata, Mapping) else {}
        if metadata:
            metadata_payload.update(dict(metadata))
        for key in _WORKFLOW_METADATA_REMOVED_KEYS:
            metadata_payload.pop(key, None)
        workflow["metadata"] = metadata_payload
        normalize_workflow_payload_timeframes(workflow)
        self._normalize_workflow_payload_symbols(workflow)
        self._normalize_signal_rule_engine_feature_edges(workflow)
        return self._strip_removed_workflow_metadata(workflow)

    def _apply_generated_workflow_template_defaults(
        self,
        workflow_payload: Mapping[str, Any],
        *,
        strategy_intent: Mapping[str, Any],
        workflow_id: str,
        workflow_name: str,
    ) -> dict[str, Any]:
        template = self._build_workflow_from_strategy_intent(
            strategy_intent,
            workflow_id=workflow_id,
            name=workflow_name,
        )
        merged = copy.deepcopy(template)
        for key, value in workflow_payload.items():
            if key == "runtimeSpecs" and isinstance(value, Mapping):
                runtime_specs = dict(merged.get("runtimeSpecs") or {})
                runtime_specs.update(copy.deepcopy(dict(value)))
                merged[key] = runtime_specs
                continue
            merged[key] = copy.deepcopy(value)
        return merged

    @staticmethod
    def _strip_removed_workflow_metadata(workflow: Mapping[str, Any]) -> dict[str, Any]:
        sanitized = copy.deepcopy(dict(workflow))
        metadata = sanitized.get("metadata")
        if isinstance(metadata, Mapping):
            metadata_payload = dict(metadata)
            for key in _WORKFLOW_METADATA_REMOVED_KEYS:
                metadata_payload.pop(key, None)
            sanitized["metadata"] = metadata_payload
        return sanitized

    @staticmethod
    def _workflow_draft_session_metadata(session: AgentChatSession) -> dict[str, Any]:
        metadata: dict[str, Any] = {}
        research_idea = session.context.get("researchIdea")
        if isinstance(research_idea, Mapping):
            source_id = str(research_idea.get("sourceId") or "").strip()
            if source_id:
                metadata["researchSourceId"] = source_id
            source_type = str(research_idea.get("sourceType") or "").strip()
            if source_type:
                metadata["researchSourceType"] = source_type
            title = str(research_idea.get("title") or "").strip()
            if title:
                metadata["researchSourceTitle"] = title
            url = str(research_idea.get("url") or "").strip()
            if url:
                metadata["researchSourceUrl"] = url
        workflow_context = session.context.get("workflow")
        if isinstance(workflow_context, Mapping):
            linked_workflow_id = str(workflow_context.get("workflowId") or workflow_context.get("workflow_id") or "").strip()
            if linked_workflow_id:
                metadata["linkedWorkflowId"] = linked_workflow_id
        return metadata

    @staticmethod
    def _normalize_symbol_value(value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        return value.strip().upper()

    @classmethod
    def _workflow_primary_market_symbol(cls, workflow: Mapping[str, Any]) -> str | None:
        candidates: list[str] = []
        for node in workflow.get("nodes") or []:
            if not isinstance(node, Mapping):
                continue
            if str(node.get("type") or "") not in {"source.market_bars", "input.market_bars"}:
                continue
            config = node.get("config")
            if not isinstance(config, Mapping):
                continue
            symbol = cls._normalize_symbol_value(config.get("symbol"))
            if symbol:
                candidates.append(symbol)
        data_subscription_spec = workflow.get("dataSubscriptionSpec")
        if isinstance(data_subscription_spec, Mapping):
            for item in data_subscription_spec.get("subscriptions") or []:
                if isinstance(item, Mapping) and str(item.get("stream") or "bars") == "bars":
                    symbol = cls._normalize_symbol_value(item.get("symbol"))
                    if symbol:
                        candidates.append(symbol)
        unique = list(dict.fromkeys(candidates))
        return unique[0] if len(unique) == 1 else None

    @classmethod
    def _normalize_workflow_payload_symbols(cls, workflow: dict[str, Any]) -> None:
        symbol = cls._workflow_primary_market_symbol(workflow)
        if not symbol:
            return
        execution_profile = workflow.get("executionProfile")
        timeframe = None
        if isinstance(execution_profile, dict):
            execution_profile["symbol"] = symbol
            timeframe = execution_profile.get("timeframe")
            for item in execution_profile.get("subscriptionTargets") or []:
                if isinstance(item, dict) and str(item.get("stream") or "bars") == "bars":
                    item["symbol"] = symbol
                    item_timeframe = item.get("timeframe") or timeframe
                    item["subscriptionId"] = build_subscription_item_id("bars", symbol, item_timeframe)
        universe_spec = workflow.get("universeSpec")
        if isinstance(universe_spec, dict):
            universe_spec["symbols"] = [symbol]
        data_subscription_spec = workflow.get("dataSubscriptionSpec")
        if isinstance(data_subscription_spec, dict):
            for item in data_subscription_spec.get("subscriptions") or []:
                if isinstance(item, dict) and str(item.get("stream") or "bars") == "bars":
                    item["symbol"] = symbol
                    item_timeframe = item.get("timeframe") or timeframe
                    item["subscriptionId"] = build_subscription_item_id("bars", symbol, item_timeframe)
        for node in workflow.get("nodes") or []:
            if not isinstance(node, dict) or str(node.get("type") or "") not in {"source.market_bars", "input.market_bars"}:
                continue
            config = node.get("config")
            if isinstance(config, dict):
                config["symbol"] = symbol

    def _normalize_signal_rule_engine_feature_edges(self, workflow: dict[str, Any]) -> None:
        nodes = workflow.get("nodes")
        edges = workflow.get("edges")
        if not isinstance(nodes, list) or not isinstance(edges, list):
            return
        node_by_id: dict[str, dict[str, Any]] = {}
        existing_node_ids: set[str] = set()
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_id = str(node.get("nodeId") or "").strip()
            if not node_id:
                continue
            node_by_id[node_id] = node
            existing_node_ids.add(node_id)

        def unique_node_id(base: str) -> str:
            normalized = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_") or "features"
            candidate = normalized
            index = 2
            while candidate in existing_node_ids:
                candidate = f"{normalized}_{index}"
                index += 1
            existing_node_ids.add(candidate)
            return candidate

        def edge_key(edge: Mapping[str, Any]) -> tuple[str, str, str, str]:
            return (
                str(edge.get("fromNodeId") or ""),
                str(edge.get("toNodeId") or ""),
                str(edge.get("toInputKey") or ""),
                str(edge.get("fromPath") or "$"),
            )

        normalized_edges: list[Any] = []
        seen_edges: set[tuple[str, str, str, str]] = set()

        def append_edge(edge: dict[str, Any]) -> None:
            key = edge_key(edge)
            if key in seen_edges:
                return
            seen_edges.add(key)
            normalized_edges.append(edge)

        def feature_for_source(source_node_id: str, source_title: str, source_edge_from_path: str) -> str:
            for candidate in edges:
                if not isinstance(candidate, Mapping):
                    continue
                if (
                    str(candidate.get("fromNodeId") or "") == source_node_id
                    and str(candidate.get("toInputKey") or "") == "bars"
                ):
                    target_id = str(candidate.get("toNodeId") or "")
                    target_node = node_by_id.get(target_id)
                    if target_node and target_node.get("type") == "feature.indicator_pack":
                        return target_id
            feature_id = unique_node_id(f"{source_node_id}_features")
            feature_node = {
                "nodeId": feature_id,
                "type": "feature.indicator_pack",
                "title": f"{source_title or source_node_id} Features",
                "enabled": True,
                "config": {},
            }
            nodes.append(feature_node)
            node_by_id[feature_id] = feature_node
            append_edge(
                {
                    "fromNodeId": source_node_id,
                    "toNodeId": feature_id,
                    "toInputKey": "bars",
                    "fromPath": source_edge_from_path or "$.data.bars",
                }
            )
            return feature_id

        changed = False
        for edge in edges:
            if not isinstance(edge, dict):
                normalized_edges.append(edge)
                continue
            target_id = str(edge.get("toNodeId") or "")
            target_node = node_by_id.get(target_id)
            if target_node and target_node.get("type") == "decision.signal_rule_engine" and edge.get("toInputKey") == "bars":
                from_id = str(edge.get("fromNodeId") or "")
                from_node = node_by_id.get(from_id)
                from_type = str((from_node or {}).get("type") or "")
                if from_type == "feature.indicator_pack":
                    replacement = dict(edge)
                    replacement["toInputKey"] = "features"
                    replacement["fromPath"] = "$"
                    append_edge(replacement)
                    changed = True
                    continue
                if from_type in {"source.market_bars", "input.market_bars"}:
                    feature_id = feature_for_source(
                        from_id,
                        str((from_node or {}).get("title") or ""),
                        str(edge.get("fromPath") or "$.data.bars"),
                    )
                    append_edge(
                        {
                            "fromNodeId": feature_id,
                            "toNodeId": target_id,
                            "toInputKey": "features",
                            "fromPath": "$",
                        }
                    )
                    changed = True
                    continue
            append_edge(edge)

        if changed:
            workflow["edges"] = normalized_edges

    def _workflow_detail_from_session_context(
        self,
        session: AgentChatSession,
        workflow_id: str,
    ) -> dict[str, Any] | None:
        try:
            target = self._extract_target_context(session, "workflow")
        except RuntimeError:
            return None
        target_workflow_id = str(target.get("workflowId") or target.get("workflow_id") or "").strip()
        if workflow_id and target_workflow_id and target_workflow_id != workflow_id:
            return None
        workflow = self._extract_workflow_content(target)
        if not isinstance(workflow, Mapping):
            return None
        return {
            "workflow": dict(workflow),
            "workflowId": target_workflow_id or workflow_id,
            "versionNumber": target.get("versionNumber"),
        }

    async def _resolve_current_workflow_detail(
        self,
        session: AgentChatSession,
        workflow_id: str,
    ) -> dict[str, Any]:
        context_detail = self._workflow_detail_from_session_context(session, workflow_id)
        if context_detail is not None:
            return context_detail
        return await self._fetch_workflow_detail(session, workflow_id)

    @staticmethod
    def _extract_yaml_text(text: str | None, payload: Any) -> str:
        if isinstance(payload, Mapping):
            for key in ("yaml", "content", "text"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        raw = (text or "").strip()
        if not raw:
            return ""
        fence_match = re.search(r"```(?:yaml)?\s*([\s\S]+?)```", raw, re.IGNORECASE)
        if fence_match:
            return fence_match.group(1).strip()
        return raw

    async def _fetch_strategy_studio_node_registry(self, session: AgentChatSession) -> list[dict[str, Any]]:
        response = await self._strategy_studio_request(session, "GET", "/strategy-studio/node-registry")
        items = response.get("items")
        if isinstance(items, list):
            return [
                dict(item)
                for item in items
                if isinstance(item, Mapping) and self._is_prompt_node_registry_item_allowed(item)
            ]
        return []

    async def _fetch_workflow_detail(self, session: AgentChatSession, workflow_id: str) -> dict[str, Any]:
        return await self._strategy_studio_request(session, "GET", f"/strategy-studio/workflows/{workflow_id}")

    async def _validate_workflow_content(
        self,
        session: AgentChatSession,
        workflow_id: str,
        workflow: Mapping[str, Any],
    ) -> dict[str, Any]:
        return await self._strategy_studio_request(
            session,
            "POST",
            f"/strategy-studio/workflows/{workflow_id}/validate",
            json_payload={"workflow": workflow},
        )

    @staticmethod
    def _validated_workflow_content(
        validation: Mapping[str, Any],
        fallback: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        normalized = validation.get("normalizedWorkflow")
        if isinstance(normalized, Mapping):
            return normalized
        normalized = validation.get("normalized_workflow")
        if isinstance(normalized, Mapping):
            return normalized
        return fallback

    async def _validate_workflow_risk_ee(
        self,
        session: AgentChatSession,
        workflow_id: str,
        workflow: Mapping[str, Any],
    ) -> dict[str, Any]:
        return await self._strategy_studio_request(
            session,
            "POST",
            "/strategy-studio/specs/validate-risk-ee",
            json_payload={"workflowId": workflow_id, "workflow": workflow},
        )

    async def _save_workflow_content(
        self,
        session: AgentChatSession,
        workflow_id: str,
        workflow: Mapping[str, Any],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"workflow": self._strip_removed_workflow_metadata(workflow)}
        return await self._strategy_studio_request(
            session,
            "PUT",
            f"/strategy-studio/workflows/{workflow_id}",
            json_payload=payload,
        )

    async def _strategy_studio_request(
        self,
        session: AgentChatSession,
        method: str,
        path: str,
        *,
        json_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = self._strategy_studio_request_headers(session)
        last_connection_error: Exception | None = None
        for base_url in await self._strategy_studio_base_urls():
            try:
                async with httpx.AsyncClient(
                    base_url=base_url.rstrip("/"),
                    timeout=60.0,
                ) as client:
                    response = await client.request(
                        method,
                        path,
                        json=json_payload,
                        headers=headers,
                    )
            except httpx.RequestError as exc:
                last_connection_error = exc
                continue
            break
        else:
            if last_connection_error is not None:
                raise RuntimeError(f"Strategy Studio is unavailable: {last_connection_error}") from last_connection_error
            raise RuntimeError("Strategy Studio URL is not configured")
        if response.status_code >= 400:
            raise RuntimeError(response.text.strip() or f"Strategy Studio request failed: {path}")
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Strategy Studio returned invalid JSON for {path}") from exc

    @staticmethod
    def _strategy_studio_request_headers(session: AgentChatSession) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        context = session.context if isinstance(session.context, Mapping) else {}
        mapping = {
            "X-Cloud-User-Id": "__cloudUserId__",
            "X-Cloud-Tenant-Id": "__cloudTenantId__",
            "X-Cloud-Session-Id": "__cloudSessionId__",
            "X-Cloud-Roles": "__cloudRoles__",
            "X-Cloud-Is-Admin": "__cloudIsAdmin__",
            "X-Cloud-User-Language": "__cloudUserLanguage__",
        }
        for header, key in mapping.items():
            value = str(context.get(key) or "").strip()
            if value:
                headers[header] = value
        return headers

    async def _strategy_studio_base_urls(self) -> list[str]:
        urls: list[str] = []
        if self._service_discovery is not None:
            for name in self._STRATEGY_STUDIO_DISCOVERY_NAMES:
                try:
                    instance = await self._service_discovery.get_service(name)
                except ServiceDiscoveryError:
                    continue
                discovered = build_service_url(instance)
                if discovered:
                    urls.append(discovered)
        configured = self.settings.strategy_studio_url.strip()
        if configured:
            urls.append(configured)
        unique: list[str] = []
        seen: set[str] = set()
        for url in urls:
            normalized = url.strip().rstrip("/")
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            unique.append(normalized)
        return unique

    @staticmethod
    def _read_reference_doc(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except Exception:
            return ""

    @staticmethod
    def _build_failure_guidance(action_id: str, error_text: str) -> str:
        normalized_error = AgentsService._humanize_error_text(error_text)
        if action_id == "generate_strategy_intent":
            return (
                f"`{action_id}` 执行失败：{normalized_error}\n"
                "你可以直接在对话框里发送符合预期结构的 JSON，系统会把它当作 `Strategy Intent` 结果继续往下执行。"
            )
        if action_id == "generate_workflow":
            return (
                f"`{action_id}` 执行失败：{normalized_error}\n"
                "你可以点击 `Regenerate Workflow` 重新生成；也可以直接发送完整当前版 Workflow JSON，"
                "系统会把它作为 Workflow draft，等待你点击 `Save Workflow` 后再写入数据库。"
            )
        if action_id == "modify_workflow":
            return (
                f"`{action_id}` 执行失败：{normalized_error}\n"
                "你可以继续描述修改需求，系统会重新生成 `Workflow` 修订稿；"
                "也可以直接发送完整当前版 Workflow JSON，系统会识别、校验并作为修订稿处理。"
            )
        if action_id == "evaluate_workflow":
            return (
                f"`{action_id}` 执行失败：{normalized_error}\n"
                "你可以重新执行评估；也可以直接粘贴符合 Workflow Evaluation schema 的 JSON，"
                "系统会校验后生成只追加 `description` 的 Workflow 修订稿，并支持继续应用保存。"
            )
        return f"`{action_id}` 执行失败：{normalized_error}"

    @staticmethod
    def _dedupe_actions(actions: list[AgentUiAction]) -> list[AgentUiAction]:
        deduped: list[AgentUiAction] = []
        seen: set[tuple[str, str]] = set()
        for action in actions:
            key = (action.action_id, action.command)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(action)
        return deduped

    @staticmethod
    def _humanize_error_text(error_text: str) -> str:
        normalized = (error_text or "").strip()
        lowered = normalized.lower()
        if "all connection attempts failed" in lowered:
            return "当前无法连接到 LLM 服务，请检查模型服务地址、端口或服务进程是否可用"
        if "connection refused" in lowered:
            return "LLM 服务拒绝连接，请确认模型服务已经启动并监听正确端口"
        if (
            "readtimeout" in lowered
            or "connecttimeout" in lowered
            or "timed out" in lowered
            or "timeout" in lowered
        ):
            return "LLM 服务请求超时，请稍后重试或检查模型服务负载"
        if "server error '500" in lowered or "500 internal server error" in lowered:
            return "LLM 上游服务返回 500，请检查模型服务日志、模型路由或请求处理进程"
        if "server error '520" in lowered or "status/520" in lowered:
            return "LLM 上游网关返回 520，请检查模型服务网关或后端进程是否异常"
        if "server error '522" in lowered or "status/522" in lowered:
            return "LLM 上游网关连接超时 522，请检查模型服务是否可达、网关超时或服务负载"
        if "server error" in lowered and "/chat" in lowered:
            return "LLM 上游服务返回错误，请检查模型服务地址、网关和服务日志"
        return normalized or "未知错误"

    async def _publish_session_update(self, session: AgentChatSession) -> None:
        if self._event_publisher is None:
            return
        payload = {
            "sessionId": session.session_id,
            "agentId": session.agent_id,
            "updatedAt": session.updated_at,
            "session": session.model_dump(by_alias=True),
        }
        try:
            await self._event_publisher.publish(self.settings.session_updates_channel, payload)
        except Exception:
            pass

    async def _publish_run_update(self, run: AgentActionRun, event: AgentRunEvent | None = None) -> None:
        if self._event_publisher is None:
            return
        payload = {
            "runId": run.run_id,
            "sessionId": run.session_id,
            "agentId": run.agent_id,
            "updatedAt": run.updated_at,
            "run": run.model_dump(by_alias=True),
            "event": event.model_dump(by_alias=True) if event is not None else None,
        }
        try:
            await self._event_publisher.publish(self.settings.run_updates_channel, payload)
        except Exception:
            pass
