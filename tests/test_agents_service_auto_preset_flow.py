from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from src.agents_service.config import AgentsServiceSettings
from src.agents_service.repository import AgentChatSessionStore, AgentRunStore, AgentsRegistryStore
from src.agents_service.service import AgentsService
from src.llm.service import LlmPromptTemplate, LlmRunResult, default_prompt_templates


class FakeLlmService:
    def __init__(self, results: list[LlmRunResult]) -> None:
        self._results = list(results)
        self.calls: list[dict[str, object]] = []

    async def run(self, **kwargs) -> LlmRunResult:
        self.calls.append(kwargs)
        if not self._results:
            raise AssertionError("unexpected llm invocation")
        return self._results.pop(0)


async def _build_service(tmp_path: Path, llm_results: list[LlmRunResult]) -> AgentsService:
    registry_store = AgentsRegistryStore(tmp_path / "agents.json")
    await registry_store.initialize()
    session_store = AgentChatSessionStore(tmp_path / "sessions.json")
    run_store = AgentRunStore(tmp_path / "runs.json")

    async def persist_session(session: object) -> str:
        updated_at = getattr(session, "updated_at")
        session_store._updated_at = updated_at  # type: ignore[attr-defined]
        return updated_at

    async def persist_run(run_id: str) -> str:
        updated_at = run_store._runs[run_id].updated_at  # type: ignore[attr-defined]
        run_store._updated_at = updated_at  # type: ignore[attr-defined]
        return updated_at

    async def persist_event(run_id: str, event: object) -> str:
        updated_at = getattr(event, "created_at")
        run_store._updated_at = updated_at  # type: ignore[attr-defined]
        return updated_at

    session_store._persist = persist_session  # type: ignore[method-assign]
    run_store._persist_run = persist_run  # type: ignore[method-assign]
    run_store._persist_event = persist_event  # type: ignore[method-assign]

    settings = AgentsServiceSettings(
        chat_session_path=str(tmp_path / "sessions.json"),
        action_run_path=str(tmp_path / "runs.json"),
        agent_registry_path=str(tmp_path / "agents.json"),
    )
    service = AgentsService(
        settings,
        registry_store=registry_store,
        session_store=session_store,
        run_store=run_store,
        llm_service=FakeLlmService(llm_results),
        event_publisher=None,
    )

    async def fake_fetch_node_registry() -> list[dict[str, object]]:
        return [
            {"nodeType": "source.market_bars", "title": "Market Bars"},
            {"nodeType": "source.market_quote", "title": "Market Quote"},
            {"nodeType": "source.account_positions", "title": "Account Positions"},
            {"nodeType": "feature.indicator_pack", "title": "Indicator Pack"},
            {"nodeType": "decision.signal_rule_engine", "title": "Signal Rule Engine"},
            {"nodeType": "risk.signal_guardrails", "title": "Signal Guardrails"},
            {"nodeType": "execution.trade_signal_batch", "title": "Trade Signal Batch"},
            {"nodeType": "signal.trade_plan", "title": "Trade Plan"},
        ]

    async def fake_validate_preset_content(content: object, *, content_type: str) -> dict[str, object]:
        return {"ok": True, "issues": [], "normalizedPreset": content, "contentType": content_type}

    async def fake_fetch_workflow_detail(workflow_id: str) -> dict[str, object]:
        return {
            "workflow": {
                "workflowId": workflow_id,
                "name": "Existing Workflow",
                "nodes": [{"nodeId": "source", "type": "source.market_bars", "title": "Bars", "config": {}}],
                "edges": [],
            }
        }

    async def fake_validate_workflow_content(workflow_id: str, workflow: object) -> dict[str, object]:
        return {"ok": True, "issues": [], "workflowId": workflow_id, "normalizedWorkflow": workflow}

    async def fake_validate_workflow_risk_ee(workflow_id: str, workflow: object) -> dict[str, object]:
        return {"ok": True, "issues": [], "workflowId": workflow_id, "normalizedWorkflow": workflow}

    service._fetch_strategy_studio_node_registry = fake_fetch_node_registry  # type: ignore[method-assign]
    service._validate_preset_content = fake_validate_preset_content  # type: ignore[method-assign]
    service._fetch_workflow_detail = fake_fetch_workflow_detail  # type: ignore[method-assign]
    service._validate_workflow_content = fake_validate_workflow_content  # type: ignore[method-assign]
    service._validate_workflow_risk_ee = fake_validate_workflow_risk_ee  # type: ignore[method-assign]
    return service


async def _drain_scheduled_tasks(scheduled: list[object]) -> None:
    while scheduled:
        coroutine = scheduled.pop(0)
        await coroutine


@pytest.mark.asyncio
async def test_plain_user_request_auto_runs_intent_then_preset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    service = await _build_service(
        tmp_path,
        [
            LlmRunResult(
                ok=True,
                text=None,
                json_payload={"summary": "MNQ trend", "market": {"symbols": ["MNQ"]}},
                error=None,
                duration_ms=10,
                model="test-model",
                log_id=None,
            ),
            LlmRunResult(
                ok=True,
                text=None,
                json_payload={
                    "preset": {
                        "id": "mnq_trend_5m",
                        "version": "1.0.0",
                        "name": "MNQ Trend 5m",
                        "lifecycle": {"status": "draft", "requires_review": True},
                        "workflow": {
                            "workflowId": "mnq_trend_5m",
                            "name": "MNQ Trend 5m",
                            "nodes": [{"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {}}],
                            "edges": [],
                        },
                    }
                },
                error=None,
                duration_ms=10,
                model="test-model",
                log_id=None,
            ),
        ],
    )
    scheduled: list[object] = []
    monkeypatch.setattr(asyncio, "create_task", lambda coro, *args, **kwargs: scheduled.append(coro))

    session = await service.create_session(
        type(
            "Payload",
            (),
            {"agent_id": "strategy_studio_agent", "title": "Strategy Studio Preset", "initial_message": None, "context": None},
        )()
    )
    updated = await service.append_message(
        session.session_id,
        type("Payload", (), {"role": "user", "content": "帮我创建一个 MNQ 5m 趋势 preset，只做多，ADX>30。"})(),
    )

    assert updated.state == "running"
    assert "开始生成 `Strategy Intent`" in updated.messages[-1].content
    assert len(scheduled) == 1

    await _drain_scheduled_tasks(scheduled)

    final_session = service.get_session(session.session_id)
    artifact_types = [artifact.type for artifact in final_session.artifacts]
    assert artifact_types == ["strategy_intent", "preset_yaml", "preset_validation"]
    assert any("开始生成 `Preset`" in message.content for message in final_session.messages)
    assert any("已生成并校验 Preset" in message.content for message in final_session.messages)
    assert len(service._llm_service.calls) == 2  # type: ignore[attr-defined]
    preset_artifact = next(item for item in final_session.artifacts if item.type == "preset_yaml")
    assert isinstance(preset_artifact.content, dict)
    assert preset_artifact.metadata.get("contentType") == "json"
    assert preset_artifact.metadata.get("model") == "test-model"
    assert preset_artifact.content.get("workflow", {}).get("nodes")

    action_labels = [action.label for message in final_session.messages for action in message.actions]
    assert "查看进度" not in action_labels
    assert "生成 Strategy Intent" not in action_labels
    assert "生成 Preset YAML" not in action_labels

    run_actions = [run.action_id for run in service.list_runs().items]
    assert run_actions == ["generate_preset_yaml", "generate_strategy_intent"]


@pytest.mark.asyncio
async def test_failed_intent_run_exposes_retry_buttons_without_starting_preset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = await _build_service(
        tmp_path,
        [
            LlmRunResult(
                ok=False,
                text=None,
                json_payload=None,
                error="intent generation failed",
                duration_ms=10,
                model="test-model",
                log_id=None,
            )
        ],
    )
    scheduled: list[object] = []
    monkeypatch.setattr(asyncio, "create_task", lambda coro, *args, **kwargs: scheduled.append(coro))

    session = await service.create_session(
        type(
            "Payload",
            (),
            {"agent_id": "strategy_studio_agent", "title": "Strategy Studio Preset", "initial_message": None, "context": None},
        )()
    )
    await service.append_message(
        session.session_id,
        type("Payload", (), {"role": "user", "content": "请帮我生成一个 preset"})(),
    )

    await _drain_scheduled_tasks(scheduled)

    final_session = service.get_session(session.session_id)
    assert final_session.state == "awaiting_manual_strategy_intent"
    action_labels = [action.label for action in final_session.messages[-1].actions]
    assert action_labels == ["重新生成 Strategy Intent", "查看示例"]
    assert "查看进度" not in action_labels
    assert len(service.list_runs().items) == 1
    assert service.list_runs().items[0].action_id == "generate_strategy_intent"


@pytest.mark.asyncio
async def test_failed_modify_workflow_followup_does_not_start_preset_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = await _build_service(
        tmp_path,
        [
            LlmRunResult(
                ok=False,
                text=None,
                json_payload=None,
                error="workflow revision generation failed",
                duration_ms=10,
                model="test-model",
                log_id=None,
            )
        ],
    )
    scheduled: list[object] = []
    monkeypatch.setattr(asyncio, "create_task", lambda coro, *args, **kwargs: scheduled.append(coro))

    session = await service.create_session(
        type(
            "Payload",
            (),
            {
                "agent_id": "strategy_studio_agent",
                "title": "Strategy Studio V2 Revision",
                "initial_message": "增加大周期趋势限制。\n\nMode: modify-workflow.",
                "context": {
                    "workflow": {
                        "workflowId": "wf-legacy-mode",
                        "name": "Legacy Mode Workflow",
                        "nodes": [{"nodeId": "source", "type": "source.market_bars", "title": "Bars", "config": {}}],
                        "edges": [],
                    }
                },
            },
        )()
    )
    await service.trigger_action(session.session_id, "modify_workflow")
    await _drain_scheduled_tasks(scheduled)

    failed_session = service.get_session(session.session_id)
    assert failed_session.state == "awaiting_manual_workflow_revision"
    assert "直接发送完整 SPEC V2 Workflow JSON" in failed_session.messages[-1].content

    updated = await service.append_message(
        session.session_id,
        type("Payload", (), {"role": "user", "content": "继续增加 1d bullish 且 1h 非 bearish 过滤。"})(),
    )

    assert updated.state == "running"
    assert "Workflow" in updated.messages[-1].content
    assert len(scheduled) == 1
    scheduled.pop().close()
    run_actions = [run.action_id for run in service.list_runs().items]
    assert run_actions[:2] == ["modify_workflow", "modify_workflow"]
    assert "generate_strategy_intent" not in run_actions


@pytest.mark.asyncio
async def test_modify_workflow_accepts_manual_workflow_json_without_llm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = await _build_service(tmp_path, [])
    scheduled: list[object] = []
    monkeypatch.setattr(asyncio, "create_task", lambda coro, *args, **kwargs: scheduled.append(coro))
    workflow = {
        "workflowId": "wf-manual",
        "name": "Manual Workflow",
        "nodes": [
            {"nodeId": "source", "type": "source.market_bars", "title": "Bars", "config": {}},
            {"nodeId": "signal", "type": "decision.signal_rule_engine", "title": "Signal", "config": {}},
        ],
        "edges": [{"fromNodeId": "source", "toNodeId": "signal", "toInputKey": "bars", "fromPath": "$"}],
    }
    session = await service.create_session(
        type(
            "Payload",
            (),
            {
                "agent_id": "strategy_studio_agent",
                "title": "Strategy Studio V2 Revision",
                "initial_message": "直接导入 workflow。\n\nMode: modify-workflow.",
                "context": {"agentMode": "modify-workflow", "workflow": workflow},
            },
        )()
    )

    updated = await service.append_message(
        session.session_id,
        type("Payload", (), {"role": "user", "content": json.dumps({"workflow": workflow})})(),
    )

    assert updated.state == "workflow_revision_ready"
    assert scheduled == []
    assert service.list_runs().items == []
    assert service._llm_service.calls == []  # type: ignore[attr-defined]
    assert [artifact.type for artifact in updated.artifacts] == [
        "workflow_revision",
        "workflow_revision_diff",
        "workflow_validation",
    ]
    assert updated.artifacts[0].content["workflowId"] == "wf-manual"
    assert updated.messages[-1].actions[0].action_id == "apply_workflow_revision"


def test_strategy_intent_prompt_template_excludes_attachment_context_lines() -> None:
    template = next(item for item in default_prompt_templates() if item.id == "agents-strategy-studio-v2-intent-default")

    assert "需求上下文说明" in template.template
    assert "历史用户输入" in template.template
    assert "可参考的示例" not in template.template


def test_preset_prompt_template_uses_json_wrapper_and_attachment_only_context() -> None:
    template = next(item for item in default_prompt_templates() if item.id == "agents-strategy-studio-v2-preset-default")

    assert "严格输出一个 JSON 对象" in template.template
    assert '"preset"' in template.template
    assert "历史用户输入" not in template.template
    assert "当前 strategy intent JSON" not in template.template
    assert "不要返回 YAML" in template.template
    assert "{{preset_schema_doc}}" not in template.template
    assert "{{preset_authoring_guide}}" not in template.template
    assert "{{node_registry}}" not in template.template
    assert "{{attachment_context_hint}}" in template.template
    assert "只依据附件 `strategy_intent.json`" not in template.template
    assert "outputContract" in template.template
    assert "inputContracts" in template.template
    assert "allowMultiple=true" in template.template


def test_workflow_revision_prompt_requires_node_registry_contract_edges() -> None:
    template = next(item for item in default_prompt_templates() if item.id == "agents-strategy-studio-v2-workflow-revision-default")

    assert "node_registry 中存在的 nodeType" in template.template
    assert "outputContract" in template.template
    assert "inputContracts" in template.template
    assert "allowMultiple=true" in template.template


@pytest.mark.asyncio
async def test_agent_llm_variables_require_node_registry_contract_edges(tmp_path: Path) -> None:
    service = await _build_service(tmp_path, [])
    session = await service.create_session(
        type(
            "Payload",
            (),
            {"agent_id": "strategy_studio_agent", "title": "Strategy Studio V2 Revision", "initial_message": None, "context": None},
        )()
    )
    session = await service.append_message(
        session.session_id,
        type("Payload", (), {"role": "user", "content": "增加 1h 趋势过滤。"})(),
    )
    node_registry = [
        {
            "nodeType": "risk.trend_guardrails",
            "title": "Trend Guardrails",
            "inputContracts": {"trendFeatures": {"allowMultiple": True}},
            "outputContract": {"primaryFromPath": "$"},
        }
    ]

    preset_variables = service._build_preset_llm_variables_with_registry(session, node_registry)  # type: ignore[attr-defined]
    revision_variables = service._build_workflow_revision_llm_variables(  # type: ignore[attr-defined]
        session,
        current_workflow={"workflowId": "wf-contracts", "nodes": [], "edges": []},
        workflow_id="wf-contracts",
        node_registry=node_registry,
    )

    assert "outputContract" in preset_variables["preset_generation_hint"]
    assert "inputContracts" in preset_variables["preset_generation_hint"]
    assert "allowMultiple=true" in preset_variables["preset_generation_hint"]
    assert "outputContract" in revision_variables["revision_generation_hint"]
    assert "inputContracts" in revision_variables["revision_generation_hint"]
    assert "allowMultiple=true" in revision_variables["revision_generation_hint"]
    registry_attachment = next(item for item in revision_variables["files"] if item["name"] == "node_registry.json")
    assert "allowMultiple" in registry_attachment["content"]


@pytest.mark.asyncio
async def test_workflow_revision_attachment_hint_matches_actual_files(tmp_path: Path) -> None:
    service = await _build_service(tmp_path, [])
    workflow = {
        "workflowId": "wf-attachments",
        "name": "Attachment Workflow",
        "nodes": [{"nodeId": "source", "type": "source.market_bars", "title": "Bars", "config": {}}],
        "edges": [],
    }
    session = await service.create_session(
        type(
            "Payload",
            (),
            {
                "agent_id": "strategy_studio_agent",
                "title": "Strategy Studio V2 Revision",
                "initial_message": None,
                "context": {"agentMode": "modify-workflow", "workflow": workflow},
            },
        )()
    )
    session = await service.append_message(
        session.session_id,
        type("Payload", (), {"role": "user", "content": "增加 1h 趋势过滤。"})(),
    )

    variables = service._build_workflow_revision_llm_variables(  # type: ignore[attr-defined]
        session,
        current_workflow=workflow,
        workflow_id="wf-attachments",
        node_registry=[{"nodeType": "source.market_bars", "title": "Market Bars"}],
    )

    file_names = [item["name"] for item in variables["files"]]
    assert file_names == [
        "current_workflow.json",
        "node_registry.json",
        "preset_schema.md",
        "preset_authoring_guide.md",
        "ai_preset_generation_guide.md",
        "risk_ee_v2_operation_guide.md",
        "strategy_studio_upgrade3.md",
    ]
    assert "本次请求包含 7 个附件" in variables["attachment_context_hint"]
    assert "本次请求没有附件" not in variables["attachment_context_hint"]
    for name in file_names:
        assert f"`{name}`" in variables["attachment_context_hint"]


def test_stale_builtin_prompt_template_is_refreshable() -> None:
    from src.llm.service import _should_refresh_builtin_prompt_template

    default_template = next(
        item for item in default_prompt_templates() if item.id == "agents-strategy-studio-v2-workflow-revision-default"
    )
    stale_template = LlmPromptTemplate(
        id=default_template.id,
        module=default_template.module,
        group=default_template.group,
        name=default_template.name,
        template=(
            "请只依据附件 `current_workflow.json`、`node_registry.json`、"
            "`strategy_studio_upgrade3.md` 和需求描述工作。"
        ),
    )

    assert _should_refresh_builtin_prompt_template(stale_template, default_template)


def test_extract_preset_content_prefers_json_wrapped_preset_object() -> None:
    result = AgentsService._extract_preset_content(
        {
            "preset": {"id": "demo", "workflow": {}},
            "summary": "ok",
        },
    )

    assert result == {"id": "demo", "workflow": {}}


@pytest.mark.asyncio
async def test_failed_preset_validation_triggers_single_llm_repair_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = await _build_service(
        tmp_path,
        [
            LlmRunResult(
                ok=True,
                text=None,
                json_payload={"summary": "MNQ trend", "market": {"symbols": ["MNQ"]}},
                error=None,
                duration_ms=10,
                model="test-model",
                log_id=None,
            ),
            LlmRunResult(
                ok=True,
                text=None,
                json_payload={"preset": {"id": "broken", "workflow": {"workflowId": "broken", "name": "Broken", "nodes": [], "edges": []}}},
                error=None,
                duration_ms=10,
                model="test-model",
                log_id=None,
            ),
            LlmRunResult(
                ok=True,
                text=None,
                json_payload={"preset": {"id": "fixed", "workflow": {"workflowId": "fixed", "name": "Fixed", "nodes": [], "edges": []}}},
                error=None,
                duration_ms=10,
                model="test-model",
                log_id=None,
            ),
        ],
    )
    scheduled: list[object] = []
    monkeypatch.setattr(asyncio, "create_task", lambda coro, *args, **kwargs: scheduled.append(coro))

    validations = [
        {"ok": False, "issues": [{"severity": "error", "path": "preset.workflow.nodes", "message": "missing nodes"}]},
        {"ok": True, "issues": [], "normalizedPreset": {"id": "fixed", "workflow": {"workflowId": "fixed", "name": "Fixed", "nodes": [], "edges": []}}},
        {"ok": True, "issues": [], "normalizedPreset": {"id": "fixed", "workflow": {"workflowId": "fixed", "name": "Fixed", "nodes": [], "edges": []}}},
    ]

    async def fake_validate_preset_content(content: object, *, content_type: str) -> dict[str, object]:
        result = dict(validations.pop(0))
        result.setdefault("contentType", content_type)
        if result.get("ok"):
            result.setdefault("normalizedPreset", content)
        return result

    service._validate_preset_content = fake_validate_preset_content  # type: ignore[method-assign]

    session = await service.create_session(
        type(
            "Payload",
            (),
            {"agent_id": "strategy_studio_agent", "title": "Strategy Studio Preset", "initial_message": None, "context": None},
        )()
    )
    await service.append_message(
        session.session_id,
        type("Payload", (), {"role": "user", "content": "帮我创建一个 MNQ 5m 趋势 preset，只做多，ADX>30。"})(),
    )

    await _drain_scheduled_tasks(scheduled)

    final_session = service.get_session(session.session_id)
    assert final_session.state == "preset_ready"
    assert len(service._llm_service.calls) == 3  # type: ignore[attr-defined]
    repair_call = service._llm_service.calls[-1]  # type: ignore[attr-defined]
    repair_variables = repair_call["variables"]
    repair_files = repair_variables["files"]
    assert [item["name"] for item in repair_files] == [
        "strategy_intent.json",
        "preset_schema.md",
        "preset_authoring_guide.md",
        "ai_preset_generation_guide.md",
        "risk_ee_v2_operation_guide.md",
        "node_registry.json",
    ]
    repair_hint = repair_variables["preset_generation_hint"]
    assert "不要新增附件引用" in repair_hint
    assert "既有 4 个附件" not in repair_hint
    assert "本次请求包含 6 个附件" in repair_variables["attachment_context_hint"]
    assert "preset_validation_errors.txt" not in repair_hint
    assert "failed_preset.json" not in repair_hint
    assert json.dumps({"id": "broken"}, ensure_ascii=False)[1:-1] in repair_hint
