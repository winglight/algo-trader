from dataclasses import replace
from types import SimpleNamespace as N
import pytest
from algo_trader_broker_sdk.options import OptionScope
from algo_trader_broker_sdk.options_events import OptionRawEvent,OptionNativeOrderIdentity
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.options_identity import identity_notice


@pytest.mark.parametrize('environment',['paper','live'])
@pytest.mark.parametrize('change',[None,'scope','provider','shape'])
def test_native_identity_notice_is_generic_scoped_and_has_no_financial_status(environment,change):
    scope=OptionScope('options/1.0','a'*64,'profile',11,'account',environment)
    event=OptionRawEvent(scope,'provider.feed',b'original bytes',None)
    notice=OptionNativeOrderIdentity(scope,'provider-v3','opaque-order','opaque-namespace','atiopt_fixture')
    if change=='scope':notice=replace(notice,scope=replace(scope,account='other'))
    if change=='provider':notice=replace(notice,provider_id='other')
    if change=='shape':notice=object()
    adapter=N(decode_option_identity=lambda _:notice,manifest=lambda:N(provider_id='provider-v3'))
    if change:
        with pytest.raises(OptionDomainError):identity_notice(adapter,N(broker='provider-v3'),event)
    else:
        batch=identity_notice(adapter,N(broker='provider-v3'),event)
        assert [fact.kind for fact in batch.facts]==['LINK']
        assert batch.facts[0].correlation.broker_order_id=='opaque-order'
        assert batch.facts[0].correlation.broker_order_session_key=='opaque-namespace'
