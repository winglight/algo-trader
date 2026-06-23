from __future__ import annotations

from pathlib import Path

from src.common.ee_engine import SUPPORTED_EE_RULE_IDS
from src.common.node_semantics_registry import (
    BUSINESS_NODE_SEMANTICS,
    BASIC_SIGNAL_RULE_STRATEGY_KEY,
    COMBINED_RSI_PIVOT_STRATEGY_TYPE,
    EE_RULE_SEMANTICS,
    LEGACY_RUNTIME_RULE_GAPS,
    RISK_RULE_SEMANTICS,
    SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS,
    TRENDTRACKER_SIGNAL_STRATEGY_TYPES,
    WORKFLOW_NODE_TYPES,
    signal_rule_engine_strategy_semantics,
    workflow_node_backed_rules,
)
from src.common.risk_ee_spec import get_ee_rule_registry, get_risk_rule_registry
from src.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_SCOPES, SUPPORTED_RUNTIME_RISK_RULE_TYPES
from src.strategy_studio_service.workflow_engine import StrategyStudioWorkflowEngine


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_supported_risk_rules_are_classified_by_node_semantics_registry() -> None:
    assert get_risk_rule_registry() == set(SUPPORTED_RUNTIME_RISK_RULE_TYPES)
    assert get_risk_rule_registry().issubset(set(RISK_RULE_SEMANTICS))
    assert "trend_alignment_gate" not in get_risk_rule_registry()


def test_runtime_risk_evaluator_supported_rules_are_node_backed() -> None:
    runtime_backed_rules = {
        rule_id
        for rule_id, coverage in RISK_RULE_SEMANTICS.items()
        if coverage.node_type == "risk.runtime_rule"
    }

    assert runtime_backed_rules == set(SUPPORTED_RUNTIME_RISK_RULE_TYPES)
    assert all(SUPPORTED_RUNTIME_RISK_RULE_SCOPES[rule_id] for rule_id in runtime_backed_rules)
    assert RISK_RULE_SEMANTICS["trend_alignment_gate"].node_type == "risk.trend_guardrails"


def test_supported_ee_rules_are_classified_by_node_semantics_registry() -> None:
    assert set(EE_RULE_SEMANTICS) == set(get_ee_rule_registry())
    assert set(EE_RULE_SEMANTICS) == set(SUPPORTED_EE_RULE_IDS)


def test_workflow_node_backed_rules_reference_known_node_types() -> None:
    node_backed = workflow_node_backed_rules()

    assert node_backed
    for coverage in node_backed.values():
        assert coverage.node_type in WORKFLOW_NODE_TYPES
        assert coverage.shared_semantics


def test_business_nodes_have_shared_semantic_backing() -> None:
    expected_business_nodes = {
        "decision.signal_rule_engine",
        "decision.coded_signal",
        "decision.ee_signal_engine",
        "strategy.trend_tracker",
        "risk.signal_guardrails",
        "risk.trend_guardrails",
        "risk.runtime_rule",
        "risk.volatility_range_gate",
        "exit.ee_rule",
        "execution.trade_signal_batch",
        "signal.trade_plan",
    }

    assert set(BUSINESS_NODE_SEMANTICS) == expected_business_nodes
    assert set(BUSINESS_NODE_SEMANTICS) <= WORKFLOW_NODE_TYPES
    assert all(item.shared_semantics for item in BUSINESS_NODE_SEMANTICS.values())


def test_workflow_engine_node_definitions_are_registered_for_stage_graph() -> None:
    engine_node_types = {definition.node_type for definition in StrategyStudioWorkflowEngine().list_node_definitions()}

    assert engine_node_types <= WORKFLOW_NODE_TYPES


def test_rule_backed_nodes_are_declared_as_business_nodes() -> None:
    for coverage in {**RISK_RULE_SEMANTICS, **EE_RULE_SEMANTICS}.values():
        assert coverage.node_type in BUSINESS_NODE_SEMANTICS


def test_signal_rule_engine_strategy_semantics_are_registered() -> None:
    expected = {
        BASIC_SIGNAL_RULE_STRATEGY_KEY,
        COMBINED_RSI_PIVOT_STRATEGY_TYPE,
        *TRENDTRACKER_SIGNAL_STRATEGY_TYPES,
    }

    assert set(SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS) == expected
    assert signal_rule_engine_strategy_semantics("unknown_strategy").strategy_type == BASIC_SIGNAL_RULE_STRATEGY_KEY
    assert all(item.node_type == "decision.signal_rule_engine" for item in SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS.values())
    assert all(item.shared_semantics for item in SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS.values())
    assert all(item.backtest_fast_path for item in SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS.values())


def test_all_supported_rules_are_workflow_node_backed() -> None:
    all_coverage = {**RISK_RULE_SEMANTICS, **EE_RULE_SEMANTICS}
    spec_backed = {
        rule_id
        for rule_id, coverage in all_coverage.items()
        if coverage.backing == "spec_rule"
    }

    assert spec_backed == set()
    assert all(coverage.node_type in WORKFLOW_NODE_TYPES for coverage in all_coverage.values())
    assert all(coverage.shared_semantics for coverage in all_coverage.values())


def test_legacy_runtime_rule_gaps_are_explicitly_tracked() -> None:
    expected_gap_ids = {
        "strategy.guardrails.manual_lockout",
        "strategy.guardrails.intent_pause",
        "strategy.guardrails.cooldown_active",
        "strategy.guardrails.outside_allowed_window",
        "strategy.guardrails.data_quality_red",
        "strategy.guardrails.low_volatility",
        "strategy.guardrails.wide_spread",
        "strategy.guardrails.thin_depth",
        "strategy.guardrails.adaptive_stop_loss",
        "strategy.guardrails.adaptive_take_profit",
        "strategy.guardrails.partial_take_profit",
        "strategy.guardrails.time_stop",
        "strategy.guardrails.no_progress",
        "strategy.orders_client.exit_cooldown_active",
    }
    known_rule_ids = set(RISK_RULE_SEMANTICS) | set(EE_RULE_SEMANTICS) | {"volatility_range_gate"}

    assert set(LEGACY_RUNTIME_RULE_GAPS) == expected_gap_ids
    for gap_id, gap in LEGACY_RUNTIME_RULE_GAPS.items():
        assert gap.rule_id == gap_id
        assert gap.source in {"src/strategy/guardrails.py", "src/strategy/orders_client.py"}
        assert gap.target_node_type in WORKFLOW_NODE_TYPES
        assert gap.target_rule_id in known_rule_ids
        assert gap.shared_semantics
        assert gap.notes
        assert gap.spec_v2_blocking is False


def test_spec_v2_runtime_does_not_import_legacy_strategy_guardrails() -> None:
    checked_roots = (
        REPO_ROOT / "src" / "strategy_spec_service",
        REPO_ROOT / "src" / "strategy_studio_service",
        REPO_ROOT / "src" / "strategy_service" / "stage_graph",
    )
    forbidden = (
        "src.strategy.guardrails",
        "src.strategy.orders_client",
        "from src.strategy import",
    )

    offenders: list[str] = []
    for root in checked_roots:
        for path in root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if any(token in text for token in forbidden):
                offenders.append(str(path.relative_to(REPO_ROOT)))

    assert offenders == []


def test_workflow_runners_use_canonical_strategy_studio_engine() -> None:
    files_and_required_tokens = {
        "src/strategy_studio_service/service.py": ("self._workflow_engine.run(",),
        "src/strategy_studio_service/backtest_runner.py": ("self._studio_service._workflow_engine.run(",),
        "src/strategy_studio_service/simulation_runner.py": ("StrategyStudioWorkflowEngine()", "engine.run("),
        "src/strategy_spec_service/service.py": ("StrategyStudioWorkflowEngine(", "workflow_engine.run("),
    }
    forbidden_class_tokens = (
        "class WorkflowRunner",
        "class WorkflowInterpreter",
        "class StrategyWorkflowEngine",
    )

    for relative_path, required_tokens in files_and_required_tokens.items():
        text = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
        for token in required_tokens:
            assert token in text, f"{relative_path} must use canonical workflow engine token {token!r}"
        for token in forbidden_class_tokens:
            assert token not in text, f"{relative_path} must not define alternate workflow interpreter {token!r}"
