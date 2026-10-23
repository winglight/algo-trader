"""Position-strip metadata uses each round's hashed frozen plan, not current plans."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.performance import PerformanceQuery, performance_page


NOW = datetime(2026, 10, 22, 14, tzinfo=timezone.utc)
TARGET = dict(broker='IBKR', environment='PAPER', account_id='paper-test', profile_id='test')
LEGS = [dict(leg_id='short-put', ratio=-1, contract=dict(underlying='SPY', expiry='2026-11-20',
    right='PUT', strike='500', contract_id='contract-frozen', multiplier=100))]


def record(*, current=True, realized=False):
    frozen = dict(round_id='round-old', entry_request=dict(context=TARGET,
        spec=dict(legs=deepcopy(LEGS), template_pins=[])))
    value = dict(round_id='round-old', basket_id='basket-archived', execution_target=TARGET,
        round_version=3, realized=realized, state='CLOSED' if realized else 'OPEN', template_pins=[],
        quantities={'short-put': 0 if realized else -2}, opened_at='2026-10-21T14:00:00Z',
        closed_ny_date='2026-10-22' if realized else None, net_pnl='18' if realized else None,
        gross_pnl='20' if realized else None, fees_cash='2', fees_status='FINAL',
        holding_minutes='60', overnight=False, manual_interventions=[])
    return dict(round_id='round-old', resource_version=3 if current else 4, state=value['state'],
        round_payload=canonical_bytes(frozen).decode(), round_hash=digest(frozen), prepared=True,
        payload=canonical_bytes(value).decode(), payload_hash=digest(value), revision=1,
        last_error=None, observed_at=NOW.replace(tzinfo=None), source_as_of=NOW.replace(tzinfo=None))


class Repository:
    def __init__(self, records):
        self.records = records
        self.calls = []

    def sessions(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, sql, params):
        self.calls.append((sql, params))
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: deepcopy(self.records)))

    async def now(self, session):
        return NOW


def page(records, **kwargs):
    repository = Repository(records)
    kwargs.setdefault('include_position_legs', True)
    result = asyncio.run(performance_page(repository, 'owner-test',
        PerformanceQuery(view='rounds', environment='PAPER', account_id='paper-test', broker='IBKR', **kwargs)))
    return result, repository


def test_default_query_preserves_projection_only_response_contract():
    assert PerformanceQuery().include_position_legs is False
    item = record()
    item.pop('round_payload')
    item.pop('round_hash')
    result, _ = page([item], include_position_legs=False)
    assert 'position_legs' not in result['items'][0]
    assert result['items'][0]['quantities'] == {'short-put': -2}


def test_unfilled_rounds_do_not_consume_position_strip_pages():
    unfilled = record()
    value = __import__('json').loads(unfilled['payload'])
    value['opened_at'] = None
    unfilled.update(payload=canonical_bytes(value).decode(),payload_hash=digest(value))
    result, _ = page([unfilled, record()], executed_only=True, limit=1)
    assert len(result['items'])==1 and result['items'][0]['opened_at'] is not None
    assert result['next_cursor'] is None


@pytest.mark.parametrize('realized', [False, True])
def test_real_page_enriches_open_and_closed_rounds_from_frozen_plan(realized):
    result, repository = page([record(realized=realized)])
    item = result['items'][0]
    assert item['position_legs'] == LEGS
    assert item['quantities'] == {'short-put': 0 if realized else -2}
    assert item['net_pnl'] == ('18' if realized else None)
    assert item['fees_cash'] == '2'
    assert item['projection_current'] is True
    sql, params = repository.calls[0]
    assert len(repository.calls) == 1  # No remote reads or write-side projection work.
    assert 'b.subject=:subject' in sql
    assert "b.status<>'ARCHIVED'" not in sql
    assert params['subject'] == 'owner-test'
    assert params['environment'] == 'PAPER'
    assert params['account_id'] == 'paper-test'
    assert params['broker'] == 'IBKR'


def test_stale_projection_keeps_immutable_labels_but_remains_explicitly_unknown():
    result, _ = page([record(current=False, realized=True)])
    item = result['items'][0]
    assert item['position_legs'] == LEGS
    assert item['projection_current'] is False
    assert item['realized'] is False
    assert item['net_pnl'] is None and item['fees_cash'] is None
    assert result['summary']['summary_complete'] is False
    # Existing API retains old quantities; consumers must not label these live.
    assert 'quantities' in item


def test_enrichment_does_not_hide_source_error_or_invent_unprojected_rounds():
    failed = record()
    failed['last_error'] = 'PERFORMANCE_SOURCE_UNAVAILABLE'
    pending = record()
    pending.update(payload=None, payload_hash=None)
    result, _ = page([failed, pending])
    assert len(result['items']) == 1
    assert result['items'][0]['source_error'] == 'PERFORMANCE_SOURCE_UNAVAILABLE'
    assert result['items'][0]['position_legs'] == LEGS
    assert result['source_error_rounds'] == 1
    assert result['pending_projection_rounds'] == 1


def test_modified_frozen_plan_hash_is_rejected():
    item = record()
    item['round_hash'] = '0' * 64
    with pytest.raises(OptionDomainError) as exc:
        page([item])
    assert exc.value.code == 'LOCAL_STATE_CONFLICT'


@pytest.mark.parametrize('field', ['round_id', 'execution_target'])
def test_projection_cannot_borrow_another_round_or_accounts_contract_labels(field):
    import json
    item = record()
    value = json.loads(item['payload'])
    value[field] = 'another-round' if field == 'round_id' else {**TARGET, 'account_id': 'another-account'}
    item.update(payload=canonical_bytes(value).decode(), payload_hash=digest(value))
    with pytest.raises(OptionDomainError) as exc:
        page([item])
    assert exc.value.code == 'PERFORMANCE_SCOPE_INVALID'
