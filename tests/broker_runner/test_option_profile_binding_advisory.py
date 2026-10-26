from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.models import ExecutionTarget
from src.broker_runner.account_security import account_ref_hash
from tests.broker_runner.test_options_context_mariadb import runtime


@pytest.mark.asyncio
async def test_stale_profile_binding_uses_connected_account_without_eligibility_check():
    target = ExecutionTarget(broker='ALPACA', environment='PAPER', account_id='connected', profile_id='profile-a', expected_generation=1)
    repo = N(activate=AsyncMock(return_value=target), guard=AsyncMock())
    context, request, adapter, _, account, _ = runtime(repo, 'fixture')
    account['broker_account_ref'] = 'old-profile-account'
    adapter.option_account_identities = AsyncMock(return_value=['actual-connected-account'])
    result = await context.establish(request)
    assert result.scope.account == 'connected'
    assert (await context.guard(result.scope))[1] == 'actual-connected-account'
    proof = repo.activate.call_args.args[0]
    assert proof.native_identity_hash == account_ref_hash('options:ALPACA:PAPER', 'actual-connected-account')
