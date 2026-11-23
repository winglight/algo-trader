"""Conditional-only guard for the existing ordinary futures writer.

No HTTP route or startup registration. Until the selected adapter explicitly
implements the guarded Paper IOC contract, obtaining a binding is unavailable.
The scope is acquired on arm, never reconstructed for a pending command.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from threading import Lock

from algo_trader_broker_sdk import FutureOrderRequest
from algo_trader_broker_sdk.submission_gate import order_fingerprint
from ati_shared_sdk.common.options.errors import require

NATIVE_CAPABILITY = 1
MAX_PRE_SEND_AGE = timedelta(seconds=5)


def _positive(value):
    if isinstance(value, bool):
        return False
    try:
        value = Decimal(str(value))
        return value.is_finite() and value > 0
    except (InvalidOperation, ValueError, TypeError):
        return False


def _value(value):
    return getattr(value, "value", value)


def _supports(adapter):
    return (
        adapter.manifest().environment == "PAPER"
        and type(getattr(adapter, "conditional_future_ioc_version", None)) is int
        and adapter.conditional_future_ioc_version == NATIVE_CAPABILITY
        and type(getattr(adapter, "submission_gate_version", None)) is int
        and adapter.submission_gate_version == 1
        and callable(getattr(adapter, "place_conditional_future_order_guarded", None))
    )


@dataclass(frozen=True)
class EntryBinding:
    scope: object
    plan_expires_at: datetime


async def bind_on_arm(authority, plan_expires_at, *, clock):
    """Require native registry + observed Paper account for this specific arm."""
    require(authority is not None, "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE",
            "Runner account authority is required.")
    require(isinstance(plan_expires_at, datetime) and plan_expires_at.tzinfo is not None
            and clock() < plan_expires_at, "COPILOT_CONDITIONAL_EXPIRED",
            "The conditional plan window has expired.")
    scope = await authority.current_target()
    adapter, account = await authority.guard(scope)
    require(scope.environment == "PAPER" and account == scope.native_account and _supports(adapter),
            "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE", "A guarded native Paper IOC adapter is required.")
    require(clock() < plan_expires_at, "COPILOT_CONDITIONAL_EXPIRED",
            "The conditional plan window expired during account observation.")
    return EntryBinding(scope, plan_expires_at)


@dataclass(frozen=True)
class ReleaseBinding:
    account: EntryBinding
    started_at: datetime
    expires_at: datetime
    fingerprint: str
    _one_attempt: object = field(default_factory=Lock, init=False, repr=False, compare=False)


def bind_release(account, request, *, risk_checked_at, quote_checked_at, clock):
    """Bind freshness + complete immutable order after existing Risk approval."""
    scope = account.scope
    require(type(request) is FutureOrderRequest
            and _value(request.position_effect) == "OPEN"
            and _value(request.order_type) == "LMT" and request.tif == "IOC"
            and request.account == scope.native_account and _positive(request.limit_price)
            and type(request.contract_id) is int and request.contract_id > 0
            and isinstance(request.local_symbol, str) and bool(request.local_symbol.strip())
            and request.adapter_order_id is None and request.stop_price is None
            and isinstance(request.client_order_id, str) and bool(request.client_order_id.strip())
            and _positive(request.quantity) and Decimal(str(request.quantity)) % 1 == 0,
            "COPILOT_CONDITIONAL_ENTRY_INVALID",
            "Only a new, account-bound futures IOC limit with exact contract and stable ID is permitted.")
    now = clock()
    require(all(isinstance(stamp, datetime) and stamp.tzinfo is not None and stamp <= now
                for stamp in (risk_checked_at, quote_checked_at)),
            "COPILOT_CONDITIONAL_STALE", "The quote and Risk evidence must be current.")
    deadline = min(account.plan_expires_at, risk_checked_at + MAX_PRE_SEND_AGE,
                   quote_checked_at + MAX_PRE_SEND_AGE)
    require(now < deadline, "COPILOT_CONDITIONAL_EXPIRED",
            "The conditional send deadline has already elapsed.")
    return ReleaseBinding(account, now, deadline, order_fingerprint(request))


async def send_guarded(authority, binding, request, *, authorize, clock, before_native_send=None):
    """Compose with the existing ordinary writer, not a new submission path.

    The caller must already hold the ordinary writer lock and retain the same
    pre-send protection journal. No retries follow native send/unknown.
    """
    require(binding._one_attempt.acquire(blocking=False), "COPILOT_CONDITIONAL_ALREADY_ATTEMPTED",
            "Conditional release cannot be repeated, even after an unknown outcome.")
    scope = binding.account.scope

    def current():
        require(binding.started_at <= clock() < binding.expires_at,
                "COPILOT_CONDITIONAL_EXPIRED", "The conditional send deadline elapsed.")
        require(scope.environment == "PAPER" and order_fingerprint(request) == binding.fingerprint,
                "COPILOT_CONDITIONAL_ENTRY_CHANGED", "The frozen conditional order changed.")
        authority.current(scope)

    async def validated_scope():
        current()
        adapter, account = await authority.guard(scope)
        require(account == scope.native_account and _supports(adapter),
                "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE", "The same native Paper IOC capability is required.")
        current()

    async def reauthorize():
        await validated_scope()
        require(await authorize() is None, "COPILOT_CONDITIONAL_ENTRY_CHANGED",
                "Existing ordinary risk authorization did not complete.")
        await validated_scope()

    def consume():
        current()  # Synchronous native final-side-effect check.
        if before_native_send is not None:
            before_native_send()

    await validated_scope()
    return await authority.guarded_future_order(
        scope, request, authorize=reauthorize, before_native_send=consume, conditional_ioc=True,
    )
