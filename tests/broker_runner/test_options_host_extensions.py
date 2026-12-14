from types import SimpleNamespace as N
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_adapters.options import state_extension
from src.broker_adapters.options.base import OptionHostExtension
from unittest.mock import AsyncMock


@pytest.mark.asyncio
async def test_new_provider_normalized_facts_do_not_run_another_native_parser():
    adapter=N(adapter_id='provider-v3',manifest=lambda:N(provider_id='provider-v3'))
    extension=state_extension(adapter)
    original=object()
    assert await extension.process_source(None,None,dict(source='opaque.source')) is None
    assert await extension.financial_facts(None,None,original) is original
    assert extension.read_kwargs(None,None,'option_account_state',None)=={}
    with pytest.raises(OptionDomainError,match='FLEX_BROKER_INVALID'):
        extension.statement_store(None,None)


@pytest.mark.parametrize('adapter_id,provider',[('ibkr_paper','IBKR'),('alpaca_paper','ALPACA')])
def test_host_extension_must_match_verified_adapter_provider(adapter_id,provider):
    assert state_extension(N(adapter_id=adapter_id,manifest=lambda:N(provider_id=provider))).provider_id==provider
    with pytest.raises(OptionDomainError,match='EXECUTION_TARGET_CHANGED'):
        state_extension(N(adapter_id=adapter_id,manifest=lambda:N(provider_id='other')))


def test_installed_adapter_can_supply_its_own_host_extension_without_core_provider_mapping():
    class Custom(OptionHostExtension):
        provider_id='provider-v3'
    extension=Custom()
    adapter=N(adapter_id='unlisted-adapter',manifest=lambda:N(provider_id='provider-v3'),
              create_option_host_extension=lambda:extension)
    assert state_extension(adapter) is extension


@pytest.mark.parametrize('cancel',[False,True])
def test_native_preparation_parser_attests_original_payload_and_generic_authority_references(cancel):
    from src.broker_adapters.options.ibkr.extension import IBOptionHostExtension
    from ati_shared_sdk.common.options.canonical import canonical_bytes,digest
    wire=dict(source='IB_OPTION_CANCEL_PREPARATION_V1' if cancel else 'IB_OPTION_PREPARATION_V1',
        command_id='command',request_fingerprint='a'*64,order_ref='client',parent_order_ref='parent',original_fingerprint='b'*64)
    proof=IBOptionHostExtension().preparation(canonical_bytes(wire),cancel=cancel)
    assert proof.provider_id=='IBKR' and proof.payload_hash==digest(wire) and proof.command_id=='command'
    assert proof.request_fingerprint=='a'*64 and proof.client_order_ref=='client'
    assert proof.parent_order_ref=='parent' and proof.original_fingerprint=='b'*64


@pytest.mark.parametrize('wire',[{},dict(source='other'),dict(source='IB_OPTION_CANCEL_PREPARATION_V1')])
def test_invalid_native_preparation_does_not_reach_transport(monkeypatch,wire):
    from src.broker_adapters.options.ibkr import extension as native
    from ati_shared_sdk.common.options.canonical import canonical_bytes
    def forbidden(*a,**k):raise AssertionError('Invalid preparation reached transport')
    monkeypatch.setattr(native,'NativePreparationProof',forbidden)
    with pytest.raises(OptionDomainError):native.IBOptionHostExtension().preparation(canonical_bytes(wire))


@pytest.mark.asyncio
async def test_options_reconciliation_and_statement_upload_routes_are_absent():
    import httpx
    from fastapi import FastAPI
    from src.account.routes.options import router as account_router
    from src.broker_runner.options_routes import router as runner_router

    app=FastAPI()
    app.include_router(account_router)
    app.include_router(runner_router)
    paths = {route.path for route in app.routes}
    assert not any(path.endswith('/lifecycle/flex/import') for path in paths)
    assert not any('/reconciliations/' in path for path in paths)
    assert '/broker/options/v1/lifecycle/flex/coverage' in paths
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as http:
        assert (await http.post('/broker/options/v1/lifecycle/flex/import', json={})).status_code == 404
        assert (await http.post('/internal/options/v1/accounts/fixture/lifecycle/flex/import', json={})).status_code == 404
        assert (await http.get('/internal/options/v1/accounts/fixture/reconciliations/checkpoint')).status_code == 404
