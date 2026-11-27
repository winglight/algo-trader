"""Typed synthetic read failures only; no broker or financial commands."""
from dataclasses import replace
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from algo_trader_broker_sdk import BrokerContractError
from algo_trader_broker_sdk.options import OrderPreview
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.broker_runner.options_routes import _native_contract_failure, read_native
from tests.risk_service.test_paper_entry_provider import fixture


async def native_close():
    request, provider, guardian, _ = fixture()
    await provider.policy(request)
    opening = guardian.admission_activation.runner.preview_option_order.await_args.args[0]
    return replace(opening, legs=tuple(replace(leg, position_effect='CLOSE') for leg in opening.legs))


def failure(**changes):
    return BrokerContractError('private-account private-balance private-price private-header', details={
        'provider_id':'IBKR', 'operation':'OPTION_WHAT_IF', 'position_effect':'CLOSE',
        'broker_error_codes':[201], **changes})


@pytest.mark.asyncio
async def test_exact_native_close_201_has_safe_stable_phase_and_broker_code(monkeypatch):
    native = await native_close()
    error = failure()
    active = N(adapter_id=native.legs[0].binding.adapter_id,
        bind_option_account=lambda _:None, preview_option_order=AsyncMock(side_effect=error))
    runtime = N(current_account=AsyncMock(return_value=(active,N(broker='IBKR'))))
    app = N(state=N(option_dispatch_service=None,option_lifecycle_archive=None))
    monkeypatch.setattr('src.broker_adapters.options.state_extension',lambda _:N())
    with pytest.raises(OptionDomainError) as caught:
        await read_native(app,runtime,native,OrderPreview,'preview_option_order')
    result = caught.value.response('synthetic-correlation')
    assert result['error']['code'] == 'BROKER_CLOSE_WHAT_IF_REJECTED_201'
    assert 'phase=CLOSE_WHAT_IF' in result['error']['message']
    assert 'broker_code=201' in result['error']['message']
    assert 'private-' not in str(result)
    assert caught.value.__cause__ is error  # Original evidence is not rewritten.
    active.preview_option_order.assert_awaited_once_with(native)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [dict(provider_id='OTHER'),dict(operation='SEND_ORDER'),
    dict(position_effect='OPEN'),dict(broker_error_codes=[202]),dict(broker_error_codes=[201,202]),
    dict(broker_error_codes=['201']),dict(broker_error_codes=[]),dict(broker_error_codes=None)])
async def test_unknown_native_errors_are_not_reclassified_from_message_text(change):
    native = await native_close()
    error = failure(**change)
    result = _native_contract_failure(native,'preview_option_order',error)
    assert result.code == 'BROKER_OPTIONS_CONTRACT_INVALID'
    assert 'private-' not in result.message


@pytest.mark.asyncio
async def test_open_or_non_preview_operations_cannot_be_labeled_close_fee_rejection():
    native = await native_close()
    opening = replace(native,legs=tuple(replace(leg,position_effect='OPEN') for leg in native.legs))
    for request,method in ((opening,'preview_option_order'),(native,'submit_option_order')):
        assert _native_contract_failure(request,method,failure()).code == 'BROKER_OPTIONS_CONTRACT_INVALID'
    result = _native_contract_failure(opening,'preview_option_order',failure(position_effect='OPEN'))
    assert result.code == 'BROKER_OPEN_WHAT_IF_REJECTED_201'
    assert 'phase=OPEN_WHAT_IF' in result.message and 'private-' not in result.message
