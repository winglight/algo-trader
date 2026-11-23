"""Owned conditional Copilot plans with explicit shadow and private Paper capability."""
import asyncio
import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from typing import Literal

from fastapi import Depends, HTTPException, Query, Request
from pydantic import ConfigDict, Field

from ati_shared_sdk.common.copilot.contracts import canonical
from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment
from ati_shared_sdk.redis_client.pubsub import PubSubChannel

from src.copilot_conditional_events import CLOSE_CHANNEL, STATUS_TOPIC
from .copilot_conditional_state import (
    ACTIVE, BAR, MAX_RETEST_BARS, MINIMUM_NET_RR, NEW_YORK, UTC,
    FinalBar, expire, price_boundary, session_window, step, terminal,
)
from .copilot_conditional_paper import ConditionalPaperAuthority
from .copilot_plans import (
    ProtectionChoices, SCHEMA, apply_confirmed_choices, authority,
    conditional_rollout_enabled, operation_id, owned_plan, router,
)

LOGGER = logging.getLogger(__name__)
JOURNAL = "strategy_copilot_plan_executions"
SCAN_PAGE_SIZE = 128


class ConditionalProtection(ProtectionChoices):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, strict=True, allow_inf_nan=False)
    dispatch_mode: Literal["shadow", "paper"] = Field(default="shadow", alias="dispatchMode")
    quantity: int = Field(gt=0, le=100)
    target_index: int = Field(default=0, alias="targetIndex", ge=0, le=3)


class ArmPlan(ConditionalProtection):
    expires_at: float = Field(alias="expiresAt", gt=0)
    preview_binding: str = Field(alias="previewBinding", pattern=r"^[0-9a-f]{64}$")


def reject(code, status=409):
    return HTTPException(status, detail={"code": code})


def _receipt(row):
    if row is None:
        return None
    value = json.loads(row["receipt_json"]) if row.get("receipt_json") else {}
    if (row["state"] not in {"conditional", "pending", "started"}
            or value.get("executionMode") != "conditional"):
        raise reject("COPILOT_CONDITIONAL_HISTORICAL_ORDER")
    return value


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
    return {key: value for key, value in receipt.items()
            if not key.startswith("_") and key != "orderProtection"}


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


async def make_plan(service, evidence, now, *, target_index=0, protected=None, choices=None):
    if evidence["trigger"] not in {"close_break", "close_break_retest"} or evidence["timeframe"] != "5m":
        raise reject("COPILOT_CONDITIONAL_PATTERN_UNAVAILABLE", 422)
    configured = evidence if protected is None else protected
    if not 0 <= target_index < len(configured["takeProfitPrices"]):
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
    targets = configured["takeProfitPrices"]
    first_quantity = configured.get("partialCloseQuantity")
    target = targets[1 if first_quantity else target_index]
    try:
        gross = price_boundary(evidence["side"], configured["stopLossPrice"],
                               targets[0] if first_quantity else target, 0, tick)
        if choices is not None and choices.entry_price is not None:
            from .copilot_direct import validate_future_limit
            validate_future_limit(evidence["symbol"], "FUT", choices.entry_price)
    except (ValueError, ArithmeticError) as error:
        raise reject("COPILOT_CONDITIONAL_PRICE_BOUNDARY_UNAVAILABLE", 422) from error
    return {
        "schemaVersion": "ati.copilot.conditional-plan.v1",
        "symbol": evidence["symbol"], "timeframe": "5m", "side": evidence["side"],
        "trigger": evidence["trigger"], "breakoutPrice": evidence["entryPrice"],
        "stopLossPrice": configured["stopLossPrice"], "takeProfitPrice": target, "targetIndex": target_index,
        "takeProfitChoices": targets,
        **({"protection": {
            "entryPrice": configured["entryPrice"], "stopLossPrice": configured["stopLossPrice"],
            "takeProfitPrices": targets, "firstTakeProfitQuantity": first_quantity, "eeMode": choices.ee_mode,
            "entryLimitEdited": choices.entry_price is not None, "quantity": choices.quantity,
        }} if choices is not None else {}),
        "minimumNetRewardRisk": str(MINIMUM_NET_RR),
        "maxRetestBars": MAX_RETEST_BARS if evidence["trigger"] == "close_break_retest" else 0,
        "tickSize": str(tick), "contract": {"id": cid, "localSymbol": local},
        "sourceSubscriptionId": stream, "account": {"mode": "shadow"}, "entryPriceBoundary": None,
        "illustrativeGrossBoundary": str(gross), "priceEvidence": "unavailable",
        "feeAndSlippageEvidence": "unavailable", "maxQuoteAgeSeconds": 5,
        "session": {"timezone": "America/New_York", "start": "09:30", "end": "11:30",
                    "startsAt": start.isoformat(), "endsAt": end.isoformat()},
    }


def has_edited_choices(choices):
    return choices.ee_mode != "fixed" or any(value is not None for value in (
        choices.entry_price, choices.stop_loss_price, choices.take_profit_prices, choices.first_take_profit_quantity,
    ))


def preview_binding(identity, turn_id, plan_id, evidence, provenance, plan):
    """Seal the owned evidence, native contract, and exact server-validated draft."""
    policy = {key: value for key, value in plan.items() if key != "session"}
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
        "dispatchMode": plan["account"]["mode"],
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


def paper_port(service):
    value = getattr(service, "_conditional_paper_authority", None)
    return value if isinstance(value, ConditionalPaperAuthority) else None


@router.get("/spec/copilot/plans/{turn_id}/{plan_id}/conditional")
async def get_conditional(
    turn_id: str, plan_id: str, request: Request, user=Depends(get_current_user),
    target_index: int = Query(default=0, ge=0, le=3, alias="targetIndex"),
    dispatch_mode: Literal["shadow", "paper"] = Query(default="shadow", alias="dispatchMode"),
):
    return await _preview(turn_id, plan_id, request, user, target_index=target_index, dispatch_mode=dispatch_mode)


@router.post("/spec/copilot/plans/{turn_id}/{plan_id}/conditional/preview")
async def preview_conditional(
    turn_id: str, plan_id: str, payload: ConditionalProtection, request: Request,
    user=Depends(get_current_user),
):
    # Validation only: no writer binding, durable arm or order.
    return await _preview(turn_id, plan_id, request, user, target_index=payload.target_index,
                          choices=payload if has_edited_choices(payload) else None,
                          dispatch_mode=payload.dispatch_mode)


async def _preview(turn_id, plan_id, request, user, *, target_index, choices=None, dispatch_mode="shadow"):
    identity = await authority(request, user, write=False)
    service = request.app.state.strategy_spec_service
    evidence, provenance = await _target(service, identity, turn_id, plan_id)
    operation = operation_id(identity["owner"], turn_id, plan_id)
    await service.repository.execute(SCHEMA)
    now = _now()
    receipt = _receipt(await read_row(service.repository, operation))
    rollout = conditional_rollout_enabled(service)
    if receipt is not None:
        return {**public(expire(receipt, now)), "conditionalRolloutEnabled":rollout}
    if not rollout:
        return {"status":"not_started", "operationId":operation, "revision":0, "executionMode":"conditional",
                "dispatchMode":dispatch_mode, "brokerSubmitted":False, "barsWaited":0, "paperAvailable":False,
                "canArm":False, "conditionalRolloutEnabled":False, "reason":"COPILOT_CONDITIONAL_ROLLOUT_DISABLED"}
    protected = None
    if choices is not None:
        protected, _ = apply_confirmed_choices(evidence, choices, provenance)
    plan = await make_plan(service, evidence, now, target_index=target_index, protected=protected, choices=choices)
    configured = paper_port(service)
    paper_available = configured is not None and await configured.available(plan)
    ready = listener_ready(request)
    if dispatch_mode == "paper":
        plan["account"] = {"mode":"paper"}
    reason = ("COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE" if not ready else
              "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE" if dispatch_mode == "paper" and not paper_available else None)
    return {"status": "not_started", "operationId": operation, "executionMode": "conditional",
            "dispatchMode": dispatch_mode, "paperAvailable": paper_available, "brokerSubmitted": False, "barsWaited": 0,
            "revision": 0, "conditionalPlan": plan, "canArm": reason is None, "conditionalRolloutEnabled":True,
            "previewBinding": preview_binding(identity, turn_id, plan_id, evidence, provenance, plan),
            **({"reason": reason} if reason is not None else {})}


@router.post("/spec/copilot/plans/{turn_id}/{plan_id}/conditional")
async def arm_conditional(
    turn_id: str, plan_id: str, payload: ArmPlan, request: Request, user=Depends(get_current_user),
):
    identity = await authority(request, user, write=True)
    service = request.app.state.strategy_spec_service
    evidence, provenance = await _target(service, identity, turn_id, plan_id)
    repository = service.repository
    operation = operation_id(identity["owner"], turn_id, plan_id)
    request_values = payload.model_dump(by_alias=True)
    for key in ("entryPrice", "stopLossPrice", "takeProfitPrices", "firstTakeProfitQuantity"):
        if request_values[key] is None:
            request_values.pop(key)
    if request_values["eeMode"] == "fixed":
        request_values.pop("eeMode")
    if request_values["dispatchMode"] == "shadow":
        request_values.pop("dispatchMode")
    request_json = canonical(request_values)
    request_hash = hashlib.sha256(request_json.encode()).hexdigest()
    await repository.execute(SCHEMA)
    async with locked(repository, operation):
        prior = await read_row(repository, operation)
        if prior is not None:
            receipt = _receipt(prior)
            if prior["request_hash"] != request_hash:
                raise reject("COPILOT_PLAN_ALREADY_ARMED")
            return public(expire(receipt, _now()))
        if not conditional_rollout_enabled(service):
            raise reject("COPILOT_CONDITIONAL_ROLLOUT_DISABLED", 503)
        if not listener_ready(request):
            raise reject("COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE", 503)
        now = _now()
        choices = payload if has_edited_choices(payload) else None
        protected = None
        if choices is not None:
            protected, provenance = apply_confirmed_choices(evidence, choices, provenance)
        plan = await make_plan(service, evidence, now, target_index=payload.target_index,
                               protected=protected, choices=choices)
        configured = None
        if payload.dispatch_mode == "paper":
            configured = paper_port(service)
            if configured is None or not await configured.available(plan):
                raise reject("COPILOT_CONDITIONAL_PAPER_UNAVAILABLE", 503)
            plan["account"] = {"mode":"paper"}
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
        # Every triggering bar must be entirely after arming. A partial or prior
        # bar cannot become the breakout retroactively.
        elapsed = (max(armed, start) - start).total_seconds()
        interval = int(BAR.total_seconds())
        next_start = start + timedelta(seconds=interval * ((int(elapsed) + interval - 1) // interval))
        if next_start < max(armed, start):
            next_start += BAR
        required_bars = 2 if plan["trigger"] == "close_break_retest" else 1
        if (armed.astimezone(NEW_YORK).weekday() >= 5
                or (next_start + required_bars * BAR).timestamp() >= effective_expiry):
            raise reject("COPILOT_CONDITIONAL_EXPIRY_TOO_SOON")
        plan["quantity"] = payload.quantity
        binding = None
        if configured is not None:
            try:
                binding = await configured.bind(operation, plan, effective_expiry)
            except Exception:
                raise reject("COPILOT_CONDITIONAL_PAPER_UNAVAILABLE", 503) from None
            if _now() >= next_start or not listener_ready(request):
                raise reject("COPILOT_CONDITIONAL_PREVIEW_CHANGED")
        if not conditional_rollout_enabled(service):
            raise reject("COPILOT_CONDITIONAL_ROLLOUT_DISABLED", 503)
        receipt = {
            "status": "waiting_breakout", "operationId": operation, "executionMode": "conditional",
            "dispatchMode": payload.dispatch_mode, "brokerSubmitted": False, "barsWaited": 0,
            "revision": 1, "conditionalPlan": plan, "armedAt": armed.timestamp(),
            "expiresAt": effective_expiry, "firstEligibleBarStart": next_start.isoformat(),
            "previewBinding": expected,
            "_username": user.username, "_provenance": provenance,
            **({"_paperBinding": binding} if binding is not None else {}),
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
                if (current["status"] in ACTIVE and current.get("dispatchMode") == "paper"
                        and not conditional_rollout_enabled(service)):
                    update = terminal(current, "invalidated", "COPILOT_CONDITIONAL_ROLLOUT_DISABLED")
                else:
                    update = step(current, bar, _now())
                if update is current:
                    continue
                validation = (paper_port(service) if current.get("dispatchMode") == "paper" else
                              getattr(service, "_offline_conditional_validation", None))
                if update.get("setupConfirmed") and validation is not None:
                    from .copilot_conditional_handoff import attempt
                    update = await attempt(service, validation, update, _now, persist)
                else:
                    if update.get("setupConfirmed") and current.get("dispatchMode") == "paper":
                        update = {**update, "reason": "COPILOT_CONDITIONAL_PAPER_UNAVAILABLE"}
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
