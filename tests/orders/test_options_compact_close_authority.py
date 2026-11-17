"""Small current authority reads retain exact commands and every writer fence."""
from unittest.mock import AsyncMock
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
async def test_current_projection_uses_the_same_exact_command_and_writer_checks():
    service, command, details, permit = service_fixture()
    service.risk.close_authority = AsyncMock(return_value=details)
    assert await service._authority(command) == (details, permit, 'risk')
    service.risk.get.assert_not_awaited()
    details.session.guardian_epoch += 1
    with pytest.raises(OptionDomainError, match='WRITER_FENCED'):
        await service._authority(command)
