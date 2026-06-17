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

from src.common.risk_ee_spec import (
    build_default_order_spec,
    build_minimal_risk_management_spec,
    build_strategy_exit_engine_spec,
)
from src.llm import LlmLogStore, LlmRunResult, LlmService
from src.redis_client.pubsub import PubSubChannel

from .config import AgentsServiceSettings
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

_GENERIC_SESSION_TITLES = {
    "strategy studio v2 revision",
    "strategy studio v2 preset generation",
    "strategy studio v2 agent",
}


def _title_part(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    text = re.sub(r"\s+", " ", text)
    return (text or fallback)[:96]


def _mapping_name(value: Any) -> str | None:
    if not isinstance(value, Mapping):
        return None
    for key in ("name", "title", "workflowName", "presetName"):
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
        " 附件是本次任务的权威上下文；不得声称没有附件，也不要引用未在清单中的附件。"
    )


_STRATEGY_STUDIO_V2_INTENT_MODULE = "agents_strategy_studio_v2_intent"
_STRATEGY_STUDIO_V2_PRESET_MODULE = "agents_strategy_studio_v2_preset"
_STRATEGY_STUDIO_V2_PRESET_REVISION_MODULE = "agents_strategy_studio_v2_preset_revision"
_STRATEGY_STUDIO_V2_WORKFLOW_REVISION_MODULE = "agents_strategy_studio_v2_workflow_revision"
_STRATEGY_STUDIO_V2_WORKFLOW_EVALUATION_MODULE = "agents_strategy_studio_v2_workflow_evaluation"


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
        llm_service: LlmService,
        llm_log_store: LlmLogStore | None = None,
        event_publisher: PubSubChannel | None = None,
    ) -> None:
        self.settings = settings
        self._registry_store = registry_store
        self._session_store = session_store
        self._run_store = run_store
        self._llm_service = llm_service
        self._llm_log_store = llm_log_store
        self._event_publisher = event_publisher
        self._repo_root = Path(__file__).resolve().parents[2]
        self._preset_schema_doc = self._read_reference_doc(
            self._repo_root / "docs" / "strategy_studio" / "presets" / "preset_schema.md"
        )
        self._preset_authoring_guide = self._read_reference_doc(
            self._repo_root / "docs" / "strategy_studio" / "presets" / "preset_authoring_guide.md"
        )
        self._ai_preset_generation_guide = self._read_reference_doc(
            self._repo_root / "docs" / "strategy_studio" / "presets" / "ai_preset_generation_guide.md"
        )
        self._risk_ee_operation_guide = self._read_reference_doc(
            self._repo_root / "docs" / "strategy_studio" / "risk_ee_v2_operation_guide.md"
        )
        self._upgrade3_doc = self._read_reference_doc(
            self._repo_root / "docs" / "strategy_studio" / "strategy_studio_upgrade3.md"
        )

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
        if mode == "modify-preset":
            preset_name = _mapping_name(session.context.get("preset"))
            return session.model_copy(update={"title": f"Revision: {_title_part(preset_name, 'Preset')}"})
        if mode == "generate":
            preset_name = _mapping_name(session.context.get("preset"))
            return session.model_copy(update={"title": f"New Preset: {_title_part(preset_name, 'Untitled Preset')}"})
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
        return await self._append_assistant_message(
            session,
            content=self._build_session_welcome(session),
            actions=self._build_quick_actions(),
            state="awaiting_user_input",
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
        if mode in {"modify-preset", "modify-workflow"}:
            action_id = (
                "modify_preset"
                if mode == "modify-preset"
                else self._select_workflow_action(command)
            )
            run = await self._queue_action_run(session, action_id)
            asyncio.create_task(self._execute_action_run(run.run_id))
            if action_id == "evaluate_workflow":
                label = "Workflow 评估"
                message_text = f"已收到你的分析请求，开始生成 `{label}` 与 description 修订稿。"
            else:
                label = "Preset" if mode == "modify-preset" else "Workflow"
                message_text = f"已收到你的修改需求，开始生成 `{label}` 修订稿。"
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content=message_text,
                state="running",
            )
        if self._uses_auto_generation_flow(session):
            run = await self._queue_action_run(session, "generate_strategy_intent")
            asyncio.create_task(self._execute_action_run(run.run_id))
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content="已收到你的需求，开始生成 `Strategy Intent`；若成功会继续生成 `Preset`。",
                state="running",
            )
        return await self._append_assistant_message(
            session,
            content=(
                "已收到你的需求。我可以先生成 `Strategy Intent`，再生成 `Preset`。"
                " 如果你已经准备好了，也可以直接执行 `/generate_preset_yaml`。"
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

    async def trigger_action(self, session_id: str, action_id: str) -> AgentActionTriggerResponse:
        session = self._session_store.get_session(session_id)
        self._registry_store.get_agent(session.agent_id)
        run = await self._queue_action_run(session, action_id)
        asyncio.create_task(self._execute_action_run(run.run_id))
        return AgentActionTriggerResponse(run=run)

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
            "modify_preset": [
                ("load_context", "Load current preset context"),
                ("revise_preset", "Generate revised preset"),
                ("validate_preset", "Validate revised preset"),
            ],
            "apply_preset_revision": [
                ("load_revision", "Load revised preset"),
                ("write_preset", "Write preset back to Strategy Studio"),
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
                    "- `/artifacts`：查看已生成的 intent、preset、workflow revision、validation 等结果。\n"
                    "- `/generate_strategy_intent`：从需求生成 Strategy Intent。\n"
                    "- `/generate_preset_yaml`：从 Strategy Intent 生成 SPEC V2 Preset。\n"
                    "- `/create_workflow_from_preset`：把当前 Preset 导入 Studio 并创建 Workflow。\n"
                    "- `/modify_preset`：基于当前 Preset 生成修订稿。\n"
                    "- `/evaluate_workflow`：评估当前 Workflow，生成策略劣势、推荐风控类型、建议退出规则，并准备只更新 description 的修订稿。\n"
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
        if lowered in {"/generate_strategy_intent", "/generate_preset_yaml"}:
            action_id = lowered[1:]
            run = await self._queue_action_run(session, action_id)
            asyncio.create_task(self._execute_action_run(run.run_id))
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content=f"已开始执行 `{action_id}`。",
                state="running",
            )
        command_name = lowered.split(maxsplit=1)[0]
        if command_name in {"/modify_preset", "/modify_workflow", "/evaluate_workflow"}:
            action_id = command_name[1:]
            run = await self._queue_action_run(session, action_id)
            asyncio.create_task(self._execute_action_run(run.run_id))
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content=f"已开始执行 `{action_id}`。",
                state="running",
            )
        if lowered == "/create_workflow_from_preset":
            preset_artifact = self._latest_artifact(session, "preset_yaml")
            if preset_artifact is None:
                return await self._append_assistant_message(
                    session,
                    content="当前还没有可用的 Preset，请先执行 `/generate_preset_yaml`。",
                    actions=[self._make_action("generate_preset_yaml", "生成 Preset", "/generate_preset_yaml", variant="primary")],
                    state="awaiting_user_input",
                )
            run = await self._queue_action_run(session, "create_workflow_from_preset")
            asyncio.create_task(self._execute_action_run(run.run_id))
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content="已开始把当前 Preset 导入 Strategy Studio 并创建 Workflow。",
                state="running",
            )
        if lowered == "/confirm create_workflow_from_preset":
            run = await self._queue_action_run(session, "create_workflow_from_preset")
            asyncio.create_task(self._execute_action_run(run.run_id))
            return await self._append_assistant_message(
                self._session_store.get_session(session.session_id),
                content="已确认并开始创建 Workflow。",
                state="running",
            )
        return await self._append_assistant_message(
            session,
            content=f"未知命令：{command}",
            actions=self._build_quick_actions(),
            state=session.state,
        )

    async def _queue_action_run(self, session: AgentChatSession, action_id: str) -> AgentActionRun:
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
            },
            createdAt=now,
        )
        saved = await self._run_store.save_run(run, [event])
        await self._publish_run_update(saved, event)
        return saved

    async def _execute_action_run(self, run_id: str) -> None:
        run = self._run_store.get_run(run_id)
        session = self._session_store.get_session(run.session_id)
        try:
            await self._update_run_state(run, status="running", progress=10, step_index=0, step_status="running", event_kind="run.started", event_message="Action started")
            if run.action_id == "generate_strategy_intent":
                await self._execute_generate_strategy_intent(run, session)
            elif run.action_id == "generate_preset_yaml":
                await self._execute_generate_preset_yaml(run, session)
            elif run.action_id == "create_workflow_from_preset":
                await self._execute_create_workflow_from_preset(run, session)
            elif run.action_id == "modify_preset":
                await self._execute_modify_preset(run, session)
            elif run.action_id == "apply_preset_revision":
                await self._execute_apply_preset_revision(run, session)
            elif run.action_id == "modify_workflow":
                await self._execute_modify_workflow(run, session)
            elif run.action_id == "evaluate_workflow":
                await self._execute_evaluate_workflow(run, session)
            elif run.action_id == "apply_workflow_revision":
                await self._execute_apply_workflow_revision(run, session)
            else:
                raise RuntimeError(f"unsupported action: {run.action_id}")
        except Exception as exc:
            LOGGER.warning(
                "Agents action failed: session_id=%s run_id=%s action_id=%s error=%s",
                session.session_id,
                run_id,
                run.action_id,
                str(exc),
                exc_info=True,
            )
            failed_run = self._run_store.get_run(run_id)
            await self._update_run_state(
                failed_run,
                status="failed",
                progress=100,
                step_index=None,
                step_status=None,
                event_kind="run.failed",
                event_message=str(exc),
                error_message=str(exc),
            )
            latest_session = self._session_store.get_session(session.session_id)
            latest_session.state = (
                "awaiting_manual_strategy_intent"
                if run.action_id == "generate_strategy_intent"
                else "awaiting_manual_preset_yaml"
                if run.action_id == "generate_preset_yaml"
                else "awaiting_manual_workflow_revision"
                if run.action_id == "modify_workflow"
                else "awaiting_manual_workflow_evaluation"
                if run.action_id == "evaluate_workflow"
                else "failed"
            )
            await self._append_assistant_message(
                latest_session,
                content=self._build_failure_guidance(run.action_id, str(exc)),
                actions=self._build_contextual_actions(latest_session),
                state=latest_session.state,
            )

    async def _execute_generate_strategy_intent(self, run: AgentActionRun, session: AgentChatSession) -> None:
        session = await self._remove_artifact_types(
            self._session_store.get_session(session.session_id),
            {"strategy_intent", "preset_yaml", "preset_validation", "workflow_summary"},
            state="running",
        )
        llm_variables = self._build_llm_variables(session)
        prompt_result = await self._llm_service.run(
            module=_STRATEGY_STUDIO_V2_INTENT_MODULE,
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
            content="已生成 `Strategy Intent`，开始生成 `Preset`。",
            state="running",
        )
        next_run = await self._queue_action_run(
            self._session_store.get_session(updated_session.session_id),
            "generate_preset_yaml",
        )
        asyncio.create_task(self._execute_action_run(next_run.run_id))

    async def _execute_generate_preset_yaml(self, run: AgentActionRun, session: AgentChatSession) -> None:
        session = await self._remove_artifact_types(
            self._session_store.get_session(session.session_id),
            {"preset_yaml", "preset_validation", "workflow_summary"},
            state="running",
        )
        strategy_intent = self._artifact_content(session, "strategy_intent")
        if not isinstance(strategy_intent, Mapping):
            raise RuntimeError("strategy intent artifact is missing; cannot generate preset yaml")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=40,
            step_index=min(1, len(run.steps) - 1),
            step_status="running",
            event_kind="llm.requested",
            event_message="Generating preset YAML",
        )
        node_registry = await self._fetch_strategy_studio_node_registry()
        llm_variables = self._build_preset_llm_variables_with_registry(session, node_registry)
        prompt_result, preset_content, validation = await self._generate_validated_preset_with_single_retry(
            run=run,
            session=session,
            llm_variables=llm_variables,
        )
        preset_content = self._with_preset_workflow_description_note(
            preset_content,
            self._build_generated_workflow_description_note(strategy_intent),
        )
        validation = await self._validate_preset_content(preset_content, content_type="json")
        if not bool(validation.get("ok")):
            raise RuntimeError(f"preset validation failed after description update: {validation.get('issues')}")
        normalized_preset = validation.get("normalizedPreset")
        if isinstance(normalized_preset, Mapping):
            preset_content = normalized_preset
        artifacts = [
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="preset_yaml",
                title="Preset JSON",
                content=preset_content,
                metadata={"model": prompt_result.model or "", "runId": run.run_id, "contentType": "json"},
                createdAt=_now(),
            ),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="preset_validation",
                title="Preset Validation",
                content=validation,
                metadata={"runId": run.run_id, "contentType": "json"},
                createdAt=_now(),
            ),
        ]
        updated_session = self._session_store.get_session(session.session_id)
        for artifact in artifacts:
            updated_session = await self._save_artifact(updated_session, artifact, state="preset_ready")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="completed",
            progress=100,
            step_index=len(run.steps) - 1,
            step_status="completed",
            event_kind="agent.preset.validated",
            event_message="Preset generated and validated",
        )
        await self._append_assistant_message(
            updated_session,
            content="已生成并校验 Preset。如需继续写入 Strategy Studio 并创建 Workflow，可直接点击“创建 Workflow”。",
            actions=[
                self._make_action("create_workflow_from_preset", "创建 Workflow", "/create_workflow_from_preset", variant="primary"),
                self._make_action("artifacts", "查看 Preset", "/artifacts"),
            ],
            state="preset_ready",
        )

    async def _generate_validated_preset_with_single_retry(
        self,
        *,
        run: AgentActionRun,
        session: AgentChatSession,
        llm_variables: Mapping[str, Any],
    ) -> tuple[LlmRunResult, Mapping[str, Any], dict[str, Any]]:
        prompt_result = await self._llm_service.run(
            module=_STRATEGY_STUDIO_V2_PRESET_MODULE,
            variables=dict(llm_variables),
            request_id=f"{run.run_id}-preset-yaml",
            max_attempts=1,
        )
        if not prompt_result.ok:
            raise RuntimeError(prompt_result.error or "preset yaml generation failed")
        preset_content, validation = await self._extract_and_validate_preset_response(prompt_result)
        if bool(validation.get("ok")):
            return prompt_result, preset_content, validation

        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=70,
            step_index=min(1, len(run.steps) - 1),
            step_status="running",
            event_kind="llm.retry_requested",
            event_message="Preset validation failed; requesting one repair pass",
        )
        repair_variables = self._build_preset_repair_llm_variables(
            llm_variables,
            preset_content=preset_content,
            validation=validation,
        )
        repaired_result = await self._llm_service.run(
            module=_STRATEGY_STUDIO_V2_PRESET_MODULE,
            variables=repair_variables,
            request_id=f"{run.run_id}-preset-yaml-repair",
            max_attempts=1,
        )
        if not repaired_result.ok:
            raise RuntimeError(repaired_result.error or "preset repair generation failed")
        repaired_preset, repaired_validation = await self._extract_and_validate_preset_response(repaired_result)
        if bool(repaired_validation.get("ok")):
            return repaired_result, repaired_preset, repaired_validation

        await self._save_artifact(
            self._session_store.get_session(session.session_id),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="preset_validation",
                title="Preset Validation",
                content=repaired_validation,
                metadata={"runId": run.run_id, "contentType": "json"},
                createdAt=_now(),
            ),
            state="awaiting_manual_preset_yaml",
        )
        issues = repaired_validation.get("issues")
        raise RuntimeError(f"preset validation failed after one repair pass: {issues}")

    async def _extract_and_validate_preset_response(
        self,
        prompt_result: LlmRunResult,
    ) -> tuple[Mapping[str, Any], dict[str, Any]]:
        preset_content = self._extract_preset_content(prompt_result.json_payload)
        if not isinstance(preset_content, Mapping):
            raise RuntimeError("preset response did not return JSON object")
        validation = await self._validate_preset_content(preset_content, content_type="json")
        normalized_preset = validation.get("normalizedPreset")
        if isinstance(normalized_preset, Mapping):
            preset_content = normalized_preset
        return preset_content, validation

    def _build_preset_repair_llm_variables(
        self,
        llm_variables: Mapping[str, Any],
        *,
        preset_content: Mapping[str, Any],
        validation: Mapping[str, Any],
    ) -> dict[str, Any]:
        variables = dict(llm_variables)
        base_hint = str(llm_variables.get("preset_generation_hint") or "").strip()
        repair_hint = self._build_preset_repair_hint(
            preset_content=preset_content,
            validation=validation,
        )
        variables["preset_generation_hint"] = "\n".join(
            part for part in [base_hint, repair_hint] if part
        )
        files = variables.get("files")
        if isinstance(files, list):
            variables["attachment_context_hint"] = _build_attachment_context_hint(files)
        return variables

    def _build_preset_repair_hint(
        self,
        *,
        preset_content: Mapping[str, Any],
        validation: Mapping[str, Any],
    ) -> str:
        return (
            "Preset 首次校验失败。请继续只依据既有附件清单生成修正版，不要新增附件引用。\n"
            "你必须修复以下校验问题：\n"
            f"{self._format_preset_validation_report(validation)}\n"
            "上一次失败的 preset JSON 如下，请在此基础上修正并返回完整新对象：\n"
            f"{json.dumps(preset_content, ensure_ascii=False, indent=2)}"
        )

    @staticmethod
    def _format_preset_validation_report(validation: Mapping[str, Any]) -> str:
        lines = ["Preset validation failed."]
        for issue in validation.get("issues", []):
            if not isinstance(issue, Mapping):
                continue
            severity = str(issue.get("severity") or "error").strip() or "error"
            path = str(issue.get("path") or "preset").strip() or "preset"
            message = str(issue.get("message") or "").strip() or "unknown validation error"
            lines.append(f"[{severity}] {path}: {message}")
        if len(lines) == 1:
            lines.append("No structured issues were returned.")
        return "\n".join(lines)

    async def _execute_create_workflow_from_preset(self, run: AgentActionRun, session: AgentChatSession) -> None:
        preset_artifact = self._latest_artifact(session, "preset_yaml")
        preset_content = preset_artifact.content if preset_artifact is not None else None
        preset_content_type = "yaml"
        if preset_artifact is not None:
            preset_content_type = str(preset_artifact.metadata.get("contentType") or "yaml").strip().lower() or "yaml"
        if isinstance(preset_content, str):
            if not preset_content.strip():
                raise RuntimeError("preset yaml artifact is missing")
        elif not isinstance(preset_content, Mapping):
            raise RuntimeError("preset yaml artifact is missing")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=45,
            step_index=min(1, len(run.steps) - 1),
            step_status="running",
            event_kind="agent.preset.import.requested",
            event_message="Importing preset into Strategy Studio",
        )
        imported = await self._import_preset_content(preset_content, content_type=preset_content_type)
        preset = imported.get("preset")
        if not isinstance(preset, Mapping):
            raise RuntimeError("preset import response is invalid")
        preset_id = str(preset.get("presetId") or preset.get("preset_id") or "").strip()
        if not preset_id:
            raise RuntimeError("preset import did not return preset id")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=75,
            step_index=len(run.steps) - 1,
            step_status="running",
            event_kind="agent.workflow.create.requested",
            event_message="Creating workflow from imported preset",
        )
        workflow_response = await self._install_preset(preset_id)
        updated_session = await self._save_artifact(
            session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="workflow_summary",
                title="Workflow Summary",
                content=workflow_response,
                metadata={"runId": run.run_id, "presetId": preset_id},
                createdAt=_now(),
            ),
            state="workflow_ready",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="completed",
            progress=100,
            step_index=len(run.steps) - 1,
            step_status="completed",
            event_kind="agent.workflow.created",
            event_message="Workflow created from preset",
        )
        workflow = workflow_response.get("workflow")
        workflow_name = ""
        if isinstance(workflow, Mapping):
            workflow_name = str(workflow.get("name") or workflow.get("workflowId") or "").strip()
        await self._append_assistant_message(
            updated_session,
            content=f"已在 Strategy Studio 中创建 Workflow{f'：{workflow_name}' if workflow_name else ''}。",
            actions=[self._make_action("artifacts", "查看结果", "/artifacts")],
            state="workflow_ready",
        )

    async def _execute_modify_preset(self, run: AgentActionRun, session: AgentChatSession) -> None:
        target = self._extract_target_context(session, "preset")
        preset_id = str(target.get("presetId") or target.get("preset_id") or "").strip()
        if not preset_id:
            raise RuntimeError("modify_preset requires current preset context with presetId")
        preset_detail = await self._fetch_preset_detail(preset_id)
        current_preset = preset_detail.get("preset")
        if not isinstance(current_preset, Mapping):
            raise RuntimeError("current preset detail is invalid")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=40,
            step_index=min(1, len(run.steps) - 1),
            step_status="running",
            event_kind="llm.requested",
            event_message="Generating preset revision",
        )
        node_registry = await self._fetch_strategy_studio_node_registry()
        llm_variables = self._build_preset_revision_llm_variables(
            session,
            current_preset=current_preset,
            preset_id=preset_id,
            node_registry=node_registry,
        )
        prompt_result = await self._llm_service.run(
            module=_STRATEGY_STUDIO_V2_PRESET_REVISION_MODULE,
            variables=llm_variables,
            request_id=f"{run.run_id}-preset-revision",
            max_attempts=1,
        )
        if not prompt_result.ok:
            raise RuntimeError(prompt_result.error or "preset revision generation failed")
        revised_preset, validation = await self._extract_and_validate_preset_response(prompt_result)
        revised_preset = self._with_preset_workflow_description_note(
            revised_preset,
            self._build_workflow_revision_description_note(session),
        )
        validation = await self._validate_preset_content(revised_preset, content_type="json")
        if not bool(validation.get("ok")):
            raise RuntimeError(f"preset revision validation failed after description update: {validation.get('issues')}")
        normalized_preset = validation.get("normalizedPreset")
        if isinstance(normalized_preset, Mapping):
            revised_preset = normalized_preset
        diff_summary = self._build_revision_diff_summary(current_preset, revised_preset)
        updated_session = self._session_store.get_session(session.session_id)
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="preset_revision",
                title="Preset Revision",
                content=revised_preset,
                metadata={"runId": run.run_id, "presetId": preset_id, "contentType": "json", "model": prompt_result.model or ""},
                createdAt=_now(),
            ),
            state="preset_revision_ready",
        )
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="preset_revision_diff",
                title="Preset Revision Diff",
                content=diff_summary,
                metadata={"runId": run.run_id, "presetId": preset_id, "contentType": "json"},
                createdAt=_now(),
            ),
            state="preset_revision_ready",
        )
        updated_session = await self._save_artifact(
            updated_session,
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="preset_validation",
                title="Preset Revision Validation",
                content=validation,
                metadata={"runId": run.run_id, "presetId": preset_id, "contentType": "json"},
                createdAt=_now(),
            ),
            state="preset_revision_ready",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="completed",
            progress=100,
            step_index=len(run.steps) - 1,
            step_status="completed",
            event_kind="agent.preset.revision_ready",
            event_message="Preset revision generated and validated",
        )
        await self._append_assistant_message(
            updated_session,
            content="已生成并校验 Preset 修订稿。确认后可写回 Strategy Studio。",
            actions=[
                self._make_action("apply_preset_revision", "应用 Preset 修改", "/apply_preset_revision", variant="primary"),
                self._make_action("artifacts", "查看修订稿", "/artifacts"),
            ],
            state="preset_revision_ready",
        )

    async def _execute_apply_preset_revision(self, run: AgentActionRun, session: AgentChatSession) -> None:
        revision_artifact = self._latest_artifact(session, "preset_revision")
        if revision_artifact is None or not isinstance(revision_artifact.content, Mapping):
            raise RuntimeError("preset revision artifact is missing")
        preset_id = str(revision_artifact.metadata.get("presetId") or "").strip()
        if not preset_id:
            raise RuntimeError("preset revision target presetId is missing")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=65,
            step_index=len(run.steps) - 1,
            step_status="running",
            event_kind="agent.preset.apply.requested",
            event_message="Applying preset revision to Strategy Studio",
        )
        updated = await self._update_preset_content(preset_id, revision_artifact.content, content_type="json")
        updated_session = await self._save_artifact(
            self._session_store.get_session(session.session_id),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="preset_apply_result",
                title="Preset Apply Result",
                content=updated,
                metadata={"runId": run.run_id, "presetId": preset_id},
                createdAt=_now(),
            ),
            state="preset_applied",
        )
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="completed",
            progress=100,
            step_index=len(run.steps) - 1,
            step_status="completed",
            event_kind="agent.preset.applied",
            event_message="Preset revision applied",
        )
        await self._append_assistant_message(
            updated_session,
            content=f"已将 Preset 修订稿写回 Strategy Studio：{preset_id}。",
            actions=[self._make_action("artifacts", "查看结果", "/artifacts")],
            state="preset_applied",
        )

    async def _execute_modify_workflow(self, run: AgentActionRun, session: AgentChatSession) -> None:
        target = self._extract_target_context(session, "workflow")
        workflow_id = str(target.get("workflowId") or target.get("workflow_id") or "").strip()
        if not workflow_id:
            raise RuntimeError("modify_workflow requires current workflow context with workflowId")
        workflow_detail = await self._fetch_workflow_detail(workflow_id)
        current_workflow = workflow_detail.get("workflow")
        if not isinstance(current_workflow, Mapping):
            raise RuntimeError("current workflow detail is invalid")
        await self._update_run_state(
            self._run_store.get_run(run.run_id),
            status="running",
            progress=40,
            step_index=min(1, len(run.steps) - 1),
            step_status="running",
            event_kind="llm.requested",
            event_message="Generating workflow revision",
        )
        node_registry = await self._fetch_strategy_studio_node_registry()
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
        revised_workflow = self._extract_workflow_content(prompt_result.json_payload)
        if not isinstance(revised_workflow, Mapping):
            raise RuntimeError("workflow revision response did not return workflow object")
        revised_workflow = self._with_workflow_description_note(
            revised_workflow,
            self._build_workflow_revision_description_note(session),
        )
        validation = await self._validate_workflow_content(workflow_id, revised_workflow)
        if not bool(validation.get("ok")):
            raise RuntimeError(f"workflow revision validation failed: {validation.get('issues')}")
        runtime_validation = await self._validate_workflow_risk_ee(workflow_id, revised_workflow)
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
        workflow_detail = await self._fetch_workflow_detail(workflow_id)
        current_workflow = workflow_detail.get("workflow")
        if not isinstance(current_workflow, Mapping):
            raise RuntimeError("current workflow detail is invalid")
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
        validation = await self._validate_workflow_content(workflow_id, revised_workflow)
        if not bool(validation.get("ok")):
            raise RuntimeError(f"workflow evaluation description validation failed: {validation.get('issues')}")
        runtime_validation = await self._validate_workflow_risk_ee(workflow_id, revised_workflow)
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
                "确认后可写回 Strategy Studio，再使用 sync to preset 同步到 Preset 描述。"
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
        source_workspace_id = self._extract_target_source_workspace_id(session, revision_artifact.content)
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
            workflow_id,
            revision_artifact.content,
            source_workspace_id=source_workspace_id,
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
        run.status = status
        run.progress = max(0, min(int(progress), 100))
        run.updated_at = _now()
        if status == "running" and not run.started_at:
            run.started_at = run.updated_at
        if status in {"completed", "failed"}:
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
        if self._latest_artifact(session, "preset_yaml") is not None:
            actions.append(
                self._make_action(
                    "create_workflow_from_preset",
                    "创建 Workflow",
                    "/create_workflow_from_preset",
                    variant="primary",
                ),
            )
        if self._latest_artifact(session, "preset_revision") is not None:
            actions.append(
                self._make_action(
                    "apply_preset_revision",
                    "应用 Preset 修改",
                    "/apply_preset_revision",
                    variant="primary",
                ),
            )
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
            if self._latest_artifact(session, "strategy_intent") is not None:
                actions.extend(
                    [
                        self._make_action("generate_preset_yaml", "生成 Preset", "/generate_preset_yaml", variant="primary"),
                        self._make_action("generate_strategy_intent", "重新生成 Strategy Intent", "/generate_strategy_intent", variant="secondary"),
                    ]
                )
            else:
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
        if session.state == "awaiting_manual_preset_yaml":
            actions.extend(
                [
                    self._make_action("generate_preset_yaml", "重新生成 Preset", "/generate_preset_yaml", variant="primary"),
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
            if normalized in {"generate", "modify-preset", "modify-workflow"}:
                return normalized
        latest_request = session.messages[0].content if session.messages else ""
        if latest_request:
            match = re.search(r"\bMode:\s*(generate|modify[-_]preset|modify[-_]workflow)\b", latest_request, re.IGNORECASE)
            if match:
                normalized = match.group(1).strip().lower().replace("_", "-")
                if normalized in {"generate", "modify-preset", "modify-workflow"}:
                    return normalized
        title = (session.title or "").strip().lower()
        if "workflow" in title and "revision" in title:
            return "modify-workflow"
        if "preset" in title and "revision" in title:
            return "modify-preset"
        return None

    @staticmethod
    def _build_session_welcome(session: AgentChatSession) -> str:
        mode = AgentsService._session_agent_mode(session)
        if mode == "modify-workflow":
            return (
                "已创建 Workflow 修改/评估会话。你可以直接评估当前 Workflow、描述修改需求，"
                "或粘贴 Workflow Evaluation JSON / 完整 Workflow JSON；"
                "系统会识别、校验并生成可应用的修订稿。"
            )
        if mode == "modify-preset":
            return (
                "已创建 Preset 修改会话。你可以描述修改需求，系统会生成 `Preset` 修订稿；"
                "也可以使用 `/help`、`/examples`。"
            )
        return (
            "已创建 Agents 会话。你可以直接描述策略需求；"
            "Strategy Studio 需求会自动开始生成 `Strategy Intent` 和 `Preset`。"
            "也可以使用 `/help`、`/examples`。"
        )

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
            if message.role == "user" and not message.content.strip().startswith("/"):
                return message.content.strip()
        return ""

    def _render_conversation(self, session: AgentChatSession) -> str:
        lines: list[str] = []
        user_index = 1
        for message in session.messages[-12:]:
            if message.role != "user":
                continue
            content = message.content.strip()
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
        latest_request_summary = latest_request
        if self._should_attach_request(latest_request):
            files.append(
                {
                    "name": "strategy_request.md",
                    "content": latest_request,
                    "mime_type": "text/markdown",
                }
            )
            latest_request_summary = "完整需求见附件 `strategy_request.md`。"
        request_context_hint = _build_attachment_context_hint(files)
        return {
            "latest_user_request": latest_request_summary,
            "conversation": self._render_conversation(session),
            "request_context_hint": request_context_hint,
            "attachment_context_hint": request_context_hint,
            "files": files,
        }

    def _build_preset_llm_variables(self, session: AgentChatSession) -> dict[str, Any]:
        variables: dict[str, Any] = {
            "preset_generation_hint": (
                "请依据附件 `strategy_intent.json`、`preset_schema.md`、"
                "`preset_authoring_guide.md`、`ai_preset_generation_guide.md`、`risk_ee_v2_operation_guide.md` 和 `node_registry.json` 生成 Strategy Studio SPEC V2 Preset；"
                "不要沿用任何 V1 workflow / V1 strategy 语义；"
                "严格遵循 node_registry 里的 `outputContract` / `inputContracts` 约定来选择 edge 的 `fromPath`；"
                "只有 inputContracts 显式标记 allowMultiple=true 或 maxConnections>1 的输入才允许多条边连接到同一个 toInputKey；"
                "必须生成完整 runtimeSpecs.riskSpec / runtimeSpecs.eeSpec / runtimeSpecs.orderSpec；"
                "riskSpec 必须显式声明 fallbackPolicy.whenStrategyRiskMissing；"
                "eeSpec 必须显式声明 strategyEESpec 或 legacyAssetEESpec，legacy 时必须声明 fallbackPolicy.whenStrategyEEMissing=use_legacy_asset_ee；"
                " workflow.description 必须包含简短 Agent 结论：策略主要劣势、推荐风控类型、建议退出规则和人工复核点；"
                "不要复述历史对话，也不要把原始策略描述再次展开到正文中。"
            ),
            "files": [],
        }
        strategy_intent = self._artifact_content(session, "strategy_intent")
        files = list(variables["files"])
        if isinstance(strategy_intent, Mapping):
            files.append(
                {
                    "name": "strategy_intent.json",
                    "content": json.dumps(strategy_intent, ensure_ascii=False, indent=2),
                    "mime_type": "application/json",
                }
            )
        if self._preset_schema_doc.strip():
            files.append(
                {
                    "name": "preset_schema.md",
                    "content": self._preset_schema_doc,
                    "mime_type": "text/markdown",
                }
            )
        if self._preset_authoring_guide.strip():
            files.append(
                {
                    "name": "preset_authoring_guide.md",
                    "content": self._preset_authoring_guide,
                    "mime_type": "text/markdown",
                }
            )
        if self._ai_preset_generation_guide.strip():
            files.append(
                {
                    "name": "ai_preset_generation_guide.md",
                    "content": self._ai_preset_generation_guide,
                    "mime_type": "text/markdown",
                }
            )
        if self._risk_ee_operation_guide.strip():
            files.append(
                {
                    "name": "risk_ee_v2_operation_guide.md",
                    "content": self._risk_ee_operation_guide,
                    "mime_type": "text/markdown",
                }
            )
        variables["files"] = files
        variables["attachment_context_hint"] = _build_attachment_context_hint(files)
        return variables

    def _build_preset_llm_variables_with_registry(
        self,
        session: AgentChatSession,
        node_registry: list[dict[str, Any]],
    ) -> dict[str, Any]:
        variables = self._build_preset_llm_variables(session)
        files = list(variables["files"])
        files.append(
            {
                "name": "node_registry.json",
                "content": json.dumps(node_registry, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            }
        )
        variables["files"] = files
        variables["attachment_context_hint"] = _build_attachment_context_hint(files)
        return variables

    def _build_preset_revision_llm_variables(
        self,
        session: AgentChatSession,
        *,
        current_preset: Mapping[str, Any],
        preset_id: str,
        node_registry: list[dict[str, Any]],
    ) -> dict[str, Any]:
        variables = self._build_llm_variables(session)
        files = list(variables.get("files") or [])
        files.append(
            {
                "name": "current_preset.json",
                "content": json.dumps(current_preset, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            }
        )
        files.append(
            {
                "name": "node_registry.json",
                "content": json.dumps(node_registry, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            }
        )
        if self._preset_schema_doc.strip():
            files.append({"name": "preset_schema.md", "content": self._preset_schema_doc, "mime_type": "text/markdown"})
        if self._preset_authoring_guide.strip():
            files.append({"name": "preset_authoring_guide.md", "content": self._preset_authoring_guide, "mime_type": "text/markdown"})
        if self._ai_preset_generation_guide.strip():
            files.append({"name": "ai_preset_generation_guide.md", "content": self._ai_preset_generation_guide, "mime_type": "text/markdown"})
        if self._risk_ee_operation_guide.strip():
            files.append({"name": "risk_ee_v2_operation_guide.md", "content": self._risk_ee_operation_guide, "mime_type": "text/markdown"})
        if self._upgrade3_doc.strip():
            files.append({"name": "strategy_studio_upgrade3.md", "content": self._upgrade3_doc, "mime_type": "text/markdown"})
        attachment_context_hint = _build_attachment_context_hint(files)
        return {
            **variables,
            "target_preset_id": preset_id,
            "files": files,
            "request_context_hint": attachment_context_hint,
            "attachment_context_hint": attachment_context_hint,
            "revision_generation_hint": (
                "这是对现有 SPEC V2 preset 的定向修改，不是从零生成。"
                " 必须保留未被用户明确修改的结构与字段，不能切回 V1 语义。"
                " runtimeSpecs 必须包含 riskSpec/eeSpec/orderSpec，riskSpec.schemaVersion=risk.v2，eeSpec.schemaVersion=ee.v2。"
                " riskSpec 必须显式声明 fallbackPolicy.whenStrategyRiskMissing。"
                " eeSpec 必须显式声明 strategyEESpec 或 legacyAssetEESpec；legacy 时必须声明 fallbackPolicy.whenStrategyEEMissing=use_legacy_asset_ee。"
                " 所有新增或修改的 edge 必须严格遵循 node_registry 中 outputContract/inputContracts；只有 allowMultiple=true 或 maxConnections>1 的输入才允许同一 toInputKey 多边连接。"
                " 如变更 symbol/timeframe 或 risk/EE template，必须同步输出 migrationDiff.changedPaths/warnings/requiresReview。"
                " 输出完整修订后的 preset JSON 对象。"
            ),
        }

    def _build_workflow_revision_llm_variables(
        self,
        session: AgentChatSession,
        *,
        current_workflow: Mapping[str, Any],
        workflow_id: str,
        node_registry: list[dict[str, Any]],
    ) -> dict[str, Any]:
        variables = self._build_llm_variables(session)
        files = list(variables.get("files") or [])
        files.append(
            {
                "name": "current_workflow.json",
                "content": json.dumps(current_workflow, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            }
        )
        files.append(
            {
                "name": "node_registry.json",
                "content": json.dumps(node_registry, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            }
        )
        if self._preset_schema_doc.strip():
            files.append({"name": "preset_schema.md", "content": self._preset_schema_doc, "mime_type": "text/markdown"})
        if self._preset_authoring_guide.strip():
            files.append({"name": "preset_authoring_guide.md", "content": self._preset_authoring_guide, "mime_type": "text/markdown"})
        if self._ai_preset_generation_guide.strip():
            files.append({"name": "ai_preset_generation_guide.md", "content": self._ai_preset_generation_guide, "mime_type": "text/markdown"})
        if self._risk_ee_operation_guide.strip():
            files.append({"name": "risk_ee_v2_operation_guide.md", "content": self._risk_ee_operation_guide, "mime_type": "text/markdown"})
        if self._upgrade3_doc.strip():
            files.append({"name": "strategy_studio_upgrade3.md", "content": self._upgrade3_doc, "mime_type": "text/markdown"})
        attachment_context_hint = _build_attachment_context_hint(files)
        return {
            **variables,
            "target_workflow_id": workflow_id,
            "files": files,
            "request_context_hint": attachment_context_hint,
            "attachment_context_hint": attachment_context_hint,
            "revision_generation_hint": (
                "这是对现有 SPEC V2 workflow 的定向修改，不是重建整个 workflow。"
                " 必须尽量保留现有节点、边、runtime specs、simulation specs 和 metadata，"
                " 只实现用户明确要求的变更，并保持可通过 Strategy Studio validate。"
                " 用户可以只要求修改 `Risk Policy`、`Exit Engine`、`Order Spec`、`Simulation` 四类配置中的任意一类或多类；"
                " 对应字段分别是 runtimeSpecs.riskSpec、runtimeSpecs.eeSpec、runtimeSpecs.orderSpec、simulationSpec。"
                " 如果用户只要求评估/分析/建议，则可以不改节点与 runtime 配置，但必须把评估结论追加到 workflow.description。"
                " description 追加内容需要覆盖：策略劣势、推荐风控类型、建议退出规则、需要人工复核的风险点。"
                " runtimeSpecs 必须包含 riskSpec/eeSpec/orderSpec，riskSpec.schemaVersion=risk.v2，eeSpec.schemaVersion=ee.v2。"
                " riskSpec 必须显式声明 fallbackPolicy.whenStrategyRiskMissing。"
                " eeSpec 必须显式声明 strategyEESpec 或 legacyAssetEESpec；legacy 时必须声明 fallbackPolicy.whenStrategyEEMissing=use_legacy_asset_ee。"
                " 所有新增或修改的 edge 必须严格遵循 node_registry 中 outputContract/inputContracts；只有 allowMultiple=true 或 maxConnections>1 的输入才允许同一 toInputKey 多边连接。"
                " 如变更 symbol/timeframe 或 risk/EE template，必须同步输出 migrationDiff.changedPaths/warnings/requiresReview。"
            ),
        }

    def _build_workflow_evaluation_llm_variables(
        self,
        session: AgentChatSession,
        *,
        current_workflow: Mapping[str, Any],
        workflow_id: str,
    ) -> dict[str, Any]:
        variables = self._build_llm_variables(session)
        files = list(variables.get("files") or [])
        files.append(
            {
                "name": "current_workflow.json",
                "content": json.dumps(current_workflow, ensure_ascii=False, indent=2),
                "mime_type": "application/json",
            }
        )
        if self._risk_ee_operation_guide.strip():
            files.append({"name": "risk_ee_v2_operation_guide.md", "content": self._risk_ee_operation_guide, "mime_type": "text/markdown"})
        if self._upgrade3_doc.strip():
            files.append({"name": "strategy_studio_upgrade3.md", "content": self._upgrade3_doc, "mime_type": "text/markdown"})
        attachment_context_hint = _build_attachment_context_hint(files)
        return {
            **variables,
            "target_workflow_id": workflow_id,
            "files": files,
            "request_context_hint": attachment_context_hint,
            "attachment_context_hint": attachment_context_hint,
            "evaluation_generation_hint": (
                "只评估当前 SPEC V2 workflow，不要修改节点、边、runtimeSpecs、simulationSpec 或其他业务配置。"
                " 必须基于附件 current_workflow.json 输出结构化评估结论，覆盖 Risk Policy、Exit Engine、Order Spec、Simulation 四类配置。"
                " 输出 JSON 必须额外包含 recommendedOrderRules 与 recommendedSimulationRules 两个字符串数组；"
                " recommendedOrderRules 至少 1 条，必须评估 orderSpec 的订单类型、TIF、滑点、报价新鲜度、无报价拒单、限价/市价保护、人工复核或 live 权限；"
                " recommendedSimulationRules 至少 1 条，必须评估 simulationSpec 的 enabled/profile/dataSource/executionModel/slippage/commission/useRiskSpec/useEESpec/useOrderSpec 与仿真验收缺口。"
                " descriptionNote 必须是一段可追加到 workflow.description 的中文结论，包含策略劣势、Risk 建议、EE 建议、Order 建议、Simulation 建议、人工复核风险点。"
                " 不得声称已应用配置修改；只有后续 apply_workflow_revision 才能写回。"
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
            "Review market regime fit, slippage assumptions, and live-order permissions before syncing this workflow to a preset."
        )

    def _build_workflow_revision_description_note(self, session: AgentChatSession) -> str:
        request = self._latest_user_request(session)
        request = re.sub(r"\s+", " ", request).strip()
        if not request or request.startswith("/"):
            request = "Workflow revision requested from the agent dialog."
        if len(request) > 360:
            request = request[:359].rstrip() + "…"
        return (
            f"Agent conclusion ({_now()}): {request} "
            "The revision should be reviewed for strategy weaknesses, risk policy fit, exit-rule coverage, order safety, and simulation assumptions before live deployment or preset sync."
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
        return updated

    def _with_preset_workflow_description_note(
        self,
        preset: Mapping[str, Any],
        note: str,
    ) -> dict[str, Any]:
        updated = copy.deepcopy(dict(preset))
        workflow = updated.get("workflow")
        if isinstance(workflow, Mapping):
            workflow_dict = copy.deepcopy(dict(workflow))
            workflow_dict["description"] = self._append_description_note(workflow_dict.get("description"), note)
            updated["workflow"] = workflow_dict
        return updated

    def _build_preset_content(
        self,
        strategy_intent: Mapping[str, Any],
        node_registry: list[dict[str, Any]],
    ) -> dict[str, Any]:
        available_types = {
            str(item.get("nodeType") or "").strip()
            for item in node_registry
            if isinstance(item, Mapping)
        }
        symbol = self._resolve_preset_symbol(strategy_intent)
        timeframe = self._normalize_preset_timeframe(
            strategy_intent.get("strategy", {}).get("timeframe")
            if isinstance(strategy_intent.get("strategy"), Mapping)
            else None
        )
        summary = self._string_list_join([strategy_intent.get("summary")], fallback="Agent Generated Preset")
        direction = self._string_value(
            strategy_intent.get("strategy", {}).get("direction")
            if isinstance(strategy_intent.get("strategy"), Mapping)
            else None,
            fallback="long_only",
        )
        style = self._string_value(
            strategy_intent.get("strategy", {}).get("style")
            if isinstance(strategy_intent.get("strategy"), Mapping)
            else None,
            fallback="strategy",
        )
        instrument = self._normalize_instrument(
            strategy_intent.get("market", {}).get("instrument")
            if isinstance(strategy_intent.get("market"), Mapping)
            else None
        )
        preset_id = self._slugify_identifier(f"{style}_{instrument}_{timeframe}_research")
        preset_name = self._titleize_preset_name(summary)
        description = self._string_list_join(
            [strategy_intent.get("summary"), *self._collect_rule_sentences(strategy_intent)],
            fallback="Draft research preset generated from strategy intent.",
            limit=360,
        )
        entry_rules = self._collect_rule_items(strategy_intent, "entry")
        exit_rules = self._collect_rule_items(strategy_intent, "exit")
        risk_rules = self._collect_rule_items(strategy_intent, "risk")
        risk_spec = build_minimal_risk_management_spec(
            workflow_id=preset_id,
            strategy_id=preset_id,
            symbols=[symbol],
            asset_class=instrument,
        )
        ee_spec = build_strategy_exit_engine_spec(
            workflow_id=preset_id,
            strategy_id=preset_id,
            symbols=[symbol],
            timeframe=timeframe,
            hard_stop_points=10,
            take_profit_rr=2.0,
        ).model_dump(by_alias=True, exclude_none=True, mode="json")
        order_spec = build_default_order_spec()

        def has(node_type: str) -> bool:
            return node_type in available_types

        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        output_node_id = "decision_engine"

        if has("source.market_bars"):
            nodes.append(
                {
                    "nodeId": "market_bars",
                    "type": "source.market_bars",
                    "title": "Market Bars",
                    "config": {
                        "symbol": "{{symbol}}",
                        "timeframe": "{{timeframe}}",
                        "lookbackBars": "{{lookback_bars}}",
                    },
                }
            )
        if has("source.market_quote"):
            nodes.append(
                {
                    "nodeId": "market_quote",
                    "type": "source.market_quote",
                    "title": "Market Quote",
                    "config": {"symbol": "{{symbol}}"},
                }
            )
        if has("source.account_positions"):
            nodes.append(
                {
                    "nodeId": "account_positions",
                    "type": "source.account_positions",
                    "title": "Account Positions",
                    "config": {},
                }
            )
        if has("feature.indicator_pack"):
            nodes.append(
                {
                    "nodeId": "indicator_pack",
                    "type": "feature.indicator_pack",
                    "title": "Indicator Pack",
                    "config": {
                        "hmaLen": 21,
                        "rsiLen": 14,
                        "adxLen": 14,
                        "adxSmooth": 14,
                    },
                }
            )
        decision_node_type = (
            "decision.signal_rule_engine"
            if has("decision.signal_rule_engine")
            else "decision.coded_signal"
            if has("decision.coded_signal")
            else None
        )
        if decision_node_type is not None:
            nodes.append(
                {
                    "nodeId": "decision_engine",
                    "type": decision_node_type,
                    "title": "Decision Engine",
                    "config": {
                        "direction": direction,
                        "mode": "{{execution_mode}}",
                        "summary": summary,
                        "entryRules": entry_rules,
                        "exitRules": exit_rules,
                        "riskRules": risk_rules,
                    },
                }
            )
        if has("risk.signal_guardrails"):
            nodes.append(
                {
                    "nodeId": "guardrails",
                    "type": "risk.signal_guardrails",
                    "title": "Signal Guardrails",
                    "config": {
                        "mode": "{{execution_mode}}",
                        "maxPositions": "{{max_positions}}",
                        "allowLiveOrders": False,
                        "requiresHumanReview": True,
                    },
                }
            )
            output_node_id = "guardrails"
        if has("execution.trade_signal_batch"):
            nodes.append(
                {
                    "nodeId": "signal_batch",
                    "type": "execution.trade_signal_batch",
                    "title": "Trade Signal Batch",
                    "config": {
                        "mode": "{{execution_mode}}",
                        "publish": False,
                        "requireReview": True,
                    },
                }
            )
            output_node_id = "signal_batch"
        if has("signal.trade_plan"):
            nodes.append(
                {
                    "nodeId": "trade_plan",
                    "type": "signal.trade_plan",
                    "title": "Trade Plan",
                    "config": {
                        "includeRiskSummary": True,
                        "includeExitPlan": True,
                        "publishable": False,
                    },
                }
            )
            output_node_id = "trade_plan"

        node_ids = {node["nodeId"] for node in nodes}

        def add_edge(from_node: str, to_node: str, to_key: str, from_path: str = "$") -> None:
            if from_node not in node_ids or to_node not in node_ids:
                return
            edges.append(
                {
                    "fromNodeId": from_node,
                    "toNodeId": to_node,
                    "toInputKey": to_key,
                    "fromPath": from_path,
                }
            )

        add_edge("market_bars", "indicator_pack", "bars", "$.data.bars")
        add_edge("indicator_pack", "decision_engine", "features")
        add_edge("market_quote", "decision_engine", "market")
        add_edge("account_positions", "guardrails", "account")
        add_edge("market_quote", "guardrails", "market")
        add_edge("decision_engine", "guardrails", "decision")
        add_edge("guardrails", "signal_batch", "decision")
        add_edge("signal_batch", "trade_plan", "strategy")

        return {
            "id": preset_id,
            "version": "1.0.0",
            "name": preset_name,
            "category": "signal",
            "description": description,
            "lifecycle": {
                "status": "draft",
                "requires_review": True,
                "source": "agent",
            },
            "source": "agent",
            "tags": self._build_preset_tags(style=style, instrument=instrument, timeframe=timeframe, direction=direction),
            "parameters": {
                "fields": [
                    {"name": "symbol", "label": "Symbol", "component": "text", "default": symbol},
                    {"name": "timeframe", "label": "Timeframe", "component": "select", "default": timeframe, "options": [timeframe]},
                    {"name": "lookback_bars", "label": "Lookback Bars", "component": "number", "default": 260},
                    {"name": "execution_mode", "label": "Execution Mode", "component": "select", "default": "research", "options": ["research", "paper"]},
                    {"name": "max_positions", "label": "Max Positions", "component": "number", "default": 1},
                ]
            },
            "workflow": {
                "workflowId": preset_id,
                "name": preset_name,
                "category": "signal",
                "description": description,
                "status": "draft",
                "metadata": {
                    "instrument": instrument,
                    "direction": direction,
                    "style": style,
                    "summary": summary,
                },
                "nodes": nodes,
                "edges": edges,
                "outputNodeId": output_node_id if output_node_id in node_ids else None,
                "executionProfile": {
                    "mode": "research",
                    "symbol": "{{symbol}}",
                    "timeframe": "{{timeframe}}",
                    "duration": "{{lookback_bars}} bars",
                    "subscriptionTargets": [
                        {
                            "symbol": "{{symbol}}",
                            "stream": "bars",
                            "timeframe": "{{timeframe}}",
                            "historyLookback": "{{lookback_bars}} bars",
                            "realtimeRequired": True,
                            "metadata": {"source": "execution_profile"},
                        }
                    ],
                },
                "outputContract": {
                    "type": "trade_signal_batch",
                    "publishable": False,
                },
                "runtimeSpecs": {
                    "riskSpec": risk_spec,
                    "eeSpec": ee_spec,
                    "orderSpec": order_spec,
                },
                "simulationSpec": {"schemaVersion": "simulation.v0", "enabled": False},
            },
            "validationNotes": [
                "riskSpec is explicit RiskManagementSpecV2 with draft Minimal Guardrails.",
                "eeSpec is explicit ExitEngineSpecV2 using layered fixed-points hard stop and RR take profit.",
                "orderSpec disables live orders and requires human review.",
            ],
        }

    @staticmethod
    def _string_value(value: Any, *, fallback: str) -> str:
        if isinstance(value, str) and value.strip():
            return value.strip()
        return fallback

    @staticmethod
    def _string_list_join(values: list[Any], *, fallback: str, limit: int | None = None) -> str:
        parts = [str(item).strip() for item in values if isinstance(item, str) and item.strip()]
        text = " ".join(parts) if parts else fallback
        if limit is not None and len(text) > limit:
            return text[: limit - 1].rstrip() + "…"
        return text

    @staticmethod
    def _normalize_instrument(value: Any) -> str:
        if not isinstance(value, str):
            return "stocks"
        lowered = value.strip().lower()
        if lowered in {"stock", "stocks", "equity", "equities"}:
            return "stocks"
        if lowered in {"future", "futures"}:
            return "futures"
        if lowered in {"option", "options"}:
            return "options"
        return lowered or "stocks"

    @staticmethod
    def _normalize_preset_timeframe(value: Any) -> str:
        if not isinstance(value, str):
            return "1d"
        lowered = value.strip().lower()
        aliases = {
            "daily": "1d",
            "day": "1d",
            "1day": "1d",
            "1 day": "1d",
            "5m": "5m",
            "5min": "5m",
            "5 mins": "5m",
            "15m": "15m",
            "1h": "1h",
            "hourly": "1h",
            "weekly": "1w",
            "1w": "1w",
        }
        return aliases.get(lowered, lowered or "1d")

    @staticmethod
    def _resolve_preset_symbol(strategy_intent: Mapping[str, Any]) -> str:
        market = strategy_intent.get("market")
        if isinstance(market, Mapping):
            symbols = market.get("symbols")
            if isinstance(symbols, list):
                for item in symbols:
                    if isinstance(item, str) and item.strip():
                        return item.strip().upper()
            instrument = str(market.get("instrument") or "").strip().lower()
            if instrument in {"future", "futures"}:
                return "MNQ"
        return "SPY"

    @staticmethod
    def _collect_rule_items(strategy_intent: Mapping[str, Any], field: str) -> list[str]:
        rules = strategy_intent.get("rules")
        if not isinstance(rules, Mapping):
            return []
        value = rules.get(field)
        if not isinstance(value, list):
            return []
        items = [str(item).strip() for item in value if isinstance(item, str) and item.strip()]
        return items[:6]

    def _collect_rule_sentences(self, strategy_intent: Mapping[str, Any]) -> list[str]:
        return [
            *self._collect_rule_items(strategy_intent, "entry")[:2],
            *self._collect_rule_items(strategy_intent, "exit")[:2],
            *self._collect_rule_items(strategy_intent, "risk")[:2],
        ]

    @staticmethod
    def _slugify_identifier(value: str) -> str:
        normalized = re.sub(r"[^a-zA-Z0-9]+", "_", str(value or "").strip().lower())
        normalized = normalized.strip("_")
        return normalized or f"preset_{uuid4().hex[:8]}"

    @staticmethod
    def _titleize_preset_name(value: str) -> str:
        words = [part for part in re.split(r"[\s_\-]+", value.strip()) if part]
        if not words:
            return "Agent Generated Preset"
        return " ".join(word[:1].upper() + word[1:] for word in words[:8])

    @staticmethod
    def _build_preset_tags(*, style: str, instrument: str, timeframe: str, direction: str) -> list[str]:
        tags = [style, instrument, timeframe, direction, "research"]
        deduped: list[str] = []
        seen: set[str] = set()
        for item in tags:
            normalized = re.sub(r"[^a-z0-9]+", "-", item.strip().lower()).strip("-")
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            deduped.append(normalized)
        return deduped

    @staticmethod
    def _should_attach_request(content: str) -> bool:
        return len([line for line in content.splitlines() if line.strip()]) > 1

    @staticmethod
    def _estimate_duration_ms(action_id: str) -> int:
        estimates = {
            "generate_strategy_intent": 12_000,
            "generate_preset_yaml": 28_000,
            "create_workflow_from_preset": 20_000,
            "modify_preset": 24_000,
            "apply_preset_revision": 12_000,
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
        if session.state == "awaiting_manual_strategy_intent":
            return await self._apply_manual_strategy_intent(session, normalized)
        if session.state == "awaiting_manual_preset_yaml":
            return await self._apply_manual_preset(session, normalized)
        parsed_payload = self._parse_manual_json_object(normalized)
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

    async def _apply_manual_strategy_intent(
        self,
        session: AgentChatSession,
        raw_content: str,
    ) -> AgentChatSession:
        try:
            payload = json.loads(raw_content)
        except json.JSONDecodeError as exc:
            return await self._append_assistant_message(
                session,
                content=(
                    "手工 `Strategy Intent` 解析失败：内容不是合法 JSON。"
                    f" 错误：{exc.msg}。请直接发送符合预期结构的 JSON 字符串。"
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
            content="已采纳你手工输入的 `Strategy Intent`，开始生成 `Preset`。",
            state="running",
        )
        next_run = await self._queue_action_run(
            self._session_store.get_session(updated_session.session_id),
            "generate_preset_yaml",
        )
        asyncio.create_task(self._execute_action_run(next_run.run_id))
        return self._session_store.get_session(updated_session.session_id)

    async def _apply_manual_preset(
        self,
        session: AgentChatSession,
        raw_content: str,
    ) -> AgentChatSession:
        content_type = self._detect_preset_content_type(raw_content)
        preset_content: str | dict[str, Any]
        if content_type == "json":
            try:
                parsed_json = json.loads(raw_content)
            except json.JSONDecodeError as exc:
                return await self._append_assistant_message(
                    session,
                    content=f"手工 `Preset` 解析失败：JSON 不合法，错误：{exc.msg}。",
                    actions=self._build_contextual_actions(session),
                    state="awaiting_manual_preset_yaml",
                )
            if not isinstance(parsed_json, Mapping):
                return await self._append_assistant_message(
                    session,
                    content="手工 `Preset` 校验失败：JSON 顶层必须是对象。",
                    actions=self._build_contextual_actions(session),
                    state="awaiting_manual_preset_yaml",
                )
            preset_content = dict(parsed_json)
        else:
            preset_content = self._extract_yaml_text(raw_content, None)
            if not preset_content.strip():
                return await self._append_assistant_message(
                    session,
                    content="手工 `Preset YAML` 不能为空，请直接发送完整 YAML。",
                    actions=self._build_contextual_actions(session),
                    state="awaiting_manual_preset_yaml",
                )
        validation = await self._validate_preset_content(preset_content, content_type=content_type)
        if not bool(validation.get("ok")):
            issues = validation.get("issues")
            return await self._append_assistant_message(
                session,
                content=f"手工 `Preset` 校验失败：{issues}。请修正后重新发送。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_preset_yaml",
            )
        artifacts = [
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="preset_yaml",
                title="Preset YAML" if content_type == "yaml" else "Preset JSON",
                content=preset_content,
                metadata={"source": "manual_user_input", "contentType": content_type},
                createdAt=_now(),
            ),
            AgentArtifact(
                artifactId=f"artifact-{uuid4().hex[:10]}",
                type="preset_validation",
                title="Preset Validation",
                content=validation,
                metadata={"source": "manual_user_input", "contentType": content_type},
                createdAt=_now(),
            ),
        ]
        updated_session = self._session_store.get_session(session.session_id)
        for artifact in artifacts:
            updated_session = await self._save_artifact(updated_session, artifact, state="preset_ready")
        return await self._append_assistant_message(
            updated_session,
            content="已采纳你手工输入的 `Preset`，并通过校验。若要写入 Strategy Studio 并创建 Workflow，请先确认。",
            actions=[
                self._make_action("create_workflow_from_preset", "创建 Workflow", "/create_workflow_from_preset", variant="primary"),
                self._make_action("artifacts", "查看 YAML", "/artifacts"),
            ],
            state="preset_ready",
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
        workflow_content = self._extract_workflow_content(payload)
        if not isinstance(workflow_content, Mapping):
            if self._looks_like_workflow_evaluation_payload(payload):
                return await self._apply_manual_workflow_evaluation(session, payload)
            return await self._append_assistant_message(
                session,
                content="手工 `Workflow` 导入失败：JSON 顶层必须是 workflow 对象，或包含 `workflow` 对象。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_revision",
            )
        validation = await self._validate_workflow_content(workflow_id, workflow_content)
        if not bool(validation.get("ok")):
            return await self._append_assistant_message(
                session,
                content=f"手工 `Workflow` 校验失败：{validation.get('issues')}。请修正后重新发送完整 JSON。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_revision",
            )
        runtime_validation = await self._validate_workflow_risk_ee(workflow_id, workflow_content)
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
        try:
            current_detail = await self._fetch_workflow_detail(workflow_id)
            current_workflow = current_detail.get("workflow")
        except Exception:
            current_workflow = None
        diff_summary = (
            self._build_revision_diff_summary(current_workflow, workflow_content)
            if isinstance(current_workflow, Mapping)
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
            workflow_detail = await self._fetch_workflow_detail(workflow_id)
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
        validation = await self._validate_workflow_content(workflow_id, revised_workflow)
        if not bool(validation.get("ok")):
            return await self._append_assistant_message(
                session,
                content=f"手工 `Workflow Evaluation` 生成的 description 修订稿校验失败：{validation.get('issues')}。请修正后重新发送 JSON。",
                actions=self._build_contextual_actions(session),
                state="awaiting_manual_workflow_evaluation",
            )
        runtime_validation = await self._validate_workflow_risk_ee(workflow_id, revised_workflow)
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
    def _extract_preset_content(payload: Any) -> Mapping[str, Any] | None:
        if not isinstance(payload, Mapping):
            return None
        preset = payload.get("preset")
        if isinstance(preset, Mapping):
            return preset
        if isinstance(payload.get("workflow"), Mapping):
            return payload
        return None

    @staticmethod
    def _detect_preset_content_type(raw_content: str) -> str:
        normalized = raw_content.strip()
        if normalized.startswith("{"):
            return "json"
        return "yaml"

    @staticmethod
    def _parse_manual_json_object(raw_content: str) -> Mapping[str, Any] | None:
        normalized = raw_content.strip()
        if not normalized:
            return None
        fence_match = re.search(r"```(?:json)?\s*([\s\S]+?)```", normalized, re.IGNORECASE)
        candidate = fence_match.group(1).strip() if fence_match else normalized
        if not candidate.startswith("{"):
            return None
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, Mapping) else None

    def _extract_target_context(
        self,
        session: AgentChatSession,
        target: str,
    ) -> Mapping[str, Any]:
        session_context = session.context.get(target)
        if isinstance(session_context, Mapping):
            return session_context
        latest_request = self._latest_user_request(session)
        marker = "Current preset context:" if target == "preset" else "Current workflow context:"
        if marker not in latest_request:
            raise RuntimeError(f"{target} context marker is missing from latest request")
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

    def _extract_target_source_workspace_id(
        self,
        session: AgentChatSession,
        workflow_payload: Mapping[str, Any],
    ) -> str | None:
        try:
            target = self._extract_target_context(session, "workflow")
        except RuntimeError:
            target = {}
        source_workspace_id = target.get("sourceWorkspaceId")
        if isinstance(source_workspace_id, str) and source_workspace_id.strip():
            return source_workspace_id.strip()
        metadata = workflow_payload.get("metadata")
        if isinstance(metadata, Mapping):
            candidate = metadata.get("sourceWorkspaceId")
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return None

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
    def _extract_yaml_text(text: str | None, payload: Any) -> str:
        if isinstance(payload, Mapping):
            for key in ("preset_yaml", "yaml", "content", "text"):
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

    async def _fetch_strategy_studio_node_registry(self) -> list[dict[str, Any]]:
        response = await self._strategy_studio_request("GET", "/strategy-studio/node-registry")
        items = response.get("items")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, Mapping)]
        return []

    async def _validate_preset_yaml(self, yaml_text: str) -> dict[str, Any]:
        return await self._validate_preset_content(yaml_text, content_type="yaml")

    async def _validate_preset_content(
        self,
        content: str | Mapping[str, Any],
        *,
        content_type: str,
    ) -> dict[str, Any]:
        return await self._strategy_studio_request(
            "POST",
            "/strategy-studio/presets/validate",
            json_payload={"contentType": content_type, "content": content},
        )

    async def _import_preset_yaml(self, yaml_text: str) -> dict[str, Any]:
        return await self._import_preset_content(yaml_text, content_type="yaml")

    async def _import_preset_content(
        self,
        content: str | Mapping[str, Any],
        *,
        content_type: str,
    ) -> dict[str, Any]:
        return await self._strategy_studio_request(
            "POST",
            "/strategy-studio/presets/import",
            json_payload={"contentType": content_type, "content": content, "conflictPolicy": "overwrite"},
        )

    async def _install_preset(self, preset_id: str) -> dict[str, Any]:
        return await self._strategy_studio_request(
            "POST",
            f"/strategy-studio/presets/{preset_id}/install",
            json_payload={},
        )

    async def _fetch_preset_detail(self, preset_id: str) -> dict[str, Any]:
        return await self._strategy_studio_request("GET", f"/strategy-studio/presets/{preset_id}")

    async def _update_preset_content(
        self,
        preset_id: str,
        content: str | Mapping[str, Any],
        *,
        content_type: str,
    ) -> dict[str, Any]:
        return await self._strategy_studio_request(
            "PUT",
            f"/strategy-studio/presets/{preset_id}",
            json_payload={"contentType": content_type, "content": content, "conflictPolicy": "overwrite"},
        )

    async def _fetch_workflow_detail(self, workflow_id: str) -> dict[str, Any]:
        return await self._strategy_studio_request("GET", f"/strategy-studio/workflows/{workflow_id}")

    async def _validate_workflow_content(
        self,
        workflow_id: str,
        workflow: Mapping[str, Any],
    ) -> dict[str, Any]:
        return await self._strategy_studio_request(
            "POST",
            f"/strategy-studio/workflows/{workflow_id}/validate",
            json_payload={"workflow": workflow},
        )

    async def _validate_workflow_risk_ee(
        self,
        workflow_id: str,
        workflow: Mapping[str, Any],
    ) -> dict[str, Any]:
        return await self._strategy_studio_request(
            "POST",
            "/strategy-studio/specs/validate-risk-ee",
            json_payload={"workflowId": workflow_id, "workflow": workflow},
        )

    async def _save_workflow_content(
        self,
        workflow_id: str,
        workflow: Mapping[str, Any],
        *,
        source_workspace_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"workflow": workflow}
        if source_workspace_id:
            payload["sourceWorkspaceId"] = source_workspace_id
        return await self._strategy_studio_request(
            "PUT",
            f"/strategy-studio/workflows/{workflow_id}",
            json_payload=payload,
        )

    async def _strategy_studio_request(
        self,
        method: str,
        path: str,
        *,
        json_payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(
            base_url=self.settings.strategy_studio_url.rstrip("/"),
            timeout=60.0,
        ) as client:
            response = await client.request(
                method,
                path,
                json=json_payload,
                headers={"Accept": "application/json"},
            )
        if response.status_code >= 400:
            raise RuntimeError(response.text.strip() or f"Strategy Studio request failed: {path}")
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Strategy Studio returned invalid JSON for {path}") from exc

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
        if action_id == "generate_preset_yaml":
            return (
                f"`{action_id}` 执行失败：{normalized_error}\n"
                "你可以直接在对话框里发送完整的 Preset YAML，或发送顶层为对象的 Preset JSON；"
                "系统会先校验，通过后直接作为 `Preset` 结果使用。"
            )
        if action_id == "modify_preset":
            return (
                f"`{action_id}` 执行失败：{normalized_error}\n"
                "请确认请求中包含 `Current preset context:` 后跟完整 JSON，并且目标对象是 SPEC V2 preset。"
            )
        if action_id == "modify_workflow":
            return (
                f"`{action_id}` 执行失败：{normalized_error}\n"
                "你可以继续描述修改需求，系统会重新生成 `Workflow` 修订稿；"
                "也可以直接发送完整 SPEC V2 Workflow JSON，系统会识别、校验并作为修订稿处理。"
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
        if "timed out" in lowered or "timeout" in lowered:
            return "LLM 服务请求超时，请稍后重试或检查模型服务负载"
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
