from __future__ import annotations

from src.llm.service import LlmPromptTemplate, default_prompt_templates, render_prompt
from src.llm.service import _should_refresh_builtin_prompt_template


def _template(module: str) -> str:
    return next(item.template for item in default_prompt_templates() if item.module == module)


def test_strategy_spec_period_daily_report_template_renders_all_placeholders() -> None:
    rendered = render_prompt(
        _template("strategy_spec_runtime_period_daily_report"),
        {
            "periodType": "daily",
            "period": {"label": "2026-06-15"},
            "overall": {"netPnl": 12.5, "tradeCount": 3},
            "strategies": [{"deploymentId": 101, "netPnl": 12.5}],
            "comparison": {"previousNetPnl": 8.0},
            "localAnalysis": {"recommendation": "observe"},
            "outputSchema": "SpecRuntimeReportLlmEvaluationV1",
        },
    )

    assert "{{" not in rendered
    assert "Overall performance JSON" in rendered
    assert "12.5" in rendered


def test_strategy_spec_periodic_period_report_template_renders_all_placeholders() -> None:
    rendered = render_prompt(
        _template("strategy_spec_runtime_period_periodic_report"),
        {
            "periodType": "weekly",
            "period": {"label": "2026-W24"},
            "overall": {"netPnl": 12.5, "tradeCount": 3},
            "strategies": [{"deploymentId": 101, "netPnl": 12.5}],
            "comparison": {"previousNetPnl": 8.0},
            "localAnalysis": {"recommendation": "observe"},
            "outputSchema": "SpecRuntimeReportLlmEvaluationV1",
        },
    )

    assert "{{" not in rendered
    assert "weekly or monthly" in rendered
    assert "SpecRuntimeReportLlmEvaluationV1" in rendered


def test_strategy_research_evaluation_template_uses_multiline_description_and_attachment_hint() -> None:
    rendered = render_prompt(
        _template("strategy_research_evaluation"),
        {
            "ideaDescription": "Evaluate EMA trend filter.",
            "attachment_context_hint": "idea.json contains the selected idea.",
            "thresholds": {"rejectBelow": 40, "watchBelow": 60, "reviewBelow": 75},
        },
    )

    assert "{{" not in rendered
    assert "评估目标:\nEvaluate EMA trend filter." in rendered
    assert "附件:\nidea.json contains the selected idea." in rendered
    assert "subtitle.txt" in rendered
    assert "pinescript.pine" in rendered
    assert "来源是 TradingView" in rendered
    assert "基于 script 分析指标的交易逻辑" in rendered
    assert "JSON.parse" in rendered
    assert "严格 JSON 对象" in rendered
    assert "禁止输出 JSON 数组" in rendered
    assert "不是 array" in rendered
    assert "禁止把整个 JSON 对象包在字符串里" in rendered
    assert "任何字符串内容中出现双引号" in rendered
    assert "非法示例（不要这样输出）" in rendered
    assert "合法示例（必须这样转义）" in rendered
    assert 'input.timeframe("25")' in rendered
    assert 'input.timeframe(\\"25\\")' in rendered
    assert "最终回答前必须自检一次 JSON 语法" in rendered
    assert "输出 JSON 结构必须包含:\n{" in rendered
    assert '"overallScore": 0,\n' in rendered
    assert "research workflow draft" in rendered
    assert "workflow version" in rendered
    assert "preset" not in rendered.lower()


def test_stale_research_evaluation_template_with_preset_is_refreshed() -> None:
    default = next(item for item in default_prompt_templates() if item.module == "strategy_research_evaluation")
    stale = LlmPromptTemplate(
        id=default.id,
        module=default.module,
        group=default.group,
        name=default.name,
        description=default.description,
        template=default.template.replace("research workflow draft", "research preset draft"),
        output_schema_hint=default.output_schema_hint,
        enabled=default.enabled,
        updated_at=default.updated_at,
    )

    assert _should_refresh_builtin_prompt_template(stale, default) is True


def test_strategy_studio_v2_generation_templates_require_order_runner_exit_protection() -> None:
    for module in (
        "agents_strategy_studio_v2_workflow_generation",
        "agents_strategy_studio_v2_workflow_revision",
    ):
        template = _template(module)
        assert "orderSpec.schemaVersion" in template
        assert "order.v2" in template
        assert "exitProtection" in template
        assert "MKT/LMT" in template
        assert "broker stop/take-profit" in template


def test_strategy_studio_agent_templates_forbid_attachment_based_names() -> None:
    intent_template = _template("agents_strategy_studio_v2_intent")
    intent_with_algorithm_template = _template("agents_strategy_studio_v2_intent_with_algorithm")
    workflow_template = _template("agents_strategy_studio_v2_workflow_generation")

    for template in (intent_template, intent_with_algorithm_template):
        assert "summary 必须是策略/idea 本身" in template
        assert "不得以“基于附件”" in template
        assert "subtitle.txt" in template
        assert "不得把附件文件名写入 summary" in template
    assert "workflow.name 必须使用目标 workflow 名称、research idea 标题或 Strategy Intent summary" in workflow_template
    assert "不得把 subtitle.txt、pinescript.pine、idea.json 等附件文件名写入 workflow.name" in workflow_template


def test_strategy_studio_v2_workflow_generation_template_requires_schema_attachment() -> None:
    template = _template("agents_strategy_studio_v2_workflow_generation")

    assert "workflow_schema.json" in template
    assert "configSchema.required" in template
    assert "feature.indicator_pack" in template
    assert "禁止生成 decision.coded_signal" in template
    assert "notes/migrationDiff.requiresReview" in template
    assert "不能直接生成 Python 代码" in template
    assert "不得生成 mode=research" in template
    assert "不得生成 strategyRisk、guards、riskGuards 或 policy 字段" in template
    assert "不得生成 templates、exits、guards、strategyExit 或 exitRules 字段" in template
    assert "workflow.origin.sourceType" in template
    assert "不得使用 strategy_intent" in template
    assert "workflow.nodes[] 使用 nodeId/type/title/enabled/config" in template
    assert "不得使用 id/nodeType/name" in template
    assert "workflow.edges[] 使用 fromNodeId/toNodeId/toInputKey/fromPath" in template
    assert "不得使用 source/target/sourceNodeId/targetNodeId/inputKey" in template
    assert "source.market_bars 或 input.market_bars" in template
    assert "feature.indicator_pack 的 bars 输入" in template
    assert "decision.signal_rule_engine 只能接收 features 输入" in template
    assert "不得使用 chart_timeframe" in template
    assert "无法判断时使用 5m" in template
    assert "supportedRuleTypes" in template
    assert "supportedRuleIds" in template
    assert "不得发明 environment_gate" in template
    assert "不得发明 fixed_atr_hard_stop" in template
    assert "simulation.v2" in template


def test_strategy_studio_v2_workflow_revision_template_matches_generation_schema_constraints() -> None:
    template = _template("agents_strategy_studio_v2_workflow_revision")

    assert "workflow_schema.json" in template
    assert "configSchema.required" in template
    assert "feature.indicator_pack" in template
    assert "禁止生成、保留或新增 decision.coded_signal" in template
    assert "notes/migrationDiff.requiresReview" in template
    assert "不能直接生成 Python 代码" in template
    assert "不得生成 mode=research" in template
    assert "不得生成 strategyRisk、guards、riskGuards 或 policy 字段" in template
    assert "不得生成 templates、exits、guards、strategyExit 或 exitRules 字段" in template
    assert "workflow.nodes[] 使用 nodeId/type/title/enabled/config" in template
    assert "不得使用 id/nodeType/name" in template
    assert "workflow.edges[] 使用 fromNodeId/toNodeId/toInputKey/fromPath" in template
    assert "不得使用 source/target/sourceNodeId/targetNodeId/inputKey" in template
    assert "source.market_bars 或 input.market_bars" in template
    assert "feature.indicator_pack 的 bars 输入" in template
    assert "decision.signal_rule_engine 只能接收 features 输入" in template
    assert "不得使用 chart_timeframe" in template
    assert "无法判断时使用 5m" in template
    assert "supportedRuleTypes" in template
    assert "supportedRuleIds" in template
    assert "不得发明 environment_gate" in template
    assert "不得发明 fixed_atr_hard_stop" in template
    assert "simulation.v2" in template


def test_stale_workflow_generation_template_without_schema_is_refreshed() -> None:
    default = next(item for item in default_prompt_templates() if item.module == "agents_strategy_studio_v2_workflow_generation")
    stale = LlmPromptTemplate(
        id=default.id,
        module=default.module,
        group=default.group,
        name=default.name,
        description=default.description,
        template=default.template.replace("workflow_schema.json", "workflow_spec_summary.json"),
        output_schema_hint=default.output_schema_hint,
        enabled=default.enabled,
        updated_at=default.updated_at,
    )

    assert _should_refresh_builtin_prompt_template(stale, default) is True


def test_stale_workflow_generation_template_without_coded_signal_ban_is_refreshed() -> None:
    default = next(item for item in default_prompt_templates() if item.module == "agents_strategy_studio_v2_workflow_generation")
    stale = LlmPromptTemplate(
        id=default.id,
        module=default.module,
        group=default.group,
        name=default.name,
        description=default.description,
        template=default.template.replace("禁止生成 decision.coded_signal", "默认禁止使用 decision.coded_signal"),
        output_schema_hint=default.output_schema_hint,
        enabled=default.enabled,
        updated_at=default.updated_at,
    )

    assert _should_refresh_builtin_prompt_template(stale, default) is True


def test_stale_workflow_generation_template_without_requires_review_guidance_is_refreshed() -> None:
    default = next(item for item in default_prompt_templates() if item.module == "agents_strategy_studio_v2_workflow_generation")
    stale = LlmPromptTemplate(
        id=default.id,
        module=default.module,
        group=default.group,
        name=default.name,
        description=default.description,
        template=default.template.replace("notes/migrationDiff.requiresReview", "notes"),
        output_schema_hint=default.output_schema_hint,
        enabled=default.enabled,
        updated_at=default.updated_at,
    )

    assert _should_refresh_builtin_prompt_template(stale, default) is True


def test_stale_workflow_generation_template_with_coded_signal_exception_is_refreshed() -> None:
    default = next(item for item in default_prompt_templates() if item.module == "agents_strategy_studio_v2_workflow_generation")
    stale = LlmPromptTemplate(
        id=default.id,
        module=default.module,
        group=default.group,
        name=default.name,
        description=default.description,
        template=default.template.replace(
            "不得生成 decision.coded_signal，不可标准化的最终决策片段只能写入 notes/migrationDiff.requiresReview",
            "默认禁止使用 decision.coded_signal，只有不可标准化的最终决策片段才使用",
        ),
        output_schema_hint=default.output_schema_hint,
        enabled=default.enabled,
        updated_at=default.updated_at,
    )

    assert _should_refresh_builtin_prompt_template(stale, default) is True


def test_stale_workflow_generation_template_without_risk_spec_field_restrictions_is_refreshed() -> None:
    default = next(item for item in default_prompt_templates() if item.module == "agents_strategy_studio_v2_workflow_generation")
    stale = LlmPromptTemplate(
        id=default.id,
        module=default.module,
        group=default.group,
        name=default.name,
        description=default.description,
        template=default.template.replace("不得生成 mode=research", "不要启用 live trading"),
        output_schema_hint=default.output_schema_hint,
        enabled=default.enabled,
        updated_at=default.updated_at,
    )

    assert _should_refresh_builtin_prompt_template(stale, default) is True


def test_stale_workflow_generation_template_without_origin_source_type_restriction_is_refreshed() -> None:
    default = next(item for item in default_prompt_templates() if item.module == "agents_strategy_studio_v2_workflow_generation")
    stale = LlmPromptTemplate(
        id=default.id,
        module=default.module,
        group=default.group,
        name=default.name,
        description=default.description,
        template=default.template.replace("workflow.origin.sourceType", "workflow.origin.type"),
        output_schema_hint=default.output_schema_hint,
        enabled=default.enabled,
        updated_at=default.updated_at,
    )

    assert _should_refresh_builtin_prompt_template(stale, default) is True


def test_stale_workflow_revision_template_without_risk_and_ee_field_restrictions_is_refreshed() -> None:
    default = next(item for item in default_prompt_templates() if item.module == "agents_strategy_studio_v2_workflow_revision")
    stale = LlmPromptTemplate(
        id=default.id,
        module=default.module,
        group=default.group,
        name=default.name,
        description=default.description,
        template=default.template.replace("不得生成 mode=research", "不要启用 live trading").replace(
            "不得生成 templates、exits、guards、strategyExit 或 exitRules 字段",
            "不得生成 broker stop/take-profit",
        ),
        output_schema_hint=default.output_schema_hint,
        enabled=default.enabled,
        updated_at=default.updated_at,
    )

    assert _should_refresh_builtin_prompt_template(stale, default) is True
