"""Unified Audit never turns current evidence into a historical failure."""
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import pytest

from src.options_service.audit_labels import audit_summary, diagnostic_details
from src.options_service.audit_queries import AuditQuery
from src.options_service.operations_views import health_view
from src.options_service.queries import ListOptions


def test_list_labels_use_strategy_and_contract_meanings_without_identity_suffix():
    summary = audit_summary(dict(basket_id='private-unhelpful-id', underlying='SPY', structure='LONG_CALL',
        expiry='2026-11-20', strikes='["500"]', rights='["CALL"]', template_pins='[]',
        event_type='round.state', status='BLOCKED', severity_rank=2, category='trading',
        reason_codes='["MARKET_DATA_UNAVAILABLE"]'))
    assert summary['basket_name'] == 'SPY · 买入看涨 · 2026-11-20 · 500C'
    assert summary['strategy_template_name'] == '买入看涨'
    assert summary['summary'] == '行情数据暂不可用'
    assert summary['status_label'] == '入场受阻' and summary['severity_label'] == '异常'
    assert 'id' not in summary['basket_name']
    assert 'reason_codes' not in summary
    assert AuditQuery().limit == 10 and AuditQuery().sort == 'severity'


def test_diagnostics_include_nested_cause_stack_and_translated_reasons():
    stack = 'Traceback (most recent call last):\n  worker.py:14 in advance\nRuntimeError: failed'
    evidence = dict(reasons=['LOCAL_OPENING_UNAVAILABLE'], local_observation=dict(
        last_error='LOCAL_OPENING_UNAVAILABLE', exception=dict(type='RuntimeError', stack_trace=stack)))
    details = diagnostic_details(('日志发生时', evidence))
    assert details['stack_available'] and details['stack_traces'] == [dict(label='日志发生时', stack=stack)]
    assert details['reasons'] == [dict(code='LOCAL_OPENING_UNAVAILABLE',label='暂时无法读取或推进开仓状态')]
    assert not diagnostic_details(('日志发生时', {'state':'OPEN'}))['stack_available']


@pytest.mark.asyncio
async def test_health_summary_never_reads_round_details_or_round_listing():
    class Repository:
        def sessions(self): return self
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def execute(self, sql, params):
            assert 'payload' not in sql and 'LIMIT' not in sql
            records = [dict(state='OPEN',n=1)] if 'SELECT r.state' in sql else []
            return N(mappings=lambda:N(all=lambda:records, first=lambda:dict(pending=0,oldest=None)))
        async def now(self, session): return datetime(2026,10,24,tzinfo=timezone.utc)
    service = N(repository=Repository(),research=None,protection=None,orders=None,proposals=None,
        guard=None,delivery=None,new_entry_enabled=False)
    with patch('src.options_service.operations_views.LocalQueries.list', new=AsyncMock(side_effect=AssertionError('round list must stay lazy'))):
        health = await health_view(service,'owner',ListOptions(),{'trading':dict(state='DISABLED')},include_rounds=False)
    assert health['rounds'] is None
    assert health['round_states'] == {'OPEN':1}
    assert health['controls']['pending_count'] == 0
    assert len(health['dependencies']) == 5
