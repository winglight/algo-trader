from __future__ import annotations

from src.llm.service import default_prompt_templates, render_prompt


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
    assert "输出 JSON 结构必须包含:\n{" in rendered
    assert '"overallScore": 0,\n' in rendered
    assert "research workflow draft" in rendered
    assert "workflow version" in rendered
    assert "preset" not in rendered.lower()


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
