"""Display current Account/adapter evidence without activating or authorizing it."""
import asyncio
from pydantic import Field, field_validator
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate
from ati_shared_sdk.common.options.models import ExecutionTarget
from datetime import datetime, timezone

from algo_trader_broker_sdk import dataclass_to_payload
from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.semantics import SUPPORTED_STRUCTURES, execution_status_available


async def account_capabilities(service):
    require(callable(getattr(service.guard, 'current', None)), 'EXECUTION_CONTEXT_UNAVAILABLE',
        'Current established broker context is unavailable.')
    target = await service.guard.current()
    await service.guard.guard(target)
    market = service.proposals.market if service.proposals is not None else None

    async def read(source):
        if source is None:
            return None
        return await source.capabilities(target)

    account, adapter = await asyncio.gather(read(service.account), read(market), return_exceptions=True)
    await service.guard.guard(target)
    require(await service.guard.current() == target, 'EXECUTION_TARGET_CHANGED', 'The current account changed during the read.')
    now = datetime.now(timezone.utc)
    def observation(value, *, account=False):
        if value is None or isinstance(value, Exception):
            code = value.code if isinstance(value, OptionDomainError) else 'ACCOUNT_CAPABILITIES_UNAVAILABLE' if account else 'ADAPTER_CAPABILITIES_UNAVAILABLE'
            return dict(state='UNKNOWN', error_code=code, observed_at=None, expires_at=None, evidence=None)
        evidence = value.model_dump(mode='json') if account else dataclass_to_payload(value)
        observed, expires = (evidence['snapshot_at'],evidence['valid_until']) if account else (evidence['observed_at'],evidence['expires_at'])
        current = utc_datetime(observed) <= now < utc_datetime(expires)
        return dict(state='CURRENT' if current else 'STALE', error_code=None if current else 'CAPABILITY_EXPIRED',
            observed_at=observed, expires_at=expires, evidence=evidence)

    account_state, adapter_state = observation(account, account=True), observation(adapter)
    permissions, capabilities = account_state['evidence'] or {}, adapter_state['evidence'] or {}
    account_permissions = account if account_state['evidence'] is not None else None
    from ati_shared_sdk.common.options.market_reads import select_option_feed
    selected_feed = None
    if service.proposals is not None:
        try:
            selected_feed = select_option_feed(capabilities, service.proposals.feed)
        except OptionDomainError:
            pass
    rows = []
    for shape in capabilities.get('shapes', []):
        reasons = list(permissions.get('readiness_reasons', []))
        reasons = [reason for reason in reasons if reason not in {'LIFECYCLE_SOURCE_UNVERIFIED',
            'LIFECYCLE_NOT_CERTIFIED','LIVE_DATA_ENTITLEMENT_UNOBSERVED','OPRA_ENTITLEMENT_UNOBSERVED'}]
        if account_permissions is not None and account_permissions.broker_decides_approval:
            reasons = [reason for reason in reasons if reason != 'IB_OPTION_APPROVAL_UNOBSERVED']
        if account_state['state'] != 'CURRENT' or adapter_state['state'] != 'CURRENT':
            reasons.append('CAPABILITY_EVIDENCE_UNAVAILABLE')
        if account_permissions is None or not account_permissions.permits_structure(shape['structure']):
            reasons.append('ACCOUNT_PERMISSION_DENIED')
        for field in ('trading_entitlement',):
            if field == 'trading_entitlement' and account_permissions is not None and account_permissions.trading_permission_available:
                continue
            if permissions.get(field) != 'ALLOWED':
                reasons.append(field.upper()+'_DENIED')
        if not execution_status_available(shape['capability']['status'], target) or any(not execution_status_available(capabilities.get(field,{}).get('status'), target) for field in ('discovery','quotes','calendar')):
            reasons.append('NATIVE_OPERATION_UNAVAILABLE')
        if shape['structure'] not in SUPPORTED_STRUCTURES or shape['route'] != 'NATIVE' or not shape['net_tick'] or (shape['max_legs'] > 1 and not shape['native_combo']):
            reasons.append('STRUCTURE_NOT_RELEASED')
        if selected_feed is None:
            reasons.append('DATA_FEED_UNAVAILABLE')
        rows.append(dict(structure=shape['structure'], route=shape['route'], status=shape['capability']['status'],
            max_legs=shape['max_legs'], max_ratio=shape['max_ratio'], net_tick=shape['net_tick'], native_combo=shape['native_combo'],
            capability_ready=not reasons, reason_codes=sorted(set(reasons))))
    return dict(execution_target=target.model_dump(mode='json'), as_of=utc_string(now),
        account=account_state, adapter=adapter_state, structures=rows, feed=selected_feed,
        entry_authorized=False, basis='READ_ONLY_CURRENT_CAPABILITIES')




class SaveAccountLimits(EvidenceModel):
    context: ExecutionTarget
    expected_version: int = Field(ge=0, le=2**53-2)
    max_open_risk_cash: str
    bp_limit_cash: str

    @field_validator('max_open_risk_cash', 'bp_limit_cash')
    @classmethod
    def amounts(cls, value):
        return AccountLimitsUpdate.amounts(value)
