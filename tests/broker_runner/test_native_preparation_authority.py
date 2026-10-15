"""Opaque native payloads still need the exact independently authorized command."""
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace as N
import pytest
from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionExecutionRequest,option_from_payload
from algo_trader_broker_sdk.submission_gate import order_fingerprint
from ati_shared_sdk.common.options.canonical import canonical_bytes,digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_adapters.options.base import NativePreparationProof
from src.broker_runner.option_dispatch import OptionDispatchRepository
from tests.broker_sdk.test_options_contract import request_payload


@pytest.mark.asyncio
@pytest.mark.parametrize('change',[None,'provider_id','payload_hash','command_id','request_fingerprint','client_order_ref'])
async def test_provider_neutral_preparation_preserves_all_authority_checks(request_payload,change):
    native=option_from_payload(OptionExecutionRequest,request_payload)
    target=ExecutionTarget(broker='provider-v3',environment='PAPER',account_id=native.account,
        profile_id=native.profile_id,expected_generation=native.expected_generation)
    command=N(order_group=N(execution_target=target,order_group_id='group'),payload_hash='f'*64)
    wire=dict(format='opaque-provider/v3',native_ids=['opaque-A','opaque-B'])
    payload=canonical_bytes(wire)
    proof=NativePreparationProof('provider-v3',digest(wire),native.command_id,order_fingerprint(native),native.client_order_id)
    if change:proof=replace(proof,**{change:'changed'})
    calls=[]
    class Session:
        async def execute(self,sql,params):
            calls.append((sql,params))
            record=dict(phase='SENDING',command_hash=command.payload_hash,native_payload=canonical_bytes(dataclass_to_payload(native)).decode(),prepared_native_payload=None)
            return N(mappings=lambda:N(first=lambda:record))
    @asynccontextmanager
    async def sessions():
        assert change is None,'Invalid proof entered the financial transaction'
        yield Session()
    repo=OptionDispatchRepository(sessions)
    if change:
        with pytest.raises(OptionDomainError,match='NATIVE_PREPARATION_INVALID'):
            await repo.retain_native(command,native,payload,proof=proof)
        assert not calls
    else:
        await repo.retain_native(command,native,payload,proof=proof)
        assert len(calls)==2 and calls[-1][1]['hash']==digest(wire)
        assert calls[-1][1]['payload']==payload.decode()
