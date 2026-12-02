"""Small current authority reads retain exact commands and every writer fence."""
from unittest.mock import AsyncMock
import httpx
import pytest
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.close_authorization import ProtectionCloseAuthorization
from ati_shared_sdk.common.options.errors import OptionDomainError
from src.orders.options_risk_client import OptionRiskClient
from src.risk_service.routes.options_protection import close_authority_projection
from tests.orders.test_options_groups_mariadb import inputs, closing
from tests.orders.test_options_coherent_close_authority import fixture as service_fixture
from tests.risk_service.test_options_protection_validation_cache import fixture
from tests.risk_service.test_settings_backed_admission import snapshot


def source():
    _, _, details, target, now = fixture()
    spec, opening = inputs(target)
    command, permit = closing(opening, target)
    authority = ProtectionCloseAuthorization(command=command, permit=permit, guardian_instance_id='guardian')
    details = details.model_copy(update=dict(account_evidence=snapshot(target=target, now=now),
        close_authorization=authority, active_close_intent_id=command.order_group.intent_id))
    return details, target


def test_projection_omits_observational_history_but_preserves_exact_current_authority():
    original, _ = source()
    before = canonical_bytes(original.model_dump(mode='json'))
    projected = close_authority_projection(original)
    assert projected.account_evidence is None and original.account_evidence is not None
    assert projected.close_authorization == original.close_authorization
    assert projected.session == original.session and projected.spec == original.spec
    assert projected.active_close_intent_id == original.active_close_intent_id
    assert canonical_bytes(original.model_dump(mode='json')) == before
    assert len(canonical_bytes(projected.model_dump(mode='json'))) < len(before)


@pytest.mark.asyncio
@pytest.mark.parametrize('different_scope', [False, True])
async def test_authority_client_validates_response_scope_without_changing_permit(different_scope):
    original, target = source()
    client = OptionRiskClient('http://synthetic', service_token='x'*32)
    client._response = AsyncMock(return_value=close_authority_projection(original).model_dump(mode='json'))
    query = target.model_copy(update=dict(expected_generation=2)) if different_scope else target
    try:
        if different_scope:
            with pytest.raises(OptionDomainError, match='EXECUTION_TARGET_CHANGED'):
                await client.close_authority(original.session.protection_session_id, query)
        else:
            answer = await client.close_authority(original.session.protection_session_id, query)
            assert answer.close_authorization == original.close_authorization
        assert client._response.await_args.args[0].endswith('/close-authority')
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('slow,refused', [(False,False),(True,False),(True,True)])
async def test_authority_timing_uses_one_correlated_authenticated_get_without_payload_logs(monkeypatch, caplog, slow, refused):
    from hashlib import sha256
    from src.orders import options_risk_client
    original, target = source()
    identity = original.session.protection_session_id
    requests = []
    def respond(request):
        requests.append(request)
        if refused:
            return httpx.Response(409, json={'error':{'code':'WRITER_FENCED','message':'Original refusal'}})
        return httpx.Response(200, json=close_authority_projection(original).model_dump(mode='json'),
            headers={'Server-Timing':'close_authority;dur=12.5'})
    times = iter(100 + i * (.125 if slow else .01) for i in range(10))
    monkeypatch.setattr(options_risk_client, 'perf_counter', lambda: next(times))
    token = 'synthetic-private-token'
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url='http://synthetic') as http:
        client = OptionRiskClient('http://synthetic', service_token=token, client=http)
        if refused:
            with pytest.raises(OptionDomainError, match='WRITER_FENCED'):
                await client.close_authority(identity, target)
        else:
            assert (await client.close_authority(identity, target)).close_authorization == original.close_authorization
    assert len(requests) == 1 and requests[0].headers['Authorization'] == 'Bearer '+token
    messages = [r.getMessage() for r in caplog.records if 'close authority client timing' in r.getMessage()]
    assert len(messages) == int(slow)
    if slow:
        msg = messages[0]
        assert 'read='+requests[0].headers['X-Request-ID'] in msg
        assert 'session_ref='+sha256(identity.encode()).hexdigest()[:16] in msg
        assert 'transport_ms=125' in msg and 'decode_ms=125' in msg
        assert ('model_ms=0' if refused else 'model_ms=125') in msg
        assert ('server_handler_ms=-' if refused else 'server_handler_ms=12.5') in msg
        assert token not in msg and target.account_id not in msg and 'session_ref='+identity+' ' not in msg


@pytest.mark.asyncio
async def test_current_projection_uses_the_same_exact_command_and_writer_checks():
    service, command, details, permit = service_fixture()
    service.risk.close_authority = AsyncMock(return_value=details)
    assert await service._authority(command) == (details, permit, 'risk')
    service.risk.get.assert_not_awaited()
    details.session.guardian_epoch += 1
    with pytest.raises(OptionDomainError, match='WRITER_FENCED'):
        await service._authority(command)


def replacement_source():
    from datetime import datetime, timezone
    from ati_shared_sdk.common.options.canonical import digest, utc_string
    from ati_shared_sdk.common.options.protection import ProtectionOrdersEvidence, ProtectionReplacementReceipt
    original, target = source()
    spec, opening = inputs(target)
    now = datetime.now(timezone.utc)
    account = snapshot(target=target, now=now)
    previous = opening.order_group.model_copy(update=dict(status='CANCELED'))
    query = dict(context=target.model_dump(mode='json'),protection_session_id=previous.protection_session_id,
        basket_id=previous.basket_id,round_id=previous.round_id,plan_hash=previous.plan_hash)
    wire = dict(query=query,ownership=account.ownership.model_dump(mode='json'),financial_sequence=1,raw_sequence=1,
        groups=[dict(order_group=previous.model_dump(mode='json'),resource_version=1,active_close=False,progress_reasons=[])],lots=[])
    orders = ProtectionOrdersEvidence(**wire,checkpoint=digest(wire))
    body = dict(request=dict(query=query,guardian_instance_id='guardian',guardian_epoch=1,
        order_group_id=previous.order_group_id,purpose='FLATTEN'),orders=orders.model_dump(mode='json'),
        account=account.model_dump(mode='json'),terminal_groups=[dict(group_id=previous.order_group_id,
            status='CANCELED',effective_at=utc_string(now),raw_receipt_id='synthetic-native-terminal')],
        allocations=[],checked_at=utc_string(now))
    receipt = ProtectionReplacementReceipt(**body,receipt_hash=digest(body))
    authority = original.close_authorization.model_copy(update=dict(replaces_group_id=previous.order_group_id,
        reconciliation_hash=receipt.receipt_hash))
    return original.model_copy(update=dict(close_authorization=authority,replacement_receipt=receipt)), receipt


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None,'missing','changed_hash','changed_reference'])
async def test_current_permit_reference_loads_and_validates_orders_original_receipt(failure):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace as N
    from unittest.mock import patch
    from ati_shared_sdk.common.options.canonical import digest
    from src.orders.options_group_service import OptionGroupService
    original, receipt = replacement_source()
    projected = close_authority_projection(original)
    assert projected.replacement_receipt is None
    assert original.replacement_receipt is receipt
    assert projected.close_authorization.reconciliation_hash == receipt.receipt_hash
    data = receipt.model_dump(mode='json')
    if failure == 'changed_hash':data['receipt_hash'] = '0'*64
    if failure == 'changed_reference':
        projected = projected.model_copy(update=dict(close_authorization=projected.close_authorization.model_copy(
            update=dict(reconciliation_hash='0'*64))))
    @asynccontextmanager
    async def sessions():yield object()
    service = OptionGroupService(N(sessions=sessions),guard=None,risk=None)
    with patch('src.orders.options_group_service.row',AsyncMock(return_value=None if failure=='missing' else dict(payload=canonical_bytes(data).decode()))) as read:
        if failure:
            with pytest.raises((OptionDomainError, ValueError)):
                await service._closing_replacement(projected.close_authorization.command.order_group,projected)
        else:
            assert await service._closing_replacement(projected.close_authorization.command.order_group,projected) == receipt
        assert read.await_args.args[2]['hash'] == projected.close_authorization.reconciliation_hash
