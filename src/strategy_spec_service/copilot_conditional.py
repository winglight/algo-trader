"""Owned conditional Copilot shadow plans; no Orders client is used here."""
import asyncio
import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.copilot.contracts import canonical
from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment
from ati_shared_sdk.redis_client.pubsub import PubSubChannel

from src.copilot_conditional_events import CLOSE_CHANNEL, STATUS_TOPIC
from .copilot_conditional_state import (
    ACTIVE, BAR, MAX_RETEST_BARS, MINIMUM_NET_RR, NEW_YORK, UTC,
    FinalBar, expire, price_boundary, session_window, step, terminal,
)
from .copilot_plans import SCHEMA, authority, operation_id, owned_plan, router

LOGGER = logging.getLogger(__name__)
JOURNAL = "strategy_copilot_plan_executions"
SCAN_PAGE_SIZE = 128


class ArmPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, strict=True, allow_inf_nan=False)
    quantity: int = Field(gt=0, le=100)
    expires_at: float = Field(alias="expiresAt", gt=0)
    target_index: int = Field(default=0, alias="targetIndex", ge=0, le=3)
    preview_binding: str = Field(alias="previewBinding", pattern=r"^[0-9a-f]{64}$")


def reject(code, status=409):
    return HTTPException(status, detail={"code": code})


def _receipt(row):
    if row is None:
        return None
    if row["state"] != "conditional":
        raise reject("COPILOT_CONDITIONAL_HISTORICAL_ORDER")
    return json.loads(row["receipt_json"])


@asynccontextmanager
async def locked(repository, operation, *, require=True):
    key = "copilot_plan_" + operation[:48]
    async with repository.session_factory() as session:
        rows = await repository._consume(
            await session.execute("SELECT GET_LOCK(?,0) AS acquired", (key,)), many=False
        )
        acquired = bool(rows and rows[0]["acquired"] == 1)
        if require and not acquired:
            raise reject("COPILOT_PLAN_IN_PROGRESS")
        try:
            yield acquired
        finally:
            if acquired:
                await session.execute("SELECT RELEASE_LOCK(?)", (key,))


async def read_row(repository, operation):
    return await repository.fetch_one(f"SELECT * FROM {JOURNAL} WHERE operation_id=?", (operation,))


def public(receipt):
    return {key: value for key, value in receipt.items() if not key.startswith("_")}


async def notify(service, receipt):
    publisher = getattr(service, "_event_publisher", None)
    if publisher is None:
        return
    try:
        await publisher.publish(STATUS_TOPIC, {
            "username": receipt["_username"], "operationId": receipt["operationId"],
            "revision": receipt["revision"],
        })
    except asyncio.CancelledError:
        raise
    except Exception:
        LOGGER.warning("Copilot conditional status push unavailable", exc_info=True)


def read_source(rows, symbol):
    sources = set()
    for raw in rows:
        record = raw.model_dump(mode="python", exclude_none=True) if hasattr(raw, "model_dump") else raw
        if (not isinstance(record, dict) or record.get("symbol") != symbol
                or record.get("enable_bars") is not True or record.get("sec_type") != "FUT"
                or record.get("timeframe") not in {"5m", "bar_5m"}):
            continue
        source = record.get("confirmed_conditional_close")
        if (not isinstance(source, dict) or source.get("schemaVersion") != "market.confirmed-close-source.v1"
                or source.get("timeframe") != "5m" or source.get("whatToShow") != "TRADES"):
            continue  # Never infer availability from caller metadata or watchlist attachment.
        cid, local, stream = (source.get(key) for key in ("contractId", "localSymbol", "subscriptionId"))
        if (type(cid) is int and cid > 0 and isinstance(local, str) and local
                and isinstance(stream, str) and stream and stream == record.get("subscription_id")):
            sources.add((cid, local, stream))
    if len(sources) != 1:
        raise reject("COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE")
    return sources.pop()


async def make_plan(service, evidence, now, *, target_index=0):
    if evidence["trigger"] != "close_break_retest" or evidence["timeframe"] != "5m":
        raise reject("COPILOT_CONDITIONAL_PATTERN_UNAVAILABLE", 422)
    if not 0 <= target_index < len(evidence["takeProfitPrices"]):
        raise reject("COPILOT_PLAN_TARGET_INVALID", 422)
    market = await service._ensure_market_data_client()
    if market is None or not callable(getattr(market, "list_subscriptions", None)):
        raise reject("COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE", 503)
    rows = await market.list_subscriptions(
        include_historical=False, symbols=[evidence["symbol"]], streams=["bars"], cache_ttl_seconds=0.0,
    )
    cid, local, stream = read_source(rows, evidence["symbol"])
    start, end = session_window(now)
    tick = resolve_min_price_increment(evidence["symbol"], "FUT")
    if tick is None:
        raise reject("COPILOT_CONDITIONAL_TICK_SIZE_UNAVAILABLE")
    target = evidence["takeProfitPrices"][target_index]
    try:
        gross = price_boundary(evidence["side"], evidence["stopLossPrice"], target, 0, tick)
    except (ValueError, ArithmeticError) as error:
        raise reject("COPILOT_CONDITIONAL_PRICE_BOUNDARY_UNAVAILABLE", 422) from error
    return {
        "schemaVersion": "ati.copilot.conditional-plan.v1",
        "symbol": evidence["symbol"], "timeframe": "5m", "side": evidence["side"],
        "trigger": "close_break_retest", "breakoutPrice": evidence["entryPrice"],
        "stopLossPrice": evidence["stopLossPrice"], "takeProfitPrice": target,
        "minimumNetRewardRisk": str(MINIMUM_NET_RR), "maxRetestBars": MAX_RETEST_BARS,
        "tickSize": str(tick), "contract": {"id": cid, "localSymbol": local},
        "sourceSubscriptionId": stream, "account": {"mode": "shadow"}, "entryPriceBoundary": None,
        "illustrativeGrossBoundary": str(gross), "priceEvidence": "unavailable",
        "feeAndSlippageEvidence": "unavailable", "maxQuoteAgeSeconds": 5,
        "session": {"timezone": "America/New_York", "start": "09:30", "end": "11:30",
                    "startsAt": start.isoformat(), "endsAt": end.isoformat()},
    }


def preview_binding(identity, turn_id, plan_id, evidence, provenance, plan):
    """Bind what the owner reviewed, never a client-supplied account or price."""
    policy = {key: value for key, value in plan.items() if key not in {
        "session", "takeProfitPrice", "illustrativeGrossBoundary",
    }}
    session = plan["session"]
    policy["session"] = {key: session[key] for key in ("timezone", "start", "end")}
    # A newly read preview within the same session has no clock churn, but a
    # previously confirmed plan cannot silently roll into another trading day.
    policy["session"]["tradingDate"] = session["startsAt"].split("T")[0]
    sealed = {
        "version": "ati.copilot.conditional-preview.v1",
        "owner": identity["owner"],
        "turnId": turn_id,
        "planId": plan_id,
        "contextHash": provenance.get("contextHash"),
        "takeProfitChoices": evidence["takeProfitPrices"],
        "dispatchMode": "shadow",
        "policy": policy,
    }
    return hashlib.sha256(canonical(sealed).encode()).hexdigest()


async def _target(service, identity, turn_id, plan_id):
    return await owned_plan(service.repository, identity["owner"], turn_id, plan_id)


def _now():
    return datetime.now(UTC)


def listener_ready(request):
    ready = getattr(request.app.state, "copilot_conditional_listener_ready", None)
    return ready is not None and ready.is_set()


@router.get("/spec/copilot/plans/{turn_id}/{plan_id}/conditional")
async def get_conditional(turn_id: str, plan_id: str, request: Request, user=Depends(get_current_user)):
    identity = await authority(request, user, write=False)
    service = request.app.state.strategy_spec_service
    evidence, provenance = await _target(service, identity, turn_id, plan_id)
    operation = operation_id(identity["owner"], turn_id, plan_id)
    await service.repository.execute(SCHEMA)
    now = _now()
    receipt = _receipt(await read_row(service.repository, operation))
    if receipt is not None:
        return public(expire(receipt, now))
    plan = await make_plan(service, evidence, now)
    can_arm = listener_ready(request)
    return {"status": "not_started", "operationId": operation, "executionMode": "conditional",
            "dispatchMode": "shadow", "brokerSubmitted": False, "barsWaited": 0,
            "revision": 0, "conditionalPlan": plan, "canArm": can_arm,
            "previewBinding": preview_binding(identity, turn_id, plan_id, evidence, provenance, plan),
            **({"reason": "COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE"} if not can_arm else {})}


@router.post("/spec/copilot/plans/{turn_id}/{plan_id}/conditional")
async def arm_conditional(
    turn_id: str, plan_id: str, payload: ArmPlan, request: Request, user=Depends(get_current_user),
):
    identity = await authority(request, user, write=True)
    service = request.app.state.strategy_spec_service
    evidence, provenance = await _target(service, identity, turn_id, plan_id)
    repository = service.repository
    operation = operation_id(identity["owner"], turn_id, plan_id)
    request_json = canonical(payload.model_dump(by_alias=True))
    request_hash = hashlib.sha256(request_json.encode()).hexdigest()
    await repository.execute(SCHEMA)
    async with locked(repository, operation):
        prior = await read_row(repository, operation)
        if prior is not None:
            receipt = _receipt(prior)
            if prior["request_hash"] != request_hash:
                raise reject("COPILOT_PLAN_ALREADY_ARMED")
            return public(expire(receipt, _now()))
        if not listener_ready(request):
            raise reject("COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE", 503)
        now = _now()
        plan = await make_plan(service, evidence, now, target_index=payload.target_index)
        expected = preview_binding(identity, turn_id, plan_id, evidence, provenance, plan)
        if not hmac.compare_digest(payload.preview_binding, expected):
            raise reject("COPILOT_CONDITIONAL_PREVIEW_CHANGED")
        if not listener_ready(request):
            raise reject("COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE", 503)
        armed = _now()
        start, end = session_window(armed)
        if plan["session"]["endsAt"] != end.isoformat():
            raise reject("COPILOT_CONDITIONAL_SESSION_CHANGED")
        effective_expiry = min(end.timestamp(), payload.expires_at)
        # Both distinct bars must be entirely after arming. A partial or prior
        # bar cannot become the breakout retroactively.
        elapsed = (max(armed, start) - start).total_seconds()
        interval = int(BAR.total_seconds())
        next_start = start + timedelta(seconds=interval * ((int(elapsed) + interval - 1) // interval))
        if next_start < max(armed, start):
            next_start += BAR
        if (armed.astimezone(NEW_YORK).weekday() >= 5
                or (next_start + 2 * BAR).timestamp() >= effective_expiry):
            raise reject("COPILOT_CONDITIONAL_EXPIRY_TOO_SOON")
        plan["quantity"] = payload.quantity
        receipt = {
            "status": "waiting_breakout", "operationId": operation, "executionMode": "conditional",
            "dispatchMode": "shadow", "brokerSubmitted": False, "barsWaited": 0,
            "revision": 1, "conditionalPlan": plan, "armedAt": armed.timestamp(),
            "expiresAt": effective_expiry, "firstEligibleBarStart": next_start.isoformat(),
            "previewBinding": expected,
            "_username": user.username,
        }
        await repository.execute(f"""INSERT INTO {JOURNAL}
            (operation_id,owner,turn_id,plan_id,request_hash,request_json,armed_at,expires_at,state,receipt_json,created_at)
            VALUES (?,?,?,?,?,?,?,?,'conditional',?,?)""",
            (operation, identity["owner"], turn_id, plan_id, request_hash, request_json,
             armed.timestamp(), effective_expiry, canonical(receipt), armed.timestamp()))
    await notify(service, receipt)
    return public(receipt)


async def persist(repository, receipt):
    await repository.execute(f"UPDATE {JOURNAL} SET receipt_json=? WHERE operation_id=? AND state='conditional'",
                             (canonical(receipt), receipt["operationId"]))


@router.delete("/spec/copilot/plans/{turn_id}/{plan_id}/conditional")
async def cancel_conditional(turn_id: str, plan_id: str, request: Request, user=Depends(get_current_user)):
    identity = await authority(request, user, write=True)
    service = request.app.state.strategy_spec_service
    await _target(service, identity, turn_id, plan_id)
    operation = operation_id(identity["owner"], turn_id, plan_id)
    repository = service.repository
    await repository.execute(SCHEMA)
    async with locked(repository, operation):
        receipt = _receipt(await read_row(repository, operation))
        if receipt is None:
            raise reject("COPILOT_CONDITIONAL_NOT_ARMED")
        result = expire(receipt, _now())
        if result["status"] in ACTIVE:
            result = terminal(result, "cancelled", "COPILOT_CONDITIONAL_CANCELLED")
        if result is not receipt:
            await persist(repository, result)
    if result is not receipt:
        await notify(service, result)
    return public(result)


async def consume_confirmed_bar(service, payload, *, listener_since=None):
    try:
        bar = FinalBar.from_confirmed_event(payload)
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return
    if listener_since is not None and bar.end <= listener_since:
        return  # Fresh subscription does not consume a pre-restart close.
    repository = service.repository
    # Keyset pagination, not an arbitrary first-N cap. Locks/cancellation can
    # remove rows from the active set while paging without skipping later IDs.
    cursor = ""
    while True:
        rows = await repository.fetch_all(f"""SELECT operation_id FROM {JOURNAL}
            WHERE state='conditional' AND operation_id > ? AND armed_at <= ? AND expires_at > ?
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.status')) IN ('waiting_breakout','waiting_retest')
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.conditionalPlan.symbol')) = ?
              AND JSON_EXTRACT(receipt_json,'$.conditionalPlan.contract.id') = ?
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.conditionalPlan.sourceSubscriptionId')) = ?
            ORDER BY operation_id LIMIT {SCAN_PAGE_SIZE}""",
            (cursor, bar.start.timestamp(), bar.end.timestamp(), bar.symbol, bar.contract_id, bar.subscription_id))
        if not rows:
            return
        for row in rows:
            operation = row["operation_id"]
            async with locked(repository, operation, require=False) as acquired:
                if not acquired:
                    continue  # An unseen slot never gets replayed after lock contention.
                current = _receipt(await read_row(repository, operation))
                if current is None:
                    continue
                update = step(current, bar, _now())
                if update is current:
                    continue
                await persist(repository, update)
            await notify(service, update)
        if len(rows) < SCAN_PAGE_SIZE:
            return
        cursor = rows[-1]["operation_id"]


async def listen_confirmed_bars(service, redis_manager, ready):
    await service.repository.execute(SCHEMA)
    channel = PubSubChannel(redis_manager)
    while True:
        listener = None
        try:
            listener = await channel.listen(CLOSE_CHANNEL)
            listener_since = _now()
            ready.set()
            async for payload in listener:
                try:
                    await consume_confirmed_bar(service, payload, listener_since=listener_since)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.warning("Copilot conditional bar rejected", exc_info=True)
            raise ConnectionError("confirmed bar listener ended")
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.warning("Copilot conditional confirmed-bar listener unavailable", exc_info=True)
        finally:
            ready.clear()
            if listener is not None:
                with suppress(Exception):
                    await listener.aclose()
        await asyncio.sleep(1)
