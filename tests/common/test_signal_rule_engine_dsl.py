from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.strategy_semantics.signal_rule_engine_dsl import (
    DSL_VERSION,
    SIGNAL_RULE_ENGINE_DSL_OPERATORS,
    SignalRuleEngineDslError,
    compile_signal_rule_engine_config,
    evaluate_signal_rule_engine_vectorized,
)


def _bars(values: list[float]) -> list[dict[str, object]]:
    start = datetime(2026, 7, 8, 14, 30, tzinfo=UTC)
    return [
        {
            "timestamp": start + timedelta(minutes=index),
            "open": value - 0.25,
            "high": value + 0.5,
            "low": value - 0.5,
            "close": value,
            "volume": 1000 + index,
            "symbol": "MNQ",
            "timeframe": "1m",
        }
        for index, value in enumerate(values)
    ]


def _features(values: list[float]) -> list[dict[str, object]]:
    return [
        {
            "timestamp": bar["timestamp"],
            "signal": value,
            "baseline": 0.0,
            "flag": value > 0,
            "threshold": index,
            "symbol": "MNQ",
            "timeframe": "1m",
        }
        for index, (bar, value) in enumerate(zip(_bars(values), values, strict=True))
    ]


def _config(*rules: dict[str, object], direction: str = "long_only", combine: str = "all") -> dict[str, object]:
    return {
        "version": DSL_VERSION,
        "direction": direction,
        "combine": combine,
        "entryRules": list(rules),
        "exitRules": [],
    }


def _rule(rule_id: str, operator: str, right: dict[str, object] | None = None, **extra: object) -> dict[str, object]:
    rule: dict[str, object] = {
        "id": rule_id,
        "left": {"type": "feature", "ref": "signal"},
        "operator": operator,
    }
    if right is not None:
        rule["right"] = right
    rule.update(extra)
    return rule


@pytest.mark.parametrize(
    ("operator", "values", "right", "expected_indexes"),
    [
        ("gt", [-1, 0, 1], {"type": "constant", "value": 0}, [2]),
        ("gte", [-1, 0, 1], {"type": "constant", "value": 0}, [1, 2]),
        ("lt", [-1, 0, 1], {"type": "constant", "value": 0}, [0]),
        ("lte", [-1, 0, 1], {"type": "constant", "value": 0}, [0, 1]),
        ("eq", [-1, 0, 1], {"type": "constant", "value": 0}, [1]),
        ("neq", [-1, 0, 1], {"type": "constant", "value": 0}, [0, 2]),
    ],
)
def test_comparison_operators_emit_expected_signal_rows(
    operator: str,
    values: list[float],
    right: dict[str, object],
    expected_indexes: list[int],
) -> None:
    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars(values),
        _features(values),
        _config(_rule(operator, operator, right)),
        symbol="MNQ",
        timeframe="1m",
        runtime_mode="backtest",
    )

    assert [item["barIndex"] for item in evaluation.signals] == expected_indexes
    assert {item["action"] for item in evaluation.signals} == {"BUY"}
    assert all(item["replaySource"] == "signal_rule_engine_dsl_v1" for item in evaluation.signals)


@pytest.mark.parametrize(
    ("operator", "values", "expected_indexes"),
    [
        ("crosses_above", [-1, -0.5, 0.5, 1], [2]),
        ("crosses_below", [1, 0.5, -0.5, -1], [2]),
        ("rising", [1, 2, 2, 3], [1, 3]),
        ("falling", [3, 2, 2, 1], [1, 3]),
    ],
)
def test_temporal_operators_use_lookback(operator: str, values: list[float], expected_indexes: list[int]) -> None:
    right = {"type": "constant", "value": 0} if operator.startswith("crosses_") else None
    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars(values),
        _features(values),
        _config(_rule(operator, operator, right, lookback=1)),
        symbol="MNQ",
        timeframe="1m",
        runtime_mode="backtest",
    )

    assert [item["barIndex"] for item in evaluation.signals] == expected_indexes


@pytest.mark.parametrize(("operator", "values", "expected_indexes"), [("is_true", [-1, 0, 1], [2]), ("is_false", [-1, 0, 1], [0, 1])])
def test_boolean_operators_use_truthiness(operator: str, values: list[float], expected_indexes: list[int]) -> None:
    rule = {
        "id": operator,
        "left": {"type": "feature", "ref": "flag"},
        "operator": operator,
    }

    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars(values),
        _features(values),
        _config(rule),
        symbol="MNQ",
        timeframe="1m",
    )

    assert [item["barIndex"] for item in evaluation.signals] == expected_indexes


def test_required_and_optional_rules_trace_matches_and_failures() -> None:
    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars([-1, 1]),
        _features([-1, 1]),
        _config(
            _rule("required_signal_positive", "gt", {"type": "constant", "value": 0}),
            _rule(
                "optional_signal_gt_two",
                "gt",
                {"type": "constant", "value": 2},
                required=False,
            ),
        ),
        symbol="MNQ",
        timeframe="1m",
    )

    assert len(evaluation.signals) == 1
    assert evaluation.signals[0]["matchedRuleIds"] == ["required_signal_positive"]
    assert evaluation.signals[0]["failedOptionalRuleIds"] == ["optional_signal_gt_two"]
    assert evaluation.rule_traces["ruleResults"]["required_signal_positive"] == {"passes": 1, "fails": 1}


def test_combine_any_allows_any_required_rule_to_emit() -> None:
    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars([-1, 1]),
        _features([-1, 1]),
        _config(
            _rule("signal_gt_zero", "gt", {"type": "constant", "value": 0}),
            _rule("signal_lt_zero", "lt", {"type": "constant", "value": 0}),
            combine="any",
        ),
        symbol="MNQ",
        timeframe="1m",
    )

    assert [item["barIndex"] for item in evaluation.signals] == [0, 1]
    assert [item["matchedRuleIds"] for item in evaluation.signals] == [["signal_lt_zero"], ["signal_gt_zero"]]


def test_n_of_all_and_must_match_shared_runtime_semantics() -> None:
    config = _config(
        _rule("positive", "gt", {"type": "constant", "value": 0}, required=False),
        _rule("above_one", "gt", {"type": "constant", "value": 1}),
        _rule("below_three", "lt", {"type": "constant", "value": 3}),
        combine="n_of_all",
    )
    config["minimumMatches"] = 2
    config["must"] = ["below_three"]

    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars([1, 2, 3]),
        _features([1, 2, 3]),
        config,
        symbol="MNQ",
        timeframe="1m",
        runtime_mode="backtest",
    )

    assert [item["barIndex"] for item in evaluation.signals] == [0, 1]
    assert evaluation.rule_traces["minimumMatches"] == 2
    assert evaluation.rule_traces["must"] == ["below_three"]


def test_direction_filters_long_short_and_runtime_latest_signal() -> None:
    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars([1, 2]),
        _features([1, 2]),
        _config(_rule("short_signal", "gt", {"type": "constant", "value": 0}), direction="short_only"),
        symbol="MNQ",
        timeframe="1m",
        runtime_mode="live",
    )

    assert {item["action"] for item in evaluation.signals} == {"SELL"}
    assert evaluation.runtime_signals == [evaluation.signals[-1]]
    assert evaluation.latest_signal == evaluation.signals[-1]


def test_long_short_direction_emits_one_signal_per_side() -> None:
    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars([1]),
        _features([1]),
        _config(_rule("both_sides", "gt", {"type": "constant", "value": 0}), direction="long_short"),
        symbol="MNQ",
        timeframe="1m",
    )

    assert [item["action"] for item in evaluation.signals] == ["BUY", "SELL"]
    assert [item["side"] for item in evaluation.signals] == ["long", "short"]


def test_bar_and_parameter_operands_are_supported() -> None:
    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars([1, 2]),
        _features([1, 2]),
        _config(
            {
                "id": "close_above_parameter",
                "left": {"type": "bar", "field": "close"},
                "operator": "gt",
                "right": {"type": "parameter", "ref": "thresholds.minClose"},
            }
        ),
        symbol="MNQ",
        timeframe="1m",
        parameters={"thresholds": {"minClose": 1.5}},
    )

    assert [item["barIndex"] for item in evaluation.signals] == [1]


def test_exit_rules_emit_exit_actions() -> None:
    config = _config(_rule("entry", "gt", {"type": "constant", "value": 10}))
    config["exitRules"] = [
        {
            "id": "exit_long",
            "side": "long",
            "left": {"type": "feature", "ref": "signal"},
            "operator": "lt",
            "right": {"type": "constant", "value": 0},
        }
    ]
    evaluation = evaluate_signal_rule_engine_vectorized(
        _bars([-1, 1]),
        _features([-1, 1]),
        config,
        symbol="MNQ",
        timeframe="1m",
    )

    assert [item["action"] for item in evaluation.signals] == ["EXIT_LONG"]


@pytest.mark.parametrize("operator", sorted(SIGNAL_RULE_ENGINE_DSL_OPERATORS))
def test_operator_registry_entries_compile(operator: str) -> None:
    right = None if operator in {"is_true", "is_false", "rising", "falling"} else {"type": "constant", "value": 0}

    compiled = compile_signal_rule_engine_config(
        _config(_rule(operator, operator, right)),
        available_features={"signal", "flag"},
    )

    assert compiled.entry_rules[0]["operator"] == operator


def test_expression_operand_is_rejected_until_explicitly_supported() -> None:
    with pytest.raises(SignalRuleEngineDslError) as exc_info:
        compile_signal_rule_engine_config(
            _config(
                {
                    "id": "expression_rule",
                    "left": {"type": "expression", "op": "subtract", "args": []},
                    "operator": "gt",
                    "right": {"type": "constant", "value": 0},
                }
            ),
            available_features={"signal"},
        )

    assert exc_info.value.code == "signal_rule_dsl_invalid_operand"
    assert exc_info.value.path == "config.entryRules[0].left.type"
    assert exc_info.value.rule_id == "expression_rule"


@pytest.mark.parametrize(
    ("config", "available_features", "code", "path"),
    [
        ({}, {"signal"}, "signal_rule_dsl_missing_version", "config.version"),
        (_config(), {"signal"}, "signal_rule_dsl_missing_entry_rules", "config.entryRules"),
        (_config({"id": "missing_operator", "left": {"type": "feature", "ref": "signal"}, "right": {"type": "constant", "value": 0}}), {"signal"}, "signal_rule_dsl_missing_operator", "config.entryRules[0].operator"),
        (_config(_rule("bad_operator", "between", {"type": "constant", "value": 0})), {"signal"}, "signal_rule_dsl_invalid_operator", "config.entryRules[0].operator"),
        (_config(_rule("unknown_feature", "gt", {"type": "constant", "value": 0}, left={"type": "feature", "ref": "missing"})), {"signal"}, "signal_rule_dsl_unknown_feature", "config.entryRules[0].left.ref"),
    ],
)
def test_compile_errors_include_code_path_node_and_rule(
    config: dict[str, object],
    available_features: set[str],
    code: str,
    path: str,
) -> None:
    with pytest.raises(SignalRuleEngineDslError) as exc_info:
        compile_signal_rule_engine_config(config, available_features=available_features, node_id="signal_node")

    assert exc_info.value.code == code
    assert exc_info.value.path == path
    assert exc_info.value.node_id == "signal_node"


def test_unknown_parameter_and_series_length_mismatch_fail_structurally() -> None:
    with pytest.raises(SignalRuleEngineDslError) as parameter_error:
        evaluate_signal_rule_engine_vectorized(
            _bars([1]),
            _features([1]),
            _config(
                {
                    "id": "missing_parameter",
                    "left": {"type": "feature", "ref": "signal"},
                    "operator": "gt",
                    "right": {"type": "parameter", "ref": "missing.value"},
                }
            ),
            symbol="MNQ",
            timeframe="1m",
            parameters={},
        )
    assert parameter_error.value.code == "signal_rule_dsl_unknown_parameter"
    assert parameter_error.value.path == "config.entryRules[0].right.ref"

    with pytest.raises(SignalRuleEngineDslError) as length_error:
        evaluate_signal_rule_engine_vectorized(
            _bars([1, 2]),
            _features([1]),
            _config(_rule("length", "gt", {"type": "constant", "value": 0})),
            symbol="MNQ",
            timeframe="1m",
        )
    assert length_error.value.code == "signal_rule_dsl_series_length_mismatch"
    assert length_error.value.path == "features.rows"
