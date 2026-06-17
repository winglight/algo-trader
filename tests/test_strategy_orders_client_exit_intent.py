from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

import pytest

from src.common import risk_runtime
from src.common.orders import OrderSide
from src.strategy.base import BaseStrategy
from src.strategy.orders_client import (
    OrderSubmissionRequest,
    OrdersClientResponseError,
    StrategyOrderExecutor,
    _is_expected_order_rejection,
)


class _DummyClient:
    def __init__(self) -> None:
        self.calls = []

    async def submit_order(self, submission):
        self.calls.append(submission)
        return {"id": 1, "status": "Submitted"}


@dataclass
class _DummyStrategy(BaseStrategy):
    pass


def test_annotate_submission_notes_prefers_account_snapshot_for_existing_long_position() -> None:
    strategy = _DummyStrategy(name="dom1", identifier=1)
    client = _DummyClient()
    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        position_snapshot_lookup=lambda _strategy_id, _symbol: 9.0,
    )
    submission = OrderSubmissionRequest(
        symbol="M2K",
        side=OrderSide.SELL,
        quantity=1,
    )

    executor._annotate_submission_notes(  # noqa: SLF001
        strategy,
        submission,
        {"symbol": "M2K", "side": "SELL", "quantity": 1, "reason": "dom-structure"},
    )

    assert submission.notes == "strategy_exit"


def test_annotate_submission_notes_falls_back_to_risk_state_without_snapshot() -> None:
    strategy = _DummyStrategy(name="dom1", identifier=1)
    client = _DummyClient()

    class _RiskManager:
        def current_state(self, strategy_id):  # noqa: ANN001
            if strategy_id == 1:
                return {"net_position": -3.0}
            return None

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        risk_manager=_RiskManager(),  # type: ignore[arg-type]
    )
    submission = OrderSubmissionRequest(
        symbol="M2K",
        side=OrderSide.BUY,
        quantity=1,
    )

    executor._annotate_submission_notes(  # noqa: SLF001
        strategy,
        submission,
        {"symbol": "M2K", "side": "BUY", "quantity": 1, "reason": "dom-structure"},
    )

    assert submission.notes == "strategy_exit"


def test_annotate_submission_notes_includes_spec_risk_summary() -> None:
    strategy = _DummyStrategy(name="spec-strategy", identifier="spec-deployment:8")
    executor = StrategyOrderExecutor(_DummyClient())  # type: ignore[arg-type]
    submission = OrderSubmissionRequest(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1,
        workflow_id="wf-1",
        spec_hash="hash-1",
        raw_payload={
            "metadata": {
                "spec_risk_notes": "Spec rules: risk_engine: permitted (strategy risk spec shadowed legacy asset rules)"
            }
        },
    )

    executor._annotate_submission_notes(  # noqa: SLF001
        strategy,
        submission,
        {"symbol": "MNQ", "side": "BUY", "quantity": 1, "reason": "entry"},
    )

    assert submission.notes is not None
    assert "strategy_entry" in submission.notes
    assert "Spec rules: risk_engine: permitted" in submission.notes


@pytest.mark.asyncio
async def test_exit_intent_delegates_to_risk_without_direct_submit() -> None:
    strategy = _DummyStrategy(name="dom1")
    delegated_payloads = []

    async def _recorder(payload):
        delegated_payloads.append(payload)

    client = _DummyClient()

    async def _position_provider(_strategy_key, _symbol):
        return 1.0

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        exit_intent_recorder=_recorder,
        position_provider=_position_provider,
    )

    await executor.handle_orders(
        strategy,
        [
            {
                "symbol": "MES",
                "side": "SELL",
                "quantity": 1,
                "type": "MARKET",
                "metadata": {"close_position": True, "exit_intent": "reverse_signal"},
                "reason": "reverse_signal",
            }
        ],
    )

    assert len(delegated_payloads) == 1
    assert delegated_payloads[0]["symbol"] == "MES"
    assert delegated_payloads[0]["action"] == "reverse_signal"
    assert delegated_payloads[0]["metadata"]["origin_strategy_id"] == "dom1"
    assert delegated_payloads[0]["metadata"]["origin_strategy_name"] == "dom1"
    assert delegated_payloads[0]["metadata"]["origin_metrics_owner_id"] == "dom1"
    assert client.calls == []


@pytest.mark.asyncio
async def test_exit_intent_delegates_when_notes_mark_strategy_exit() -> None:
    strategy = _DummyStrategy(name="dom1")
    delegated_payloads = []

    async def _recorder(payload):
        delegated_payloads.append(payload)

    client = _DummyClient()

    async def _position_provider(_strategy_key, _symbol):
        return 1.0

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        exit_intent_recorder=_recorder,
        position_provider=_position_provider,
    )

    await executor.handle_orders(
        strategy,
        [
            {
                "symbol": "MES",
                "side": "SELL",
                "quantity": 1,
                "type": "MARKET",
                "notes": "strategy_exit",
                "reason": "manual_exit",
            }
        ],
    )

    assert len(delegated_payloads) == 1
    assert delegated_payloads[0]["symbol"] == "MES"
    assert delegated_payloads[0]["action"] == "close_position"
    assert client.calls == []


@pytest.mark.asyncio
async def test_exit_intent_delegates_when_metadata_exit_intent_is_present() -> None:
    strategy = _DummyStrategy(name="dom1")
    delegated_payloads = []

    async def _recorder(payload):
        delegated_payloads.append(payload)

    client = _DummyClient()

    async def _position_provider(_strategy_key, _symbol):
        return 1.0

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        exit_intent_recorder=_recorder,
        position_provider=_position_provider,
    )

    await executor.handle_orders(
        strategy,
        [
            {
                "symbol": "MES",
                "side": "SELL",
                "quantity": 1,
                "type": "MARKET",
                "metadata": {"exit_intent": "manual_exit"},
                "reason": "manual_exit",
            }
        ],
    )

    assert len(delegated_payloads) == 1
    assert delegated_payloads[0]["symbol"] == "MES"
    assert delegated_payloads[0]["action"] == "manual_exit"
    assert client.calls == []


@pytest.mark.asyncio
async def test_exit_intent_delegates_without_strategy_exit_switch() -> None:
    strategy = _DummyStrategy(name="dom1")
    delegated_payloads = []

    async def _recorder(payload):
        delegated_payloads.append(payload)

    client = _DummyClient()

    async def _position_provider(_strategy_key, _symbol):
        return 1.0

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        exit_intent_recorder=_recorder,
        position_provider=_position_provider,
    )

    await executor.handle_orders(
        strategy,
        [
            {
                "symbol": "MES",
                "side": "SELL",
                "quantity": 1,
                "type": "MARKET",
                "metadata": {"close_position": True, "exit_intent": "reverse_signal"},
                "reason": "reverse_signal",
            }
        ],
    )

    assert len(delegated_payloads) == 1
    assert delegated_payloads[0]["symbol"] == "MES"
    assert client.calls == []


@pytest.mark.asyncio
async def test_exit_intent_is_rejected_when_delegate_fails() -> None:
    strategy = _DummyStrategy(name="dom1")

    async def _recorder(_payload):
        raise RuntimeError("boom")

    client = _DummyClient()

    async def _position_provider(_strategy_key, _symbol):
        return 1.0

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        exit_intent_recorder=_recorder,
        position_provider=_position_provider,
    )

    await executor.handle_orders(
        strategy,
        [
            {
                "symbol": "MES",
                "side": "SELL",
                "quantity": 1,
                "type": "MARKET",
                "metadata": {"close_position": True, "exit_intent": "reverse_signal"},
                "reason": "reverse_signal",
            }
        ],
    )

    assert client.calls == []


@pytest.mark.asyncio
async def test_exit_intent_is_rejected_when_recorder_is_unavailable() -> None:
    strategy = _DummyStrategy(name="dom1")
    client = _DummyClient()

    async def _position_provider(_strategy_key, _symbol):
        return 1.0

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        position_provider=_position_provider,
    )

    await executor.handle_orders(
        strategy,
        [
            {
                "symbol": "MES",
                "side": "SELL",
                "quantity": 1,
                "type": "MARKET",
                "metadata": {"close_position": True, "exit_intent": "reverse_signal"},
                "reason": "reverse_signal",
            }
        ],
    )

    assert client.calls == []


@pytest.mark.asyncio
async def test_entry_order_is_not_treated_as_exit_from_stale_position_only() -> None:
    strategy = _DummyStrategy(name="BuyTheDip")
    client = _DummyClient()
    delegated_payloads = []

    async def _recorder(payload):
        delegated_payloads.append(payload)

    async def _position_provider(_strategy_key, _symbol):
        return -3.0

    async def _risk_evaluator(_strategy_id, _submission):
        return True

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        exit_intent_recorder=_recorder,
        position_provider=_position_provider,
        risk_evaluator=_risk_evaluator,
    )

    await executor.handle_orders(
        strategy,
        [
            {
                "symbol": "M2K",
                "side": "BUY",
                "quantity": 1,
                "type": "MARKET",
                "reason": "buy_the_dip_entry",
            }
        ],
    )

    assert delegated_payloads == []
    assert len(client.calls) == 1
    assert client.calls[0].side == OrderSide.BUY


@pytest.mark.asyncio
async def test_stage_graph_spec_reverse_signal_is_delegated_to_risk() -> None:
    strategy = _DummyStrategy(name="Trend Coded Signal")
    strategy.strategy_type = "stage_graph_spec"
    delegated_payloads = []
    client = _DummyClient()

    async def _recorder(payload):
        delegated_payloads.append(payload)

    async def _position_provider(_strategy_key, _symbol):
        return -1.0

    async def _risk_evaluator(_strategy_id, _submission):
        return True

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        exit_intent_recorder=_recorder,
        position_provider=_position_provider,
        risk_evaluator=_risk_evaluator,
    )

    await executor.handle_orders(
        strategy,
        [
            {
                "symbol": "MNQ",
                "side": "BUY",
                "quantity": 1,
                "type": "MARKET",
                "reason": "price_above_hma_and_rsi_strong",
                "metadata": {
                    "signal_source": "stage_graph_spec",
                    "workflow_id": "wf-89b3066ed0",
                },
            }
        ],
    )

    assert len(delegated_payloads) == 1
    assert delegated_payloads[0]["symbol"] == "MNQ"
    assert delegated_payloads[0]["action"] == "reverse_signal"
    assert delegated_payloads[0]["reason"] == "price_above_hma_and_rsi_strong"
    assert client.calls == []


@pytest.mark.asyncio
async def test_stage_graph_spec_reverse_signal_uses_submission_metadata_when_order_is_immutable() -> None:
    strategy = _DummyStrategy(name="Trend Coded Signal")
    strategy.strategy_type = "stage_graph_spec"
    delegated_payloads = []

    async def _recorder(payload):
        delegated_payloads.append(payload)

    executor = StrategyOrderExecutor(
        _DummyClient(),  # type: ignore[arg-type]
        exit_intent_recorder=_recorder,
    )

    immutable_order = MappingProxyType(
        {
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1,
            "type": "MARKET",
            "reason": "price_above_hma_and_rsi_strong",
            "metadata": {
                "signal_source": "stage_graph_spec",
                "workflow_id": "wf-immutable-reverse",
            },
        }
    )
    submission = OrderSubmissionRequest(
        symbol="MNQ",
        side=OrderSide.BUY,
        quantity=1.0,
        raw_payload={
            "metadata": {
                "signal_source": "stage_graph_spec",
                "workflow_id": "wf-immutable-reverse",
                "exit_intent": "reverse_signal",
            }
        },
    )

    delegated = await executor._delegate_exit_intent(  # noqa: SLF001
        strategy,
        order=immutable_order,
        submission=submission,
    )

    assert delegated is True
    assert len(delegated_payloads) == 1
    assert delegated_payloads[0]["action"] == "reverse_signal"
    assert delegated_payloads[0]["metadata"]["exit_intent"] == "reverse_signal"


@pytest.mark.asyncio
async def test_stage_graph_spec_same_side_short_sell_is_not_treated_as_reverse_signal() -> None:
    strategy = _DummyStrategy(name="Trend Coded Signal")
    strategy.strategy_type = "stage_graph_spec"
    delegated_payloads = []
    client = _DummyClient()

    async def _recorder(payload):
        delegated_payloads.append(payload)

    async def _position_provider(_strategy_key, _symbol):
        return -1.0

    async def _risk_evaluator(_strategy_id, _submission):
        return True

    executor = StrategyOrderExecutor(
        client,  # type: ignore[arg-type]
        exit_intent_recorder=_recorder,
        position_provider=_position_provider,
        risk_evaluator=_risk_evaluator,
    )

    await executor.handle_orders(
        strategy,
        [
            {
                "symbol": "MNQ",
                "side": "SELL",
                "quantity": 1,
                "type": "MARKET",
                "reason": "trend_continuation_short",
                "metadata": {
                    "signal_source": "stage_graph_spec",
                    "workflow_id": "wf-short-continuation",
                },
            }
        ],
    )

    assert delegated_payloads == []
    assert len(client.calls) == 1
    assert client.calls[0].side == OrderSide.SELL


@pytest.mark.asyncio
async def test_reverse_signal_uses_extended_exit_cooldown() -> None:
    strategy = _DummyStrategy(name="dom1")

    async def _position_provider(_strategy_key, _symbol):
        return 1.0

    executor = StrategyOrderExecutor(
        _DummyClient(),  # type: ignore[arg-type]
        position_provider=_position_provider,
    )
    executor._exit_cooldown_seconds = 30.0  # type: ignore[attr-defined]
    executor._reverse_signal_exit_cooldown_seconds = 180.0  # type: ignore[attr-defined]
    seen: dict[str, float] = {}

    async def _capture_cooldown(*, strategy_id, symbol, cooldown_seconds=None):
        seen["cooldown"] = float(cooldown_seconds or 0.0)
        return True, "memory"

    executor._acquire_exit_cooldown = _capture_cooldown  # type: ignore[method-assign]

    submission = OrderSubmissionRequest(symbol="MES", side=OrderSide.SELL, quantity=1.0)
    permitted, reason = await executor._passes_risk(
        strategy,
        submission,
        {
            "symbol": "MES",
            "side": "SELL",
            "quantity": 1.0,
            "type": "MARKET",
            "metadata": {"close_position": True, "exit_intent": "reverse_signal"},
            "reason": "reverse_signal",
        },
    )

    assert permitted is True
    assert reason is None
    assert seen["cooldown"] == pytest.approx(180.0)


@pytest.mark.asyncio
async def test_exit_cooldown_memory_path_delegates_to_shared_runtime_rule(monkeypatch) -> None:
    executor = StrategyOrderExecutor(_DummyClient())  # type: ignore[arg-type]
    executor._exit_cooldown_seconds = 30.0  # type: ignore[attr-defined]
    calls = []

    def fake_evaluate_runtime_risk_rule(rule, **kwargs):  # noqa: ANN001
        calls.append((rule, kwargs))
        return {"decision": "block", "reason": "cooldown after order blocked signal", "metrics": {}}

    monkeypatch.setattr(risk_runtime, "evaluate_runtime_risk_rule", fake_evaluate_runtime_risk_rule)

    allowed, source = await executor._acquire_exit_cooldown(  # noqa: SLF001
        strategy_id="dom1",
        symbol="MES",
        cooldown_seconds=30.0,
    )
    assert allowed is True
    assert source == "memory"

    allowed, source = await executor._acquire_exit_cooldown(  # noqa: SLF001
        strategy_id="dom1",
        symbol="MES",
        cooldown_seconds=30.0,
    )

    assert allowed is False
    assert source == "memory"
    assert calls
    assert calls[-1][0]["type"] == "cooldown_after_order"
    assert calls[-1][0]["params"]["cooldownSeconds"] == pytest.approx(30.0)
    assert calls[-1][1]["scope"] == "order"


def test_risk_global_halt_is_treated_as_expected_order_rejection() -> None:
    exc = OrdersClientResponseError(400, "risk_global_halt")
    assert _is_expected_order_rejection(exc) is True


def test_non_risk_error_is_not_treated_as_expected_order_rejection() -> None:
    exc = OrdersClientResponseError(400, "invalid_quantity")
    assert _is_expected_order_rejection(exc) is False


def test_build_submission_excludes_top_level_indicator_metrics_from_raw_payload() -> None:
    strategy = _DummyStrategy(name="predictive")
    executor = StrategyOrderExecutor(_DummyClient())  # type: ignore[arg-type]
    submission, reason = executor._build_submission(  # noqa: SLF001
        strategy,
        {
            "symbol": "MNQ",
            "side": "BUY",
            "quantity": 1,
            "type": "MARKET",
            "reason": "predictive-buy",
            "probability": 0.91,
            "policy_score": 0.37,
            "metadata": {
                "probability": 0.91,
                "policy_score": 0.37,
                "signal_id": "sig-139",
            },
        },
    )

    assert reason is None
    assert submission is not None
    raw_payload = submission.raw_payload
    assert isinstance(raw_payload, dict)
    assert raw_payload.get("symbol") == "MNQ"
    assert raw_payload.get("reason") == "predictive-buy"
    assert "probability" not in raw_payload
    assert "policy_score" not in raw_payload
    assert isinstance(raw_payload.get("metadata"), dict)
    assert raw_payload["metadata"]["probability"] == pytest.approx(0.91)
    assert raw_payload["metadata"]["policy_score"] == pytest.approx(0.37)
