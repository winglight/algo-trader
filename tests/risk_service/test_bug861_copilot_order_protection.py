"""Order-owned Copilot exits use the real ledger, scoped HTTP read and EE queue."""
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.orders.models import OrderRecord, OrderType
from src.orders.service import OrderExecutionService
from src.risk_service.entry_references import restore
from src.risk_service.position_protection import ee_state
from src.risk_service.spec_runtime import build_spec_runtime_record
from src.risk_service.strategy_positions import contexts
from src.strategy_spec_service.copilot_order_protection import build, active_records
from tests.risk_service.test_strategy_position_isolation import setup


@pytest.mark.asyncio
@pytest.mark.parametrize('trail_stop', [False, True])
async def test_first_broker_stop_uses_the_opening_execution_average(trail_stop):
    service, base, repo, client, _, _ = await setup()
    operation = 'a'*64
    owner = 'copilot-plan:' + operation
    plan = dict(symbol='MNQ', side='buy', timeframe='5m', entryPrice='26402.50',
                stopLossPrice='26337.25', takeProfitPrices=['26536'])
    policy = {'riskDistance': '65.25', 'tickSize': '.25'}
    policy.update({'targetDistance': '133.50'} if trail_stop else {'targetPrice': '26536'})
    record = build_spec_runtime_record(build(plan, operation, {},
        ee_mode='trail_stop' if trail_stop else 'fixed', fill_policy=policy))
    service._spec_runtime_registry.replace_for_symbol('MNQ', [record])
    opening = repo.rows[0]
    opening.update(execution_price=26370.50, avg_fill_price=26370.50, metrics_owner_id=owner,
                   deployment_id=None, package_id=None, package_version_id=None,
                   strategy='copilot', strategy_name='copilot', workflow_id=record.workflow_id, spec_hash=record.spec_hash)
    opening['raw_payload']['metadata'] = {'entrySignal': {'referenceLevels': {
        'copilotStop': 26303.50, 'copilotTarget': 26536,
    }}}
    protection = service._position_protection
    protection.routing = AsyncMock(return_value=('ib', 'broker_stop'))
    protection.schedule = Mock()
    try:
        await protection._prepare_initial_stops(base)
        (scheduled_record, position, stop) = protection.schedule.call_args.args
        assert scheduled_record.spec_hash == record.spec_hash
        assert position.position_owner_id == owner and position.avg_cost == 26370.50
        assert stop == 26305.25
        state = ee_state(service, record, position)
        assert state.risk.current_take_profit_price == (26504 if trail_stop else 26536)
        assert state.risk.reference_trailing_points == (
            {'copilotStop': 65.25, 'copilotTarget': 133.50} if trail_stop else {}
        )
        position.market_timestamp = position.position_opened_at + timedelta(seconds=10)
        position.market_price = 26410
        await service._evaluate_spec_exit_decision(position)
        assert state.risk.effective_stop_price == (26344.75 if trail_stop else 26305.25)
        assert state.risk.current_take_profit_price == (26543.50 if trail_stop else 26536)
        position.market_timestamp += timedelta(seconds=1)
        position.market_price = 26390
        await service._evaluate_spec_exit_decision(position)
        assert state.risk.effective_stop_price == (26344.75 if trail_stop else 26305.25)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "trail_stop"])
async def test_position_dialog_reads_opening_levels_and_queues_a_crossed_saved_target(monkeypatch, mode):
    from datetime import datetime, timezone

    import fakeredis.aioredis

    from src.position_exit_level_contract import PositionExitLevelUpdate
    from src.risk_service import position_protection
    from src.risk_service.routes.exit_engine import update_position_exit_level
    from src.risk_service.strategy_positions import summary

    service, base, repo, client, _, _ = await setup()
    operation = "a" * 64
    record = build_spec_runtime_record(build(
        dict(symbol="MNQ", side="buy", timeframe="5m", entryPrice="100",
             stopLossPrice="90", takeProfitPrices=["135"]), operation, {}, ee_mode=mode,
    ))
    service._spec_runtime_registry.replace_for_symbol("MNQ", [record])
    opening = repo.rows[0]
    opening.update(metrics_owner_id=f"copilot-plan:{operation}", deployment_id=None, package_id=None,
                   package_version_id=None, strategy="copilot", workflow_id=record.workflow_id,
                   spec_hash=record.spec_hash)
    opening["raw_payload"]["metadata"] = {
        "entrySignal": {"referenceLevels": {"copilotStop": 90, "copilotTarget": 135}},
    }
    redis = fakeredis.aioredis.FakeRedis()
    service._redis_manager = SimpleNamespace(get_client=AsyncMock(return_value=redis))
    service._position_evaluation_session = AsyncMock(return_value="RTH")
    service.publish_exit_summary_snapshot = AsyncMock()
    base.market_price = 115
    base.market_timestamp = datetime.now(timezone.utc)
    try:
        (owned,) = await contexts(service, base)
        (before,) = await summary(service, "MNQ")
        assert (before["stop_loss_price"], before["take_profit_price"]) == (90, 135)
        assert before["price_editable"] and before["exit_level_source"] == "position"
        monkeypatch.setattr(position_protection, "editable_position", AsyncMock(return_value=(record, owned, "FUT")))
        payload = PositionExitLevelUpdate(symbol="MNQ", contract_id=owned.contract_id,
            position_id=owned.position_lifecycle_id, levels={"sl": 95, "tp": 113})
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(risk_service=service)))
        receipt = await update_position_exit_level(request, payload, "fixture")
        assert receipt["levels"] == {"sl": 95, "tp": 113}
        await service._live_position_orders.stop()
        (exit_order,) = [item for item in client.submissions if item.order_type == OrderType.MARKET]
        assert exit_order.rule_id == "spec-ee:copilot:copilot-target"
        assert exit_order.quantity == 1 and exit_order.metrics_owner_id == f"copilot-plan:{operation}"
        (updated,) = await summary(service, "MNQ")
        assert (updated["stop_loss_price"], updated["take_profit_price"]) == (95, 113)
    finally:
        await redis.aclose()
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('price,reason', [(90, 'stop'), (120, 'profit')])
async def test_copilot_order_has_scoped_native_stop_target_and_notes_without_deployment(price, reason):
    service, base, repo, client, _, _ = await setup()
    operation = 'a'*64
    plan = dict(symbol='MNQ', side='buy', timeframe='5m', entryPrice='100', stopLossPrice='90', takeProfitPrices=['120'])
    value = build(plan, operation, dict(turnId='turn', planId='buy', question='Original question', answer='Original answer'))
    record = build_spec_runtime_record(value)
    service._spec_runtime_registry.replace_for_symbol('MNQ', [record])
    opening = repo.rows[0]
    opening.update(metrics_owner_id='copilot-plan:'+operation, deployment_id=None, package_id=None, package_version_id=None,
                   strategy='copilot', strategy_name='copilot', workflow_id=record.workflow_id, spec_hash=record.spec_hash)
    opening['raw_payload']['metadata'] = {'entrySignal': {'referenceLevels': {'copilotStop':90, 'copilotTarget':120}}}
    try:
        owned = await contexts(service, base)
        assert len(owned) == 1 and owned[0].quantity == 1
        await restore(service, record, owned[0])  # Real Orders HTTP proof, no deployment ID.
        base.market_price = price
        await service.evaluate_position(base)
        await service.evaluate_position(base)
        exits = [item for item in client.submissions if item.order_type == OrderType.MARKET]
        assert [item.rule_id for item in exits] == ['spec-ee:copilot:copilot-target' if reason == 'profit' else 'spec-ee:copilot:copilot-stop']
        exit_order = exits[0]
        assert exit_order.quantity == 1 and exit_order.deployment_id is None
        assert exit_order.strategy == exit_order.strategy_name == 'copilot'
        assert exit_order.metrics_owner_id == 'copilot-plan:'+operation
        assert 'Original question' in exit_order.notes and reason in exit_order.notes
        assert exit_order.raw_payload['metadata']['strategy_position_scope']['entryLinks'] == [{'order_id':'1', 'quantity':'1'}]
        from src.orders.display_semantics import resolve_exit_reason_semantic
        mapped = OrderRecord.from_row({**opening, 'id':99, 'side':'SELL', 'notes':exit_order.notes,
                                       'raw_payload':exit_order.raw_payload, 'position_effect':'CLOSE'})
        assert resolve_exit_reason_semantic(mapped) == ('stop_loss' if reason == 'stop' else 'take_profit')
        from src.risk_service.spec_exit_scope import expected_scope
        scope = expected_scope(record, owned[0])
        assert OrderExecutionService.spec_exit_record_matches_scope(OrderRecord.from_row(opening), scope)
        assert not OrderExecutionService.spec_exit_record_matches_scope(OrderRecord.from_row(opening), {**scope, 'expected_metrics_owner_id':'copilot-plan:'+'b'*64})
        assert not OrderExecutionService.spec_exit_record_matches_scope(OrderRecord.from_row(opening), {**scope, 'expected_spec_hash':'wrong'})
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_restart_restores_only_surviving_order_protection_and_never_creates_strategy():
    import json
    one = build(dict(symbol='QQQ', timeframe='5m'), 'a'*64, {})
    two = build(dict(symbol='QQQ', timeframe='5m'), 'b'*64, {})
    service = SimpleNamespace(repository=SimpleNamespace(fetch_all=AsyncMock(return_value=[
        {'receipt_json':json.dumps({'orderProtection':value})} for value in (one,two)])),
        _orders_client=SimpleNamespace(get_current_strategy_positions=AsyncMock(return_value={
            'schemaVersion':'strategy-positions.v1','positions':[{'ownerId':'copilot-plan:'+'a'*64}]})))
    assert await active_records(service,'QQQ') == [one]
    service._orders_client.get_current_strategy_positions.return_value = {'schemaVersion':'invalid'}
    with pytest.raises(ValueError, match='ownership_unavailable'):
        await active_records(service,'QQQ')


@pytest.mark.asyncio
async def test_copilot_performance_aggregates_actual_order_fills_across_plans():
    from tests.orders.performance_fixtures import execution, FactsRepository
    from src.orders.performance_calendar import calendar_snapshot
    rows = []
    for index, owner in enumerate(('copilot-plan:'+'a'*64, 'copilot-plan:'+'b'*64, 'manual')):
        rows.extend([execution(f'open-{index}',index*2+1,'BUY',2,100,owner,.1),
                     execution(f'close-{index}',index*2+2,'SELL',2,110,owner,.1)])
    result = await calendar_snapshot(FactsRepository(rows),start=date(2026,10,1),end=date(2026,10,1),
                                     month_anchor=date(2026,10,1),strategy_filter='copilot')
    assert result['strategy_options'] == ['copilot','manual']
    assert result['month_summary']['netPnl'] == pytest.approx(39.6)


@pytest.mark.parametrize('direction', [1, -1], ids=['long', 'short'])
def test_trailing_reference_prices_ratchet_stop_and_test_previous_profit_target(direction):
    from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, evaluate_ee
    from src.strategy_spec_service.copilot_order_protection import restore as restore_protection

    plan = dict(symbol='MNQ', timeframe='5m', entryPrice='100', stopLossPrice=str(100-10*direction),
                takeProfitPrices=[str(100+8*direction), str(100+20*direction)], partialCloseQuantity=1)
    spec = restore_protection(build(plan, 'a'*64, {}, ee_mode='trail_stop'))
    state = EEContext(position=EEPosition(symbol='MNQ', side='long' if direction == 1 else 'short',
                                         quantity=3, entryPrice=102))
    state.risk.reference_trailing_points = spec.trailing_points

    def quote(offset):
        return evaluate_ee(spec.exit_engine_spec, state, EEMarketSnapshot(price=102+offset*direction))

    assert quote(0).action.type == 'PLACE_STOP'
    assert state.risk.current_stop_price == 102-10*direction
    before_rally = state.model_copy(deep=True)
    assert quote(5).action.type == 'MOVE_STOP'
    assert state.risk.current_stop_price == 102-5*direction
    assert state.risk.current_take_profit_price == 102+25*direction
    assert quote(2).action.type == 'NO_ACTION'
    assert state.risk.current_stop_price == 102-5*direction
    assert state.risk.current_take_profit_price == 102+22*direction
    partial = quote(10)
    assert partial.action.type == 'PARTIAL_EXIT' and partial.action.close_percent == pytest.approx(1/3)
    final = quote(30)
    assert final.action.type == 'EXIT_POSITION' and final.action.target_price == 102+30*direction

    # Narrowing the distance below entry anchors at the current price.
    adverse = 102-5*direction
    before_rally.risk.reference_trailing_points['copilotStop'] = 1
    narrowed = evaluate_ee(spec.exit_engine_spec, before_rally, EEMarketSnapshot(price=adverse))
    assert narrowed.action.type == 'MOVE_STOP' and narrowed.action.target_price == adverse-direction
    assert before_rally.risk.initial_stop_price == 102-10*direction


@pytest.mark.asyncio
async def test_trailing_chart_edits_survive_restart_and_native_exit_uses_the_moving_price(monkeypatch):
    from datetime import datetime, timedelta, timezone
    import fakeredis.aioredis
    from ati_shared_sdk.common.risk_api import PositionExitLevelUpdate
    from src.risk_service import position_protection
    from src.risk_service.routes.exit_engine import update_position_exit_level
    from src.risk_service.spec_runtime import SpecEEStateStore

    service, base, repo, client, _, _ = await setup()
    redis = fakeredis.aioredis.FakeRedis()
    operation = 'a'*64
    plan = dict(symbol='MNQ', side='buy', timeframe='5m', entryPrice='100', stopLossPrice='90', takeProfitPrices=['120'])
    record = build_spec_runtime_record(build(plan, operation, {}, ee_mode='trail_stop'))
    service._spec_runtime_registry.replace_for_symbol('MNQ', [record])
    repo.rows[0].update(metrics_owner_id='copilot-plan:'+operation, deployment_id=None, package_id=None,
                        package_version_id=None, strategy='copilot', workflow_id=record.workflow_id, spec_hash=record.spec_hash)
    service._redis_manager = SimpleNamespace(get_client=AsyncMock(return_value=redis))
    service._position_protection.routing = AsyncMock(return_value=(None, 'risk_market'))
    try:
        (owned,) = await contexts(service, base)
        started = datetime.now(timezone.utc)-timedelta(minutes=1)
        owned.market_price = 105
        owned.market_timestamp = started
        _, decision, _ = await service._evaluate_spec_exit_decision(owned)
        assert decision['action']['type'] == 'PLACE_STOP'
        state = position_protection.ee_state(service, record, owned)
        assert (state.risk.current_stop_price, state.risk.current_take_profit_price) == (95, 125)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(risk_service=service)))
        monkeypatch.setattr(position_protection, 'editable_position',
                            AsyncMock(return_value=(record, owned, 'FUT')))

        async def drag(field, price):
            payload = PositionExitLevelUpdate(symbol='MNQ', contract_id=owned.contract_id,
                position_id=owned.position_lifecycle_id, field=field, price=price)
            return await update_position_exit_level(request, payload, 'fixture')

        assert (await drag('sl', 85))['desired_price'] == 95
        assert (await drag('tp', 112))['desired_price'] == 112
        assert await service._position_protection.levels(owned) == {}
        assert await redis.ttl(service._spec_ee_state_redis_key(record, owned)) == -1
        service._spec_ee_state_store = SpecEEStateStore()

        # Quotes captured before the drag cannot cross its new levels.
        owned.market_price = 125
        owned.market_timestamp = started-timedelta(seconds=1)
        _, decision, _ = await service._evaluate_spec_exit_decision(owned)
        assert decision['action']['reason'] == 'trailing_quote_out_of_order'
        owned.market_price = 111
        owned.market_timestamp = started+timedelta(seconds=1)
        await service._evaluate_spec_exit_decision(owned)
        state = position_protection.ee_state(service, record, owned)
        assert state.risk.reference_trailing_points == {'copilotStop':20, 'copilotTarget':7}
        assert (state.risk.current_stop_price, state.risk.current_take_profit_price) == (95, 118)
        owned.market_price, owned.market_timestamp = 117, started+timedelta(seconds=2)
        await service.evaluate_position(owned)
        state = position_protection.ee_state(service, record, owned)
        assert (state.risk.current_stop_price, state.risk.current_take_profit_price) == (97, 124)
        owned.market_price, owned.market_timestamp = 124, started+timedelta(seconds=3)
        await service.evaluate_position(owned)
        (order,) = [order for order in client.submissions if order.order_type == OrderType.MARKET]
        assert order.rule_id == 'spec-ee:copilot:copilot-target' and order.quantity == 1
    finally:
        await redis.aclose()
        await client.aclose()
