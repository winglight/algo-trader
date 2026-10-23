"""Current holdings are filtered on proven flat facts before pagination."""
import pytest
from ati_shared_sdk.common.options.canonical import digest, strict_json_loads
from src.options_service.performance import PerformanceQuery, performance_page
from src.options_service.repository import wire
from tests.options.test_performance_grouping import record, Repository


def position_record(identity, **updates):
    item = record(identity)
    value = strict_json_loads(item['payload'])
    value.update(dict(quantities={'frozen-call': 0}, reconciliation_complete=True) | updates)
    item.update(payload=wire(value), payload_hash=digest(value))
    return item


@pytest.mark.asyncio
async def test_proven_closed_positions_are_filtered_before_pagination():
    values = [position_record('closed-' + str(i)) for i in range(20)]
    values.extend([position_record('open', realized=False, quantities={'frozen-call': 1}),
        position_record('reconcile', realized=False),
        position_record('unknown', quantities={})])
    repo = Repository(values)
    query = PerformanceQuery(view='rounds', executed_only=True, open_positions_only=True, limit=2)
    first = await performance_page(repo, 'owner', query)
    assert [item['round_id'] for item in first['items']] == ['open', 'reconcile']
    second = await performance_page(repo, 'owner', query.model_copy(update={'cursor':first['next_cursor']}))
    assert [item['round_id'] for item in second['items']] == ['unknown']
    assert second['next_cursor'] is None
    history = await performance_page(repo, 'owner', PerformanceQuery(view='rounds', limit=50))
    assert len(history['items']) == 23, 'Historical reporting remains available by default'


@pytest.mark.asyncio
async def test_stale_error_unknown_or_contradictory_closed_rows_remain_visible():
    stale = position_record('stale');stale['resource_version'] = 2
    failed = position_record('failed');failed['last_error'] = 'ORDERS_UNAVAILABLE'
    values = [stale, failed, position_record('exposed', quantities={'frozen-call': 1}),
        position_record('null', quantities={'frozen-call': None}),
        position_record('unreconciled', reconciliation_complete=False)]
    repo = Repository(values)
    page = await performance_page(repo, 'owner', PerformanceQuery(view='rounds', open_positions_only=True))
    assert {item['round_id'] for item in page['items']} == {item['round_id'] for item in values}
    assert next(item for item in page['items'] if item['round_id'] == 'stale')['projection_current'] is False
