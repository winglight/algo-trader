from copy import deepcopy
from types import SimpleNamespace as N
from unittest.mock import AsyncMock,patch
import pytest
from pydantic import ValidationError
from src.options_service.execution_issues import describe,observations,RecordIssueRetest
from tests.options.test_execution_funnel import result


def test_observations_separate_historical_faults_waits_cleanup_and_decisions():
    page=result();r=page['items'][-1]['rounds'][0]
    r['reason_codes']=['GREEKS_MISSING','PROTECTION_INPUTS_REQUIRED','PROTECTION_CLOSED','CROSS_BASKET_OPPOSITE_EXPOSURE']
    page['items'][-1]['rounds'].append(deepcopy(r))
    entries={x['code']:x for x in observations(page)}
    assert entries['GREEKS_MISSING']['kind']=='FAULT'
    assert entries['PROTECTION_INPUTS_REQUIRED']['kind']=='WAIT'
    assert entries['PROTECTION_CLOSED']['kind']=='CLEANUP'
    assert entries['CROSS_BASKET_OPPOSITE_EXPOSURE']['kind']=='DECISION'
    assert entries['GREEKS_MISSING']['combinations']==1
    assert entries['GREEKS_MISSING']['unfilled_combinations']==0,'An eventual fill cannot become a final no-fill cause.'
    assert entries['GREEKS_MISSING']['history_status']=='HISTORICAL'
    assert all(not e['root_cause_proven'] for e in entries.values())
    r['state']='RECOVERING'
    assert next(x for x in observations(page) if x['code']=='GREEKS_MISSING')['active_round_count']==1


@pytest.mark.parametrize('code', ['CANCEL_NATIVE_ORDER_UNRESOLVED','PROTECTION_CLOSED','ENTRY_QUOTE_INVALID','EXIT_BLOCKED_PRICE','ORDERS_CONTROL_TRANSPORT_UNAVAILABLE','OWNERSHIP_CHECKPOINT_CHANGED','MARKET_DATA_UNAVAILABLE','RECOVERY_RECONCILIATION_REQUIRED','BROKER_OPTIONS_TRANSPORT_UNAVAILABLE','OWNERSHIP_INCOMPLETE','QUOTE_LEG_SKEW','UNRESOLVED_ORDERS','MARKET_DATA_CONNECTION_LIMIT','OPTION_STREAM_OWNER_INVALID','PROTECTION_TRANSPORT_UNAVAILABLE','OPTION_MARKET_TRANSPORT_UNAVAILABLE'])
def test_missing_chinese_descriptions_are_specific_and_not_fallbacks(code):
    value=describe(code)
    assert value['kind']!='UNKNOWN' and '尚未识别' not in value['title']
    assert value['title']!=code


def test_retest_request_cannot_supply_a_pass_regression_or_live_override():
    for field,value in [('verification_status','PAPER_RECOVERY_PASSED'),('regression_passed',True),('environment','LIVE')]:
        with pytest.raises(ValidationError):RecordIssueRetest(issue_id='greeks',round_id='r',note='Observe exact native outcome',**{field:value})


@pytest.mark.parametrize(('code', 'detail'), [
    ('UNOWNED_ORDERS', '归属'),
    ('NATIVE_OPEN_ORDER_ASSET_UNRESOLVED', '组合腿类型'),
    ('ACCOUNT_BLOCKING_REASONS_OMITTED', '服务诊断'),
])
def test_account_rejection_preserves_the_specific_order_diagnostic(code, detail):
    from src.options_service.audit_labels import reason_label
    value = describe(code)
    assert value['kind'] == 'FAULT'
    assert value['issue_id'] == 'state-recovery'
    assert reason_label(code) != '运行存在需检查的问题'
    assert detail in value['title']
