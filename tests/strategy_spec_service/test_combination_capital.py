import json
from decimal import Decimal
import pytest
from src.strategy_spec_service.combination_capital import capital_carry


def day(date, pnl, revision=1, state='COMPLETE', reason=None, digest='engine'):
    return dict(session_date=date, net_pnl=pnl, active_revision=revision, state=state, reason=reason,
                input_hash=f'test-input-{date}-{revision}', evidence_json=json.dumps({'engineDigest':digest}))


def test_capital_carries_net_results_instead_of_allocating_fresh_cash_per_stock_or_day():
    value = capital_carry([day('2026-10-20','-48.12'),day('2026-10-21','90.50')], '100000', 'engine')
    assert Decimal(value['openingCash']) == Decimal('100042.38')
    assert [item['revision'] for item in value['dependencies']] == [1,1]


@pytest.mark.parametrize('prior', [day('2026-10-20',None,state='WAITING_DATA'),
    day('2026-10-20','25',state='QUEUED'),day('2026-10-20','25',digest='old-engine')])
def test_unknown_or_obsolete_predecessor_cannot_be_imputed_as_zero(prior):
    with pytest.raises(ValueError,match='PREVIOUS_DAY_PENDING'):
        capital_carry([prior],100000,'engine')


def test_excluded_archive_dates_are_explicit_in_funding_scope():
    prior = day('2026-10-19',None,state='FAILED',reason='REPORT_SCREENER_REVISION_CHANGED')
    value = capital_carry([prior,day('2026-10-20','-10')],100000,'engine')
    assert value['openingCash'] == '99990'
    assert value['excludedDates'] == [{'date':'2026-10-19','reason':'REPORT_SCREENER_REVISION_CHANGED'}]
    assert len(value['dependencies']) == 1
