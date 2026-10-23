"""Saving the original Paper draft uses broker metadata, not approval labels."""
from types import SimpleNamespace as Row
import pytest
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.options_service.preferences import single_contract_tick


def test_implemented_tick_can_build_the_paper_draft_without_certification():
    shape=Row(structure='LONG_CALL',max_legs=1,native_combo=False,
        capability=Row(status='IMPLEMENTED'),net_tick='0.01')
    caps=Row(shapes=[shape])
    assert single_contract_tick(caps,{'right':'C'},Row(environment='PAPER'))=='0.01'
    shape.net_tick=None
    with pytest.raises(OptionDomainError,match='price tick metadata'):
        single_contract_tick(caps,{'right':'C'},Row(environment='PAPER'))


@pytest.mark.parametrize('invalid,code',[('net','LEG_PRICE_TOTAL_MISMATCH'),('leg','LEG_PRICE_INVALID')])
def test_mcp_reports_prewrite_preference_refusal_without_unknown_outcome(monkeypatch,invalid,code):
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    from fastapi.testclient import TestClient
    from ati_shared_sdk.common.http_security import create_access_token
    from src.options_service.application import create_app
    from tests.options.test_workspace_estimate_proof import saved
    draft=saved();spec=draft.spec;wire=spec.model_dump(mode='json')
    body=dict(exit_profile='T09',expected_version=1,groups=spec.groups,entry_policy=wire['entry_policy'],
        order_policy=wire['order_policy'],risk_policy=wire['risk_policy'],exit_policy=wire['exit_policy'],
        price_inputs=[dict(leg_id=r.leg_id,selected_source='MANUAL',manual_price=r.entry,
            override_reason='Explicit synthetic retained reference') for r in spec.exit_policy.rule.leg_prices],
        adverse_buffer='0',total_fee_bound_cash='4')
    if invalid=='net':body['exit_policy']['initial_stop_value']='1.1'
    else:body['exit_policy']['rule']['leg_prices'][0]['stop']='3'
    @asynccontextmanager
    async def sessions():yield None
    repository=Row(sessions=sessions,basket=AsyncMock(),previous=AsyncMock(return_value=None),
        now=AsyncMock(return_value=datetime(2026,10,5,14,tzinfo=timezone.utc)),read=AsyncMock(return_value=dict(
            execution_target=spec.execution_target.model_dump(mode='json'),status='DRAFT',plan=None,
            origin=dict(selection=dict(content_hash=spec.selection_hash,legs=wire['legs'])))))
    service=Row(repository=repository,proposals=Row(save_draft=AsyncMock()))
    monkeypatch.setattr('src.options_service.analysis_context.current_analysis_target',AsyncMock(return_value=spec.execution_target))
    monkeypatch.setattr('src.options_service.analysis_context.execution_bindings',AsyncMock(return_value=(spec.bindings,None)))
    app=create_app(service,jwt_secret='isolated-test-secret',worker_enabled=False)
    token=create_access_token('owner',secret='isolated-test-secret',expire_minutes=5,roles=['admin'])
    client=TestClient(app,headers={'Authorization':'Bearer '+token})
    result=client.post('/options-api/v1/mcp',json=dict(jsonrpc='2.0',id=1,method='tools/call',
        params=dict(name='local_options_save_preferences',arguments=dict(basket_id=spec.basket_id,
            body=body,idempotency_key='synthetic-prewrite-refusal')))).json()['result']['structuredContent']
    assert not result['ok'] and result['data']['error']['code']==code
    assert result['http_status']==422
    service.proposals.save_draft.assert_not_awaited()
