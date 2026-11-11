"""Scoped native option bar leases on the existing owner/heartbeat stream manager."""

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from algo_trader_broker_sdk import dataclass_to_payload, BrokerContractError
from ati_shared_sdk.common.broker.options_validation import scope_of
from ati_shared_sdk.common.options.errors import OptionDomainError, require

from .options_routes import _authorize, _parse
from algo_trader_broker_sdk.options import OptionScope, option_from_payload
from algo_trader_broker_sdk.errors import BrokerCapabilityError

router = APIRouter(prefix="/broker/options/v1/bars/subscriptions", tags=["broker-options"])
MARKET = frozenset({"market"})


def _bar_contracts():
    # Optional read extension: an older installed Broker SDK must not prevent
    # the Runner (including orders/quotes) from starting during a rolling update.
    from importlib import import_module
    try:
        return import_module('algo_trader_broker_sdk.options_bars')
    except ModuleNotFoundError as exc:
        if exc.name != 'algo_trader_broker_sdk.options_bars':
            raise
        raise OptionDomainError('OPTION_BAR_STREAM_UNSUPPORTED',
            'Installed Broker SDK does not support native option bar streams.', status=503) from exc


def _manager(request):
    manager = getattr(request.app.state, "stream_manager", None)
    require(manager is not None and manager.publisher_available, "OPTION_STREAM_UNAVAILABLE", "Bar stream transport is unavailable.")
    return manager


def _lease(handle, scope, seconds):
    return dataclass_to_payload(_bar_contracts().OptionBarLease(scope, handle.stream_id, handle.channel, handle.owner_id,
        (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")))


@router.post("", status_code=201)
async def subscribe(request: Request):
    runtime = _authorize(request, MARKET)
    contracts = _bar_contracts()
    parsed = await _parse(request, contracts.OptionBarSubscription)
    scope = scope_of(parsed)
    active, verified = await runtime.current_account(scope)
    require(all(binding.adapter_id == active.adapter_id for binding in parsed.bindings), "EXECUTION_TARGET_CHANGED", "Bar bindings belong to another adapter.")
    active.bind_option_account(verified)
    capability = await _capability(runtime, active, scope)
    capability.require_subscription(parsed, datetime.now(timezone.utc))
    manager = _manager(request)
    nonce = runtime._nonce
    async def iterate():
        source = active.stream_option_bars(parsed)
        pending = None
        try:
            while True:
                checked, _ = await runtime.guard(scope)
                require(checked is active and runtime._nonce == nonce, "EXECUTION_TARGET_CHANGED", "Bar connection changed; subscribe again.")
                if pending is None: pending = asyncio.create_task(anext(source))
                done, _ = await asyncio.wait({pending}, timeout=1)
                if not done: continue
                try:
                    bar = pending.result()
                except StopAsyncIteration:
                    raise BrokerContractError("Native bar stream ended; coverage has a gap") from None
                pending = None
                checked, _ = await runtime.guard(scope)
                require(checked is active and runtime._nonce == nonce, "EXECUTION_TARGET_CHANGED", "Bar connection changed before publish.")
                update = option_from_payload(contracts.OptionBarUpdate, dataclass_to_payload(bar))
                contracts.validate_bar_update(parsed, update)
                yield update
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await source.aclose()
    handle = await manager.start_stream("option_bars", iterate(), owner_id=parsed.owner_id,
        heartbeat_timeout_seconds=parsed.lease_seconds, require_owner_activation=True,
        metadata={"kind": "option_bars", "scope": scope, "owner": parsed.owner_id, "seconds": parsed.lease_seconds})
    return _lease(handle, scope, parsed.lease_seconds)


async def _control(request, subscription_id, *, stop):
    runtime = _authorize(request, MARKET)
    parsed = await _parse(request, _bar_contracts().OptionBarLeaseControl)
    require(parsed.subscription_id == subscription_id, "OPTION_STREAM_OWNER_INVALID", "Subscription identity differs.")
    manager, scope = _manager(request), scope_of(parsed)
    metadata = manager.stream_metadata(subscription_id)
    if metadata is None:
        # A legitimate lease can expire while a slow dependent read runs.
        # Keep malformed owner/scope requests distinct from lost transport so
        # the existing subscription recovery can reacquire input, never orders.
        await runtime.guard(scope)
        if stop:return {"stopped": False}
        raise OptionDomainError('OPTION_STREAM_LEASE_LOST','Bar lease ended; restore the original scoped subscription.',status=503)

    require(metadata is not None and metadata.get("kind") == "option_bars" and metadata["scope"] == scope
        and metadata["owner"] == parsed.owner_id, "OPTION_STREAM_OWNER_INVALID", "Bar subscription owner was not found.")
    if stop:
        return {"stopped": await manager.stop_stream(subscription_id)}
    await runtime.guard(scope)
    require(manager.heartbeat(subscription_id, parsed.owner_id), "OPTION_STREAM_LEASE_LOST", "Bar lease has ended.")
    return {"accepted": True, "subscription_id": subscription_id}


@router.post("/{subscription_id}/heartbeat")
async def heartbeat(subscription_id: str, request: Request):
    return await _control(request, subscription_id, stop=False)


@router.post("/{subscription_id}/stop")
async def stop(subscription_id: str, request: Request):
    return await _control(request, subscription_id, stop=True)



capability_router = APIRouter(prefix="/broker/options/v1/bars", tags=["broker-options"])


async def _capability(runtime, active, scope):
    contracts = _bar_contracts()
    method = getattr(active, 'option_bar_stream_capability', None)
    if not callable(method) or not callable(getattr(active, 'stream_option_bars', None)):
        raise BrokerCapabilityError('Adapter has no native option bar stream extension', code='OPTION_BAR_STREAM_UNSUPPORTED')
    nonce = runtime._nonce
    result = option_from_payload(contracts.OptionBarStreamCapability, dataclass_to_payload(await method(scope)))
    checked, _ = await runtime.guard(scope)
    require(checked is active and runtime._nonce == nonce and result.scope == scope,
            'EXECUTION_TARGET_CHANGED', 'Native bar capability connection changed.')
    return result


@capability_router.post('/capability')
async def capability(request: Request):
    runtime = _authorize(request, MARKET)
    _bar_contracts()
    scope = await _parse(request, OptionScope)
    active, verified = await runtime.current_account(scope)
    active.bind_option_account(verified)
    return dataclass_to_payload(await _capability(runtime, active, scope))
