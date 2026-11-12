from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import pytest

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.errors import BrokerConnectionError, BrokerContractError, BrokerCapabilityError
from algo_trader_broker_sdk.options import BrokerOptionBinding, OptionContractKey
from ati_shared_sdk.common.options.canonical import utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.option_dispatch import GuardedOptionDispatch
from src.broker_runner.options_context import RunnerOptionContext
from tests.orders.test_options_groups_mariadb import inputs, closing


@pytest.mark.asyncio
async def test_option_dispatch_maps_pre_send_connection_errors_to_options_envelope():
    from src.broker_runner.option_dispatch_routes import dispatch

    target = ExecutionTarget(account_id='fixture', broker='ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    _, opening = inputs(target)
    command, _ = closing(opening, target)
    service = N(submit=AsyncMock(side_effect=BrokerConnectionError(
        'Connection failed', details={'resource_kind': 'ACCOUNT', 'error_type': 'ConnectError'})))
    request = N(app=N(state=N(options_service_auth=N(authenticate=Mock()), option_dispatch_service=service)),
                headers={}, query_params={}, body=AsyncMock(return_value=command.model_dump_json().encode()))
    with pytest.raises(OptionDomainError, match='BROKER_CONNECTION_UNAVAILABLE') as error:
        await dispatch(request, False)
    assert error.value.status == 503
    assert 'resource_kind=ACCOUNT' in error.value.message
    service.submit.assert_awaited_once_with(command)


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['OPEN', 'CLOSE'])
@pytest.mark.parametrize('failure', [None, 'denied', 'changed_contract', 'early_check', 'late_cancel'])
async def test_preparation_has_no_authority_and_final_native_boundary_still_checks_every_command(action, failure):
    target = ExecutionTarget(account_id='fixture', broker='ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    spec, command = inputs(target)
    if action == 'CLOSE':
        command, _ = closing(command, target)
    scope = RunnerOptionContext.scope(target)
    expiry = utc_string(datetime.now(timezone.utc) + timedelta(minutes=1))
    from ati_shared_sdk.common.options.residual import execution_structure
    shape = N(structure=execution_structure(spec.legs, closing=action != 'OPEN'), route='NATIVE',
              capability=N(status='IMPLEMENTED'), net_tick='0.01', native_combo=True)
    caps = N(scope=scope, observed_at=utc_string(datetime.now(timezone.utc)), expires_at=expiry,
             shapes=[shape], feeds=['INDICATIVE'], quotes=N(status='IMPLEMENTED'), revision='cap')
    resolved = {}
    for frozen, leg in zip(command.bindings, spec.legs):
        binding = BrokerOptionBinding(adapter_id='alpaca_paper', adapter_version='fixture', environment='paper',
            account_scope=target.account_id, canonical_id=frozen.contract_id, broker_contract_id=frozen.provider_contract_id,
            local_symbol=frozen.local_symbol, exchange=frozen.exchange, qualified_at=frozen.qualified_at,
            metadata_version='fixture')
        resolved[frozen.provider_contract_id] = N(status='EXACT', canonical_id=frozen.contract_id, binding=binding,
            contract=N(key=OptionContractKey(**leg.contract.model_dump(exclude={'contract_id'}))))
    async def resolve(target, adapter, native, symbol):
        orders.authorize_option.assert_not_awaited()
        return resolved[native]
    approval = N(spec=spec, market=N(feed='INDICATIVE', capability_revision='cap'), check=Mock())
    if failure == 'late_cancel':
        approval.check.side_effect = [None, OptionDomainError('CANCEL_PENDING', 'cancel before native send')]
    if failure == 'changed_contract':
        changed = spec.legs[0].model_copy(update={'contract': spec.legs[0].contract.model_copy(update={'strike': '599'})})
        approval.spec = spec.model_copy(update={'legs': [changed, *spec.legs[1:]]})
    orders = N(authorize_option=AsyncMock(return_value=approval))
    if failure == 'denied':
        orders.authorize_option.side_effect = OptionDomainError('WRITER_FENCED', 'late writer change')
    repository = N(receipt=AsyncMock(return_value=None), begin=AsyncMock(), finish=AsyncMock())
    active = N(adapter_id='alpaca_paper', bind_option_account=Mock(), option_capabilities=AsyncMock(return_value=caps))
    sent = []
    acknowledgement = N(status='NEW')
    async def guarded(scope, native, *, authorize, check_authority, **kwargs):
        if failure == 'early_check':
            check_authority()
        await authorize()
        check_authority()
        sent.append(native)
        return acknowledgement
    context = N(current_account=AsyncMock(return_value=(active, object())),
        normalizer=N(_resolve=AsyncMock(side_effect=resolve)), guarded_option_order=guarded)
    receipt = N(check=Mock())
    service = GuardedOptionDispatch(repository, context, orders=orders)
    with patch('src.broker_runner.option_dispatch.dataclass_to_payload', side_effect=lambda value:
               {} if value is acknowledgement else dataclass_to_payload(value)), \
         patch('src.broker_runner.option_dispatch.OptionDispatchReceipt', return_value=receipt):
        if failure:
            expected = {'denied': 'WRITER_FENCED', 'changed_contract': 'CONTRACT_BINDING_CHANGED',
                        'early_check': 'DISPATCH_AUTHORITY_UNAVAILABLE', 'late_cancel': 'OPTION_DISPATCH_UNKNOWN'}[failure]
            with pytest.raises(OptionDomainError, match=expected):
                await service.submit(command)
            assert not sent
            if failure == 'late_cancel':
                repository.begin.assert_awaited_once()
                repository.finish.assert_awaited_once_with(command)
            else:
                repository.begin.assert_not_awaited()
        else:
            # The native acknowledgement is a synthetic fixture, never broker evidence.
            assert await service.submit(command) is receipt
            assert len(sent) == 1
            assert [leg.position_effect for leg in sent[0].legs] == [action, action]
            orders.authorize_option.assert_awaited_once_with(command)
            repository.begin.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('native,code,status', [
    (BrokerContractError('Exact binding rejected'), 'BROKER_OPTIONS_CONTRACT_INVALID', 502),
    (BrokerCapabilityError('Native route unavailable'), 'unsupported_broker_capability', 409),
])
async def test_dispatch_native_refusals_preserve_typed_envelope_and_do_not_retry(native, code, status):
    from src.broker_runner.option_dispatch_routes import dispatch
    target = ExecutionTarget(account_id='fixture', broker='ALPACA', environment='PAPER',
                             profile_id='fixture', expected_generation=1)
    _, command = inputs(target)
    service = N(submit=AsyncMock(side_effect=native))
    request = N(app=N(state=N(options_service_auth=N(authenticate=Mock()), option_dispatch_service=service)),
                headers={}, query_params={}, body=AsyncMock(return_value=command.model_dump_json().encode()))
    with pytest.raises(OptionDomainError) as error:
        await dispatch(request, False)
    assert (error.value.code, error.value.status, error.value.message) == (code, status, str(native))
    service.submit.assert_awaited_once_with(command)
