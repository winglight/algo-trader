from datetime import date
from copy import deepcopy
import pytest
from src.options_service.funnel_review import period_bounds,aggregate_period,add_decision_review,FunnelPeriodQuery
from tests.options.test_execution_funnel import result


def test_periods_use_calendar_boundaries_including_leap_year_and_monday_week():
    assert period_bounds(date(2026,10,22),'WEEK')==(date(2026,10,19),date(2026,10,25))
    assert period_bounds(date(2024,2,29),'MONTH')==(date(2024,2,1),date(2024,2,29))
    assert period_bounds(date(2026,10,22),'YEAR')==(date(2026,1,1),date(2026,12,31))


def test_period_deduplicates_same_selection_and_actual_round_and_keeps_unknown_costs():
    first=result();second=deepcopy(first);second['trade_date']='2026-10-23'
    q=FunnelPeriodQuery(trade_date='2026-10-22',period='MONTH',environment='PAPER')
    page=aggregate_period([first,second],q,date(2026,10,1),date(2026,10,31))
    assert len(page['items'])==5 and page['categories'][0]['net_pnl']=='-2'
    assert len(page['items'][-1]['pnl'])==1
    add_decision_review(page)
    stages={s['stage']:s for s in page['decision_stages']}
    assert stages['generated']['templates']==5 and stages['confirmed']['templates']==3
    assert stages['opened']['templates']==1
    assert '未知' in page['program_review']['stage_reviews'][0]['limitation']
    assert not page['execution_authority']
    assert all('conversion' not in s for s in page['decision_stages'])
