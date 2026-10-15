from datetime import datetime,timedelta,timezone
from types import SimpleNamespace as N
from zoneinfo import ZoneInfo
import pytest
from algo_trader_broker_sdk.options import OptionScope
from algo_trader_broker_sdk.options_calendar import OptionCalendar,OptionCalendarSource,OptionTradingSession
from ati_shared_sdk.common.options.canonical import digest,utc_string
from src.broker_runner.options_calendar_rules import BrokerCalendarRules,local_time


@pytest.mark.parametrize('provider',['ALPACA','IBKR','provider-v3'])
@pytest.mark.parametrize('environment',['PAPER','LIVE'])
def test_reviewed_calendar_rules_are_provider_neutral_and_never_cross_account_or_provider(provider,environment):
    now=datetime.now(timezone.utc)
    day=now.astimezone(ZoneInfo('America/New_York')).date().isoformat()
    future=(now+timedelta(days=14)).date().isoformat()
    start,end,observed=map(utc_string,(now-timedelta(days=1),now+timedelta(days=14),now))
    expires=utc_string(now+timedelta(minutes=1))
    rule=dict(schema_version='option-broker-calendar-rule/1',broker=provider,environment=environment,
        account_id='account',adapter_version='version',underlying='SPY',on_expiry=False,
        date_from=day,date_until=future,session_open='09:30',session_close='16:00',entry_cutoff='15:30',
        close_cutoff='15:45',exercise_cutoff='17:25',source_url='https://example.test/reviewed-calendar',
        checked_at=observed,valid_from=start,valid_until=end,rule_revision='test')
    rules=BrokerCalendarRules([{**rule,'rule_hash':digest(rule)}])
    scope=OptionScope('options/1.0','a'*64,'profile',1,'account',environment.lower())
    contract_id='opt_'+'b'*64
    row=OptionTradingSession(contract_id,day,True,local_time(day,'09:30'),local_time(day,'16:00'),
        None,None,None,('BROKER_ENTRY_CUTOFF_UNKNOWN','BROKER_CLOSE_CUTOFF_UNKNOWN','EXERCISE_CUTOFF_UNKNOWN'))
    native=OptionCalendar(scope,day,'America/New_York',observed,expires,'revision',
        (OptionCalendarSource(rule['source_url'],observed,start,end,'native'),),(row,))
    caps=N(scope=scope,adapter_id='any-adapter',adapter_version='version',expires_at=expires)
    query=N(account='account',environment=environment.lower(),trade_date=day)
    contracts={contract_id:N(key=N(underlying='SPY',expiry=future))}
    assert rules.has_scope(provider,'account',environment)
    assert not rules.has_scope('other','account',environment)
    assert not rules.has_scope(provider,'other',environment)
    calendar,applied=rules.apply(query,native,caps,contracts,provider_id=provider)
    assert len(applied)==1 and calendar.sessions[0].broker_entry_cutoff_at==local_time(day,'15:30')
    assert calendar.sessions[0].reason_codes==()
    foreign,applied=rules.apply(query,native,caps,contracts,provider_id='other')
    assert not applied and foreign.sessions[0].broker_entry_cutoff_at is None
