"""Scoped option quote leases on the existing owner/heartbeat stream manager."""

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from algo_trader_broker_sdk import dataclass_to_payload, BrokerContractError
from algo_trader_broker_sdk.options import OptionQuote, OptionQuoteLease, OptionQuoteLeaseControl, OptionQuoteUpdate, QuoteSubscription, option_from_payload
from ati_shared_sdk.common.broker.options_validation import scope_of
from ati_shared_sdk.common.options.errors import OptionDomainError, require

from .options_routes import _authorize, _parse

router = APIRouter(prefix="/broker/options/v1/quotes/subscriptions", tags=["broker-options"])
MARKET = frozenset({"market"})
WORKBENCH_QUOTE_BATCH_SECONDS = .015
WORKBENCH_QUOTE_BATCH_SIZE = 24


def _manager(request):
    manager = getattr(request.app.state, "stream_manager", None)
    require(manager is not None and manager.publisher_available, "OPTION_STREAM_UNAVAILABLE", "Quote stream transport is unavailable.")
    return manager


def _lease(handle, scope, seconds):
    return dataclass_to_payload(OptionQuoteLease(scope, handle.stream_id, handle.channel, handle.owner_id,
        (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")))


@router.post("", status_code=201)
async def subscribe(request: Request):
    runtime = _authorize(request, MARKET)
    parsed = await _parse(request, QuoteSubscription)
    scope = scope_of(parsed)
    active, verified = await runtime.current_account(scope)
    require(all(binding.adapter_id == active.adapter_id for binding in parsed.bindings), "EXECUTION_TARGET_CHANGED", "Quote bindings belong to another adapter.")
    active.bind_option_account(verified)
    manager = _manager(request)
    nonce = runtime._nonce
    workbench = (parsed.feed == 'IBKR_LIVE' and parsed.purpose == 'RESEARCH'
                 and parsed.owner_id.startswith('workbench-chain-'))
    contract_ids = {binding.canonical_id for binding in parsed.bindings}

    async def iterate():
        source = active.stream_option_quotes(parsed)
        pending = None
        loop = asyncio.get_running_loop()
        try:
            while True:
                if pending is None: pending = asyncio.create_task(anext(source))
                done, _ = await asyncio.wait({pending}, timeout=1)
                quotes = []
                deadline = loop.time() + WORKBENCH_QUOTE_BATCH_SECONDS
                while done:
                    try:
                        quotes.append(pending.result())
                    except StopAsyncIteration:
                        if quotes:
                            break
                        raise BrokerContractError("Native quote stream ended; coverage has a gap") from None
                    pending = None
                    if not workbench or len(quotes) >= WORKBENCH_QUOTE_BATCH_SIZE:
                        break
                    pending = asyncio.create_task(anext(source))
                    done, _ = await asyncio.wait({pending}, timeout=max(0, deadline - loop.time()))
                # The adapter already fences the native connection on read.
                # Verify the durable scope for each ready display batch
                # and keep fencing the lease when the native stream is idle.
                checked, _ = await runtime.guard(scope)
                require(checked is active and runtime._nonce == nonce, "EXECUTION_TARGET_CHANGED", "Quote connection changed before publish.")
                for quote in quotes:
                    require(runtime._nonce == nonce, 'EXECUTION_TARGET_CHANGED', 'Quote connection changed during publish.')
                    quote = option_from_payload(OptionQuote, dataclass_to_payload(quote))
                    require(quote.canonical_id in contract_ids and quote.feed == parsed.feed
                            and quote.entitlement_scope == scope.account,
                            "BROKER_OPTIONS_RESPONSE_INVALID", "Quote differs from its exact subscription.")
                    yield OptionQuoteUpdate(scope, quote)
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await source.aclose()
    handle = await manager.start_stream("option_quotes", iterate(), owner_id=parsed.owner_id,
        heartbeat_timeout_seconds=parsed.lease_seconds, require_owner_activation=True,
        metadata={"kind": "option_quotes", "scope": scope, "owner": parsed.owner_id, "seconds": parsed.lease_seconds})
    return _lease(handle, scope, parsed.lease_seconds)


async def _control(request, subscription_id, *, stop):
    runtime = _authorize(request, MARKET)
    parsed = await _parse(request, OptionQuoteLeaseControl)
    require(parsed.subscription_id == subscription_id, "OPTION_STREAM_OWNER_INVALID", "Subscription identity differs.")
    manager, scope = _manager(request), scope_of(parsed)
    metadata = manager.stream_metadata(subscription_id)
    if metadata is None:
        # A legitimate lease can expire while a slow dependent read runs.
        # Keep malformed owner/scope requests distinct from lost transport so
        # the existing subscription recovery can reacquire input, never orders.
        await runtime.guard(scope)
        if stop:return {"stopped": False}
        raise OptionDomainError('OPTION_STREAM_LEASE_LOST','Quote lease ended; restore the original scoped subscription.',status=503)

    require(metadata is not None and metadata.get("kind") == "option_quotes" and metadata["scope"] == scope
        and metadata["owner"] == parsed.owner_id, "OPTION_STREAM_OWNER_INVALID", "Quote subscription owner was not found.")
    if stop:
        return {"stopped": await manager.stop_stream(subscription_id)}
    await runtime.guard(scope)
    require(manager.heartbeat(subscription_id, parsed.owner_id), "OPTION_STREAM_LEASE_LOST", "Quote lease has ended.")
    return {"accepted": True, "subscription_id": subscription_id}


@router.post("/{subscription_id}/heartbeat")
async def heartbeat(subscription_id: str, request: Request):
    return await _control(request, subscription_id, stop=False)


@router.post("/{subscription_id}/stop")
async def stop(subscription_id: str, request: Request):
    return await _control(request, subscription_id, stop=True)
