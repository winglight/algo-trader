"""Dispatch identity comes from an attested adapter, never a provider-name table."""
import httpx
import pytest
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.dispatch_client import RunnerDispatchClient
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.guarded_dispatch import ExposureSendIntent, StockDispatchCommand, StockDispatchPayload
from ati_shared_sdk.common.options.models import ExecutionTarget


def command(adapter="custom-adapter-v3"):
    target = ExecutionTarget(broker="provider-v3", environment="PAPER", account_id="account", profile_id="profile", expected_generation=1)
    return StockDispatchCommand(expected_adapter_id=adapter, intent=ExposureSendIntent(context=target, order_id=1,
        command_id="command", reservation_id="reservation", reservation_version=1, order_payload_hash="a"*64,
        claim_hash="b"*64, account_checkpoint="c"*64, expires_at="2026-10-15T14:00:00Z"),
        stock=StockDispatchPayload(symbol="QQQ", side="BUY", quantity="1", order_type="LMT", limit_price="10", client_order_id="client"))


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_adapter", ["custom-adapter-v3", "foreign-adapter"])
async def test_authenticated_receipt_still_requires_the_authorized_adapter(receipt_adapter):
    request = command()
    def handle(http):
        return httpx.Response(200, json=dict(request_hash=request.request_hash, adapter_id=receipt_adapter,
            adapter_order_id="native-order", adapter_order_ref=None, status="Submitted", filled="0", remaining="1", avg_fill_price=None, contract={}, adapter_metadata={"schemaVersion":1,"native":{},"diagnostics":{},"extensions":{}}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://runner") as http:
        client = RunnerDispatchClient("http://runner", service_token="fixture-token", client=http)
        if receipt_adapter == request.expected_adapter_id:
            assert (await client.submit(request)).adapter_id == receipt_adapter
        else:
            with pytest.raises(OptionDomainError, match="RUNNER_DISPATCH_RESPONSE_INVALID"):
                await client.submit(request)


def test_adapter_is_bound_into_authorization_hash_and_legacy_hash_is_unchanged():
    request = command()
    changed = StockDispatchCommand.model_validate({**request.model_dump(mode="json"), "expected_adapter_id":"other"})
    assert changed.request_hash != request.request_hash
    legacy = request.model_dump(mode="json")
    legacy.pop("expected_adapter_id")
    restored = StockDispatchCommand.model_validate(legacy)
    assert restored.model_dump(mode="json") == legacy
    assert restored.request_hash == digest(legacy)


@pytest.mark.asyncio
async def test_business_dispatch_does_not_require_a_caller_selected_adapter():
    request=command(None)
    assert 'expected_adapter_id' not in request.model_dump(mode='json')
    def handle(http):
        return httpx.Response(200,json=dict(request_hash=request.request_hash,adapter_id='runner-current-source',
            adapter_order_id='native',adapter_order_ref=None,status='Submitted',filled='0',remaining='1',
            avg_fill_price=None,contract={},adapter_metadata={'schemaVersion':1,'native':{},'diagnostics':{},'extensions':{}}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle),base_url='http://runner') as http:
        result=await RunnerDispatchClient('http://runner',service_token='trusted-service',client=http).submit(request)
    assert result.adapter_id=='runner-current-source'
