"""Display current Account/adapter evidence without activating or authorizing it."""
import asyncio
from typing import Literal
from pydantic import Field, field_validator
from ati_shared_sdk.common.options.account_evidence import EvidenceModel
from ati_shared_sdk.common.options.account_limits import AccountLimitsUpdate
from ati_shared_sdk.common.options.models import ExecutionTarget
from datetime import datetime, timezone

from algo_trader_broker_sdk import dataclass_to_payload
from ati_shared_sdk.common.options.canonical import utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.semantics import SUPPORTED_STRUCTURES, execution_status_available


async def account_snapshot(service, *, refresh=False):
    """Observe the current account; never activate, reconcile or grant entry."""
    require(type(refresh) is bool, 'ACCOUNT_REQUEST_INVALID', 'Refresh must be an explicit boolean.')
    target = await service.guard.current()
    await service.guard.guard(target)
    snapshot = await service.account.snapshot(target, refresh=refresh)
    await service.guard.guard(target)
    require(await service.guard.current() == target and snapshot.observation.execution_target == target,
        'EXECUTION_TARGET_CHANGED', 'Current account changed during the observation.')
    return dict(execution_target=target.model_dump(mode='json'), snapshot=snapshot.model_dump(mode='json'),
        refresh_requested=refresh, execution_authority=False, basis='NATIVE_ACCOUNT_OBSERVATION')


async def account_capabilities(service, *, include_permissions=True):
    require(callable(getattr(service.guard, 'current', None)), 'EXECUTION_CONTEXT_UNAVAILABLE',
        'Current established broker context is unavailable.')
    target = await service.guard.current()
    await service.guard.guard(target)
    market = service.proposals.market if service.proposals is not None else None

    async def read(source):
        if source is None:
            return None
        return await source.capabilities(target)

    account, adapter = await asyncio.gather(read(service.account if include_permissions else None), read(market), return_exceptions=True)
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
    if not include_permissions:
        account_state.update(state='NOT_REQUESTED', error_code=None)
    capabilities = adapter_state['evidence'] or {}
    from ati_shared_sdk.common.options.market_reads import select_option_feed
    selected_feed = None
    if service.proposals is not None:
        try:
            selected_feed = select_option_feed(capabilities, service.proposals.feed)
        except OptionDomainError:
            pass
    rows = []
    for shape in capabilities.get('shapes', []):
        # Preserve account observations for display; only route metadata is
        # used here. Broker approval is decided by native order submission.
        reasons = []
        if adapter_state['state'] != 'CURRENT':
            reasons.append('CAPABILITY_EVIDENCE_UNAVAILABLE')
        if not execution_status_available(shape['capability']['status'], target) or any(not execution_status_available(capabilities.get(field,{}).get('status'), target) for field in ('discovery','quotes','calendar')):
            reasons.append('NATIVE_OPERATION_UNAVAILABLE')
        if shape['structure'] not in SUPPORTED_STRUCTURES or shape['route'] != 'NATIVE' or not shape['net_tick'] or (shape['max_legs'] > 1 and not shape['native_combo']):
            reasons.append('STRUCTURE_NOT_RELEASED')
        if selected_feed is None:
            reasons.append('DATA_FEED_UNAVAILABLE')
        rows.append(dict(structure=shape['structure'], route=shape['route'], status=shape['capability']['status'],
            max_legs=shape['max_legs'], max_ratio=shape['max_ratio'], net_tick=shape['net_tick'], native_combo=shape['native_combo'],
            capability_ready=not reasons, capability_scope='ADAPTER_ONLY',
            funding_model_state='NOT_EVALUATED', start_eligibility='NOT_EVALUATED',
            reason_codes=sorted(set(reasons))))
    return dict(execution_target=target.model_dump(mode='json'), as_of=utc_string(now),
        account=account_state, adapter=adapter_state, structures=rows, feed=selected_feed,
        entry_authorized=False, basis='READ_ONLY_CURRENT_CAPABILITIES',
        capability_scope='ADAPTER_ONLY', funding_model_state='NOT_EVALUATED',
        start_eligibility='NOT_EVALUATED',
        unverified=['FUNDING_MODEL_SCOPE', 'RISK_PLAN_REVIEW', 'ENTRY_AUTHORIZATION', 'BROKER_ACCEPTANCE'])




class SaveAccountLimits(EvidenceModel):
    context: ExecutionTarget
    expected_version: int = Field(ge=0, le=2**53-2)
    max_open_risk_cash: str
    bp_limit_cash: str

    @field_validator('max_open_risk_cash', 'bp_limit_cash')
    @classmethod
    def amounts(cls, value):
        return AccountLimitsUpdate.amounts(value)


class AccountContextCommand(EvidenceModel):
    context: ExecutionTarget


class ActivateAccount(AccountContextCommand):
    paper_phase: Literal['S19_CASH_SECURED_PUT'] | None = None

