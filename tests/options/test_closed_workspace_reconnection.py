from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.options_service.workspace_views import load_workspace


@pytest.mark.asyncio
@pytest.mark.parametrize('state,expected_guards', [('CLOSED', 0), ('OPEN', 2)])
async def test_completed_same_plan_reads_retained_facts_after_reconnection(state, expected_guards):
    target = SimpleNamespace(broker='IBKR', environment='PAPER', account_id='paper', profile_id='paper', expected_generation=11)
    spec = SimpleNamespace(execution_target=target)
    entry = SimpleNamespace(spec=spec, context=target)
    current = dict(round_id='round', state=state, resource_version=7, entry_request={}, preparation={"prepared": True})
    prepared = SimpleNamespace(protection=SimpleNamespace(session=SimpleNamespace(protection_session_id='protection')))
    checked = SimpleNamespace(check=lambda request: prepared)
    details = SimpleNamespace(spec=spec, session=SimpleNamespace(round_id='round', protection_session_id='protection', execution_target=target))
    service = SimpleNamespace(
        repository=SimpleNamespace(workspace_round=AsyncMock(return_value=current)),
        guard=SimpleNamespace(guard=AsyncMock()),
        protection=SimpleNamespace(get=AsyncMock(return_value=details)))
    evidence = object()
    with patch('src.options_service.workspace_views.OptionEntryRequest.model_validate', return_value=entry), \
         patch('src.options_service.workspace_views.round_preparation_session', return_value=prepared.protection.session), \
         patch('src.options_service.workspace_views.round_orders_evidence', AsyncMock(return_value=(current, entry, evidence))):
        result = await load_workspace(service, 'basket', 'owner', 'plan', spec)
    assert result['evidence'] is evidence
    assert result['protection'] is details
    assert service.guard.guard.await_count == expected_guards
    service.protection.get.assert_awaited_once_with('protection', target)
