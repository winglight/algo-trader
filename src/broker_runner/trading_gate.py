"""Apply persisted loss protection to Runner's selected execution connection."""
import logging
from datetime import datetime, timezone

from ati_shared_sdk.common.account_risk_routing import resolve_account_risk_scope
from ati_shared_sdk.common.broker.errors import BrokerError
from ati_shared_sdk.common.options.errors import OptionDomainError

LOGGER = logging.getLogger(__name__)


def text(value):
    return value.decode() if isinstance(value, bytes) else str(value or '')


async def check_trading_gate(manager, repository, *, profile_id, adapter_id, allow_unconfigured=False):
    if manager is None:
        # A standalone Runner can have no configured shared risk service.
        # A configured manager failing to read remains a real failure below.
        return {'permitted': True, 'configured': False}
    client = await manager.get_client()
    profile = await repository.get_profile(profile_id) if repository is not None else None
    account_id = profile.current_broker_account_id if profile is not None else None
    scope = (await resolve_account_risk_scope(client, account_id) if account_id else
             text(await client.get(f'risk:global:adapter_scope:{adapter_id.lower()}')))
    if not scope:
        if allow_unconfigured:
            return {'permitted': True, 'configured': False}
        raise BrokerError('Trading protection state is unavailable.', code='risk_global_scope_unavailable')
    daily = text(await client.get(f'risk:global:halt:daily_active:{scope}')) == '1'
    if daily:
        raise BrokerError('New entries are blocked by configured loss protection.', code='risk_global_halt')
    until = text(await client.get(f'risk:global:halt:until:{scope}'))
    active_until = False
    if until:
        deadline = datetime.fromisoformat(until)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        active_until = datetime.now(timezone.utc) < deadline
    if active_until:
        raise BrokerError('New entries are blocked by configured loss protection.', code='risk_global_halt')
    return {'permitted': True}


async def check_option_trading_gate(manager, repository, *, profile_id, adapter_id):
    try:
        await check_trading_gate(manager, repository, profile_id=profile_id, adapter_id=adapter_id,
            allow_unconfigured=True)
    except Exception as exc:
        if isinstance(exc, BrokerError) and exc.code == 'risk_global_halt':
            raise OptionDomainError('ACCOUNT_HALTED', 'Configured global loss protection has halted new entries.',
                status=409) from exc
        LOGGER.warning('Could not read option global halt state: %s', type(exc).__name__)
