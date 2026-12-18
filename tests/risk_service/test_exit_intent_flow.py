from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.orders.models import OrderSource
from ati_shared_sdk.common.orders import OrderSide
from src.risk.engine import PositionRiskContext
from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import RiskStateStore
from src.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel, RiskRule


@pytest.fixture(autouse=True)
def market_open_for_intent_tests(monkeypatch):
    monkeypatch.setattr(RiskService, '_is_submission_market_open', staticmethod(lambda submission: (True, None)))


class _DummyOrdersClient:
    def __init__(self) -> None:
        self.submissions = []

    async def submit_order(self, submission):
        self.submissions.append(submission)
        return {"id": len(self.submissions), "status": "Submitted"}


@pytest.mark.asyncio
async def test_ee_templates_and_position_only_application_work_without_saved_templates():
    from src.risk_service.routes.exit_engine import list_templates, upsert_settings
    from src.risk_service.schemas import ExitSettingsPayload

    service = RiskService(RiskServiceSettings())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(risk_service=service)))
    assert not await service.list_rules()
    templates = (await list_templates(request))["items"]
    assert {item.id for item in templates} == {"builtin:atr", "builtin:trail-atr"}
    result = await upsert_settings(ExitSettingsPayload(symbol="MES", template_id="builtin:trail-atr"), request)
    rule = await service.get_rule(result["rule"]["id"])
    assert service._resolve_effective_exit_config(rule)["exit_mode"] == "trail_atr"
    assert service._resolve_effective_exit_config(rule)["take_profit_offset"] == 4

    result = await upsert_settings(
        ExitSettingsPayload(symbol="MNQ", enabled=False, position_limit={"max_net": 2, "max_short": 1}), request)
    limit_rule = await service.get_rule(result["rule"]["id"])
    assert not limit_rule.enabled
    assert limit_rule.position_limit.max_net == 2 and limit_rule.position_limit.max_short == 1
    assert service._extract_exit_config_from_notes(limit_rule.notes)["asset_position_limits_only"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_enabled", [False, True])
async def test_ee_saves_mnq_limits_alongside_the_legacy_fixed_rule(legacy_enabled):
    from fastapi import HTTPException
    from src.risk.models import PositionLimit
    from src.risk_service.routes.exit_engine import upsert_settings
    from src.risk_service.schemas import ExitSettingsPayload
    from src.risk_service.service import RiskRuleConflictError

    service = RiskService(RiskServiceSettings())
    legacy = RiskRule(id="1", db_id=1, symbol="MNQ", rule_type="fixed", enabled=legacy_enabled,
                      position_limit=PositionLimit(max_net=0), stop_loss_offset=200, take_profit_offset=320)
    service.engine.upsert_rule(legacy)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(risk_service=service)))
    payload = ExitSettingsPayload(symbol="MNQ", enabled=False, position_limit={"max_net": 2})
    with pytest.raises(HTTPException) as wrong_rule:
        await upsert_settings(payload.model_copy(update={"rule_id": "1"}), request)
    assert wrong_rule.value.status_code == 409

    saved = (await upsert_settings(payload, request))["rule"]
    assert saved["id"] != legacy.id and saved["position_limit"]["max_net"] == 2
    assert await service.get_rule("1") == legacy

    stored = await service.get_rule(saved["id"])
    service.engine.upsert_rule(replace(stored, db_id=2))
    updated = (await upsert_settings(payload.model_copy(update={"rule_id": stored.id}), request))["rule"]
    assert updated["id"] == stored.id
    assert await service.get_rule("1") == legacy
    changed_legacy = replace(legacy, take_profit_offset=330)
    assert await service.upsert_rule(changed_legacy) == changed_legacy
    with pytest.raises(RiskRuleConflictError):
        await service.upsert_rule(replace(legacy, id="other-fixed", db_id=None))


@pytest.mark.asyncio
async def test_reverse_intent_triggers_close_order_when_position_exists() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MES",
                    "position": 2,
                    "avg_cost": 5000,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )

    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )

    await service.record_strategy_intent(
        {
            "symbol": "MES",
            "strategy_id": "dom-1",
            "action": "reverse_signal",
            "side": "SELL",
        }
    )

    assert len(orders.submissions) == 1
    submission = orders.submissions[0]
    assert submission.symbol == "MES"
    assert submission.quantity == 2.0
    assert submission.order_source is OrderSource.RISK
    assert submission.strategy == "dom-1"
    assert submission.metrics_owner_id == "dom-1"

    summary = await service.exit_engine_summary(symbol="MES", limit=20)
    assert summary["items"][0]["stats"]["strategy_signals_processed"] == 1
    assert summary["items"][0]["stats"]["triggered_orders"] == 1
    assert len(summary["orders"]) == 1
    assert summary["orders"][0]["order_id"] == 1


@pytest.mark.asyncio
async def test_reverse_exit_intent_in_metadata_overrides_generic_close_action() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 21000,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )

    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service.engine.upsert_rule(
        RiskRule(
            id="mnq-shared",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes=(
                'exit_config: {"template_id":"shared","strategy_signal_exit_enabled":false,'
                '"reverse_signal_policy":"close_only"}'
            ),
            db_id=10,
        )
    )

    await service.record_strategy_intent(
        {
            "symbol": "MNQ",
            "strategy_id": "18",
            "action": "close_position",
            "side": "SELL",
            "metadata": {"exit_intent": "reverse_signal", "strategy_name": "Trend Coded Signal"},
        }
    )

    assert orders.submissions == []
    summary = await service.exit_engine_summary(symbol="MNQ", limit=20)
    assert summary["items"][0]["stats"]["intercepted_orders"] == 1
    assert summary["items"][0]["stats"]["blocked_orders"] == 1


@pytest.mark.asyncio
async def test_reverse_signal_exit_disable_is_respected() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 2,
                    "avg_cost": 21000,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )

    orders = _DummyOrdersClient()
    settings = RiskServiceSettings()
    service = RiskService(
        settings,
        state_store=state_store,
        orders_client=orders,
    )
    service.engine.upsert_rule(
        RiskRule(
            id="mnq-shared",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes=(
                'exit_config: {"template_id":"shared","strategy_signal_exit_enabled":false,'
                '"reverse_signal_policy":"close_only"}'
            ),
            db_id=10,
        )
    )

    await service.record_strategy_intent(
        {
            "symbol": "MNQ",
            "strategy_id": "18",
            "action": "close_position",
            "side": "SELL",
            "quantity": 2,
            "metadata": {"exit_intent": "reverse_signal", "strategy_name": "Trend Coded Signal"},
        }
    )

    assert orders.submissions == []
    summary = await service.exit_engine_summary(symbol="MNQ", limit=20)
    assert summary["items"][0]["stats"]["intercepted_orders"] == 1
    assert summary["items"][0]["stats"]["blocked_orders"] == 1


@pytest.mark.asyncio
async def test_reverse_intent_is_intercepted_when_position_is_flat() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )

    await service.record_strategy_intent(
        {
            "symbol": "MES",
            "strategy_id": "dom-1",
            "action": "reverse_signal",
            "side": "SELL",
        }
    )

    assert orders.submissions == []
    summary = await service.exit_engine_summary(symbol="MES", limit=20)
    assert summary["items"][0]["stats"]["strategy_signals_processed"] == 1
    assert summary["items"][0]["stats"]["intercepted_orders"] == 1
    assert summary["items"][0]["stats"]["blocked_orders"] == 1


@pytest.mark.asyncio
async def test_target_position_intent_reduces_position_to_aggregate_target() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MES",
                    "position": 3,
                    "avg_cost": 5000,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    await service.record_strategy_intent(
        {
            "symbol": "MES",
            "strategy_id": "s1",
            "action": "target_position",
            "target_position": 1.0,
        }
    )

    assert len(orders.submissions) == 1
    assert orders.submissions[0].quantity == 2.0
    summary = await service.exit_engine_summary(symbol="MES", limit=20)
    assert summary["items"][0]["runtime"]["aggregated_target_position"] == 1.0


def test_strategy_exit_submission_uses_rule_id_not_strategy_name() -> None:
    service = RiskService(RiskServiceSettings())
    service.engine.upsert_rule(
        RiskRule(
            id="mes:strategy_exit:1",
            symbol="MES",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"exit_mode":"fixed_rr","strategy_id":"7","strategy_name":"Dom1","metrics_owner_id":"7"}',
        )
    )

    event = RiskEvent(
        rule_id="mes:strategy_exit:1",
        symbol="MES",
        message="Take profit threshold reached",
        level=RiskEventLevel.WARNING,
        created_at=datetime.now(timezone.utc),
    )
    action = RiskAction(
        action=RiskActionType.CLOSE_POSITION,
        symbol="MES",
        side=OrderSide.SELL,
        quantity=1.0,
        description="Close position from exit rule",
    )

    submission = service._build_order_submission(event, action)

    assert submission is not None
    assert submission.order_source is OrderSource.RISK
    assert submission.strategy == "7"
    assert submission.strategy_name == "Dom1"
    assert submission.metrics_owner_id == "7"
    assert submission.rule_id == "Exit Rule: Fixed Rr"


def test_derive_risk_order_code_relabels_adverse_take_profit_as_stop_loss() -> None:
    event = RiskEvent(
        rule_id="mes:strategy_exit:1",
        symbol="MES",
        message="Price 6753.75 reached take-profit price 6686.00",
        level=RiskEventLevel.WARNING,
        created_at=datetime.now(timezone.utc),
        metrics={
            "market_price": 6753.75,
            "avg_cost": 6764.0,
            "position": 2.0,
            "take_profit_threshold": 6686.0,
        },
    )
    action = RiskAction(
        action=RiskActionType.CLOSE_POSITION,
        symbol="MES",
        side=OrderSide.SELL,
        quantity=2.0,
        description="Close position from take profit",
    )

    assert RiskService._derive_risk_order_code(event, action) == "SL"


@pytest.mark.asyncio
async def test_upsert_strategy_exit_rule_disables_other_enabled_rules_for_same_symbol() -> None:
    service = RiskService(RiskServiceSettings())
    first = await service.upsert_rule(
        RiskRule(
            id="mes:strategy_exit:1",
            symbol="MES",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"template_id":"t1","exit_mode":"fixed_rr"}',
        )
    )
    second = await service.upsert_rule(
        RiskRule(
            id="mes:strategy_exit:2",
            symbol="MES",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"template_id":"t2","exit_mode":"fixed_rr"}',
        )
    )

    rules = await service.list_rules()
    first_rule = next(rule for rule in rules if rule.id == first.id)
    second_rule = next(rule for rule in rules if rule.id == second.id)
    assert first_rule.enabled is False
    assert second_rule.enabled is True


@pytest.mark.asyncio
async def test_upsert_strategy_managed_exit_rule_is_forced_disabled() -> None:
    service = RiskService(RiskServiceSettings())
    template_rule = await service.upsert_rule(
        RiskRule(
            id="13",
            symbol="M2K",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"template_id":"12","exit_mode":"fixed_rr"}',
        )
    )
    strategy_rule = await service.upsert_rule(
        RiskRule(
            id="1:M2K:fixed-exit",
            symbol="M2K",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"strategy_id":"1","strategy_name":"Dom1","metrics_owner_id":"1","exit_mode":"fixed_rr"}',
        )
    )

    rules = await service.list_rules()
    template_stored = next(rule for rule in rules if rule.id == template_rule.id)
    strategy_stored = next(rule for rule in rules if rule.id == strategy_rule.id)
    assert template_stored.enabled is True
    assert strategy_stored.enabled is False


@pytest.mark.asyncio
async def test_startup_normalizes_multiple_enabled_strategy_exit_rules_per_symbol() -> None:
    service = RiskService(RiskServiceSettings())
    service.engine.upsert_rule(
        RiskRule(
            id="10",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"template_id":"12","exit_mode":"atr"}',
        )
    )
    service.engine.upsert_rule(
        RiskRule(
            id="1387",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes='exit_config: {"strategy_id":"1","strategy_name":"Dom1","metrics_owner_id":"1","exit_mode":"fixed_rr"}',
        )
    )

    await service.startup()

    rules = await service.list_rules()
    enabled_mnq_rules = [
        rule
        for rule in rules
        if (rule.symbol or "").upper() == "MNQ"
        and (rule.rule_type or "").lower() == "strategy_exit"
        and rule.enabled
    ]
    assert len(enabled_mnq_rules) == 1
    assert enabled_mnq_rules[0].id == "10"


@pytest.mark.asyncio
async def test_strategy_intent_uses_matching_strategy_rule_control_before_generic_symbol_rule() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 21000,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    orders = _DummyOrdersClient()
    service = RiskService(
        RiskServiceSettings(),
        state_store=state_store,
        orders_client=orders,
    )
    service.engine.upsert_rule(
        RiskRule(
            id="generic-mnq",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes=(
                'exit_config: {"template_id":"shared","exit_mode":"fixed_rr",'
                '"strategy_signal_exit_enabled": true}'
            ),
            db_id=20,
        )
    )
    service.engine.upsert_rule(
        RiskRule(
            id="trend-coded-mnq",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            notes=(
                'exit_config: {"strategy_name":"Trend Coded Signal","exit_mode":"fixed_rr",'
                '"strategy_signal_exit_enabled": false}'
            ),
            db_id=10,
        )
    )

    await service.record_strategy_intent(
        {
            "symbol": "MNQ",
            "strategy_id": "Trend Coded Signal",
            "action": "reverse_signal",
            "side": "SELL",
        }
    )

    assert orders.submissions == []
    summary = await service.exit_engine_summary(symbol="MNQ", limit=20)
    assert summary["items"][0]["stats"]["intercepted_orders"] == 1
    assert summary["items"][0]["stats"]["blocked_orders"] == 1


@pytest.mark.asyncio
async def test_exit_engine_summary_ignores_stale_fixed_prices_for_short_atr_rule() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -3,
                    "avg_cost": 29433.75,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    await state_store.update_price(
        {
            "symbol": "MNQ",
            "last": 29388.0,
        }
    )
    state_store._atr_values["MNQ"] = {"5m": 32.0}

    service = RiskService(RiskServiceSettings(), state_store=state_store)
    service.engine.upsert_rule(
        RiskRule(
            id="mnq:strategy_exit:1",
            symbol="MNQ",
            enabled=True,
            rule_type="strategy_exit",
            stop_loss_price=29248.5,
            take_profit_price=29370.0,
            stop_loss_offset=1.0,
            take_profit_offset=2.0,
            notes=(
                'exit_config: {"template_id":"t1","exit_mode":"atr","atr_timeframe":"5m",'
                '"stop_loss_mode":"atr","take_profit_mode":"atr",'
                '"stop_loss_price":29248.5,"take_profit_price":29370.0,'
                '"stop_loss_offset":1.0,"take_profit_offset":2.0}'
            ),
        )
    )

    summary = await service.exit_engine_summary(symbol="MNQ", limit=20)
    runtime = summary["items"][0]["runtime"]

    assert runtime["stop_loss_price"] == pytest.approx(29465.75)
    assert runtime["take_profit_price"] == pytest.approx(29369.75)


@pytest.mark.asyncio
async def test_exit_engine_summary_resolves_trail_atr_targets_from_inherited_template() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": 1,
                    "avg_cost": 29540.0,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    await state_store.update_price({"symbol": "MNQ", "last": 29553.5})
    state_store._atr_values["MNQ"] = {"15m": 26.0}

    service = RiskService(RiskServiceSettings(), state_store=state_store)
    service.engine.upsert_rule(
        RiskRule(
            id="template:trail-atr",
            symbol=None,
            enabled=True,
            rule_type="exit_template",
            notes=(
                'exit_config: {"template_name":"Trail ATR","exit_mode":"trail_atr",'
                '"atr_timeframe":"15m","stop_loss_mode":"atr","take_profit_mode":"atr",'
                '"stop_loss_offset":1.0,"take_profit_offset":2.0,"trailing_enabled":true,'
                '"trailing_offset":5.0}'
            ),
        )
    )
    rule = RiskRule(
        id="mnq:strategy_exit:trail",
        symbol="MNQ",
        enabled=True,
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"template_id":"template:trail-atr","exit_mode":"trail_atr",'
            '"atr_timeframe":"inherit","stop_loss_mode":"inherit","take_profit_mode":"inherit",'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    service.engine.upsert_rule(rule)

    summary = await service.exit_engine_summary(symbol="MNQ", limit=20)
    item = summary["items"][0]
    runtime = item["runtime"]

    assert runtime["atr_value"] == pytest.approx(26.0)
    assert runtime["atr_timeframe"] == "15m"
    assert runtime["stop_loss_price"] == pytest.approx(29527.5)
    assert runtime["take_profit_price"] == pytest.approx(29605.5)
    assert service._rule_uses_atr(rule) is True
    assert service._rule_atr_timeframe(rule) == "15m"


@pytest.mark.asyncio
async def test_exit_engine_summary_trail_atr_uses_trailing_state_for_prices() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MES",
                    "position": 1,
                    "avg_cost": 7453.5,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    await state_store.update_price({"symbol": "MES", "last": 7460.25})
    state_store._atr_values["MES"] = {"5m": 6.7}

    service = RiskService(RiskServiceSettings(), state_store=state_store)
    rule = RiskRule(
        id="mes:strategy_exit:trail",
        symbol="MES",
        enabled=True,
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","atr_timeframe":"5m",'
            '"stop_loss_mode":"atr","take_profit_mode":"atr",'
            '"stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    service.engine.upsert_rule(rule)
    service.engine.evaluate_position(
        PositionRiskContext(
            symbol="MES",
            quantity=1.0,
            avg_cost=7453.5,
            market_price=7460.25,
            atr_value=6.7,
        )
    )

    summary = await service.exit_engine_summary(symbol="MES", limit=20)
    runtime = summary["items"][0]["runtime"]

    assert runtime["stop_loss_price"] == pytest.approx(7453.55)
    assert runtime["take_profit_price"] == pytest.approx(7473.65)


@pytest.mark.asyncio
async def test_exit_engine_summary_trail_atr_long_stop_does_not_loosen() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MES",
                    "position": 1,
                    "avg_cost": 7453.5,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    state_store._atr_values["MES"] = {"5m": 6.7}

    service = RiskService(RiskServiceSettings(), state_store=state_store)
    rule = RiskRule(
        id="mes:strategy_exit:trail:summary-long",
        symbol="MES",
        enabled=True,
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","atr_timeframe":"5m",'
            '"stop_loss_mode":"atr","take_profit_mode":"atr",'
            '"stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    service.engine.upsert_rule(rule)

    await state_store.update_price({"symbol": "MES", "last": 7460.25})
    first = await service.exit_engine_summary(symbol="MES", limit=20)
    first_runtime = first["items"][0]["runtime"]

    await state_store.update_price({"symbol": "MES", "last": 7458.0})
    second = await service.exit_engine_summary(symbol="MES", limit=20)
    second_runtime = second["items"][0]["runtime"]

    assert first_runtime["stop_loss_price"] == pytest.approx(7453.55)
    assert second_runtime["stop_loss_price"] == pytest.approx(7453.55)
    assert second_runtime["take_profit_price"] == pytest.approx(7471.4)


@pytest.mark.asyncio
async def test_exit_engine_summary_trail_atr_short_stop_does_not_loosen() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MNQ",
                    "position": -1,
                    "avg_cost": 20000.0,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    state_store._atr_values["MNQ"] = {"5m": 15.0}

    service = RiskService(RiskServiceSettings(), state_store=state_store)
    rule = RiskRule(
        id="mnq:strategy_exit:trail:summary-short",
        symbol="MNQ",
        enabled=True,
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","atr_timeframe":"5m",'
            '"stop_loss_mode":"atr","take_profit_mode":"atr",'
            '"stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    service.engine.upsert_rule(rule)

    await state_store.update_price({"symbol": "MNQ", "last": 19970.0})
    first = await service.exit_engine_summary(symbol="MNQ", limit=20)
    first_runtime = first["items"][0]["runtime"]

    await state_store.update_price({"symbol": "MNQ", "last": 19980.0})
    second = await service.exit_engine_summary(symbol="MNQ", limit=20)
    second_runtime = second["items"][0]["runtime"]

    assert first_runtime["stop_loss_price"] == pytest.approx(19985.0)
    assert second_runtime["stop_loss_price"] == pytest.approx(19985.0)
    assert second_runtime["take_profit_price"] == pytest.approx(19950.0)


@pytest.mark.asyncio
async def test_exit_engine_summary_trail_atr_take_profit_retracks_with_market_price() -> None:
    state_store = RiskStateStore(position_epsilon=1e-6)
    await state_store.update_positions(
        {
            "positions": [
                {
                    "symbol": "MES",
                    "position": 1,
                    "avg_cost": 7453.5,
                    "account": "DU123",
                    "sec_type": "FUT",
                    "exchange": "CME",
                    "currency": "USD",
                }
            ]
        }
    )
    await state_store.update_price({"symbol": "MES", "last": 7458.0})
    state_store._atr_values["MES"] = {"5m": 6.7}

    service = RiskService(RiskServiceSettings(), state_store=state_store)
    rule = RiskRule(
        id="mes:strategy_exit:trail:retrack",
        symbol="MES",
        enabled=True,
        rule_type="strategy_exit",
        stop_loss_offset=1.0,
        take_profit_offset=2.0,
        notes=(
            'exit_config: {"exit_mode":"trail_atr","atr_timeframe":"5m",'
            '"stop_loss_mode":"atr","take_profit_mode":"atr",'
            '"stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true,"trailing_offset":5.0}'
        ),
    )
    service.engine.upsert_rule(rule)
    service.engine.evaluate_position(
        PositionRiskContext(
            symbol="MES",
            quantity=1.0,
            avg_cost=7453.5,
            market_price=7460.25,
            atr_value=6.7,
        )
    )

    summary = await service.exit_engine_summary(symbol="MES", limit=20)
    runtime = summary["items"][0]["runtime"]

    assert runtime["stop_loss_price"] == pytest.approx(7453.55)
    assert runtime["take_profit_price"] == pytest.approx(7471.4)


@pytest.mark.asyncio
async def test_active_atr_timeframe_matches_contract_symbol_by_root() -> None:
    service = RiskService(RiskServiceSettings())
    rule = RiskRule(
        id="mnq:strategy_exit:trail",
        symbol="MNQ",
        enabled=True,
        rule_type="strategy_exit",
        notes=(
            'exit_config: {"exit_mode":"trail_atr","atr_timeframe":"5m",'
            '"stop_loss_mode":"atr","take_profit_mode":"atr",'
            '"stop_loss_offset":1.0,"take_profit_offset":2.0,'
            '"trailing_enabled":true}'
        ),
    )
    service.engine.upsert_rule(rule)

    assert service.active_atr_timeframe_for_symbol("MNQM26") == "5m"
    assert service.atr_targets_for_symbol_and_source("MNQM26", "5m") == ("5m",)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["buy", "sell", "hold"])
async def test_retired_simulation_cannot_submit_strategy_intent_orders(action):
    orders = _DummyOrdersClient()
    service = RiskService(RiskServiceSettings(),
                          orders_client=orders)
    class UnavailableSimulation:
        async def estimate(self, payload):
            raise AssertionError("retired Simulation must not be called")
    # Even an old in-memory dependency cannot reactivate the removed branch.
    service._simulation_client = UnavailableSimulation()
    result = await service.record_strategy_intent({"symbol": "SPY", "strategy_id": "test",
                                                   "action": action, "side": "BUY", "quantity": 1})
    assert "simulation" not in result
    assert "exec_plan_id" not in result
    assert "order" not in result
    assert orders.submissions == []
