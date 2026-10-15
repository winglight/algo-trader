"""A historical Account schema must not stop discovery of other accounts."""
from contextlib import asynccontextmanager
from types import SimpleNamespace as N
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.options.canonical import digest,canonical_bytes
from ati_shared_sdk.common.options.account_evidence import account_key
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.risk_service.options_protection import OptionProtectionRepository


@pytest.mark.asyncio
async def test_discovery_checks_retained_identity_without_reauthorizing_legacy_account_evidence():
    targets=[ExecutionTarget(broker='IBKR',environment='PAPER',account_id='old',profile_id='old',expected_generation=1),
             ExecutionTarget(broker='ALPACA',environment='PAPER',account_id='current',profile_id='current',expected_generation=6)]
    rows=[]
    for i,target in enumerate(targets):
        data=dict(session=dict(protection_session_id='session-'+str(i),execution_target=target.model_dump(mode='json')),
                  account_evidence={'legacy':'not valid under the current Account schema'})
        rows.append(dict(account_key=account_key(target),session_id='session-'+str(i),payload=canonical_bytes(data).decode(),payload_hash=digest(data)))
    session=N(execute=AsyncMock(return_value=N(mappings=lambda:N(all=lambda:rows))))
    @asynccontextmanager
    async def sessions():yield session
    repo=OptionProtectionRepository(N(sessions=sessions))
    repo._read=AsyncMock(side_effect=AssertionError('Discovery cannot use old proof as current authority'))
    assert await repo.recovery_targets()==[(account_key(t),t) for t in targets]
    repo._read.assert_not_called()
    rows[0]['payload_hash']='0'*64
    with pytest.raises(OptionDomainError,match='PROTECTION_STATE_CONFLICT'):
        await repo.recovery_targets()
