from types import SimpleNamespace as N
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.options_identity import check_native_origins


@pytest.mark.parametrize('kind,change',[
    ('origin',dict(provider_id='other')),('origin',dict(source='other')),
    ('origin',dict(order_namespace='other')),('origin',dict(match_candidate=None)),
    ('revision',dict(provider_id='other')),('revision',dict(order_namespace='other')),
    ('revision',dict(native_execution_id='other'))])
def test_normalization_rejects_native_identity_declarations_before_publication(kind,change):
    adapter=N(manifest=lambda:N(provider_id='provider-v3'))
    target=N(broker='provider-v3')
    origin=N(provider_id='provider-v3',source='native.feed',order_namespace='orders',match_candidate='execution')
    revision=N(provider_id='provider-v3',order_namespace='orders',native_execution_id='execution')
    def observation():
        return N(session_key='orders',executions=(N(origin=origin if kind=='origin' else None,
            revision=revision if kind=='revision' else None,execution_id='execution'),),fees=())
    check_native_origins(adapter,target,observation(),'native.feed')
    for key,value in change.items():setattr(origin if kind=='origin' else revision,key,value)
    with pytest.raises(OptionDomainError):check_native_origins(adapter,target,observation(),'native.feed')
