"""Order-owned Copilot exits use the real ledger, scoped HTTP read and EE queue."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.orders.models import OrderRecord, OrderType
from src.orders.service import OrderExecutionService
from src.risk_service.entry_references import restore
from src.risk_service.spec_runtime import build_spec_runtime_record
from src.risk_service.strategy_positions import contexts
from src.strategy_spec_service.copilot_order_protection import build, active_records
from tests.risk_service.test_strategy_position_isolation import setup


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
