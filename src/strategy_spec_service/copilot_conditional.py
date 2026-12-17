"""Owned conditional Copilot plans, with market-only arming and native handoff."""
import asyncio
import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from decimal import Decimal
from math import ceil

from fastapi import Depends, HTTPException, Query, Request
from pydantic import ConfigDict, Field, model_validator

from ati_shared_sdk.common.copilot.contracts import canonical
from ati_shared_sdk.common.copilot.trade_plans import conditional_entry_boundary, meets_reward_risk
from ati_shared_sdk.common.http_security import get_current_user
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment
from ati_shared_sdk.redis_client.pubsub import PubSubChannel

from src.copilot_conditional_events import CLOSE_CHANNEL, STATUS_TOPIC
from src.copilot_entry_protection import STOP_TOUCHED, TARGET_TOUCHED, touched_protection
from .copilot_conditional_state import (
    ACTIVE, BAR, MAX_FINAL_EVENT_AGE, POST_CLOSE_PRICE_AGE, POST_CLOSE_PRICE_SOURCES, MAX_RETEST_BARS, UTC, FinalBar, amount, cap_allows_trigger,
    entry_cap, expire, first_target, latest_price_release, step, terminal,
)
from .copilot_plans import (
    ProtectionChoices, SCHEMA, apply_confirmed_choices, authority,
    conditional_rollout_enabled, operation_id, owned_plan, router,
)

LOGGER = logging.getLogger(__name__)
JOURNAL = "strategy_copilot_plan_executions"
SCAN_PAGE_SIZE = 128
MONITORING_POLICY = {"minMinutes": 15, "maxMinutes": 60, "stepMinutes": 5, "defaultMinutes": 30}


class ConditionalProtection(ProtectionChoices):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, strict=True, allow_inf_nan=False)
    quantity: int = Field(gt=0, le=100)
    target_index: int = Field(default=0, alias="targetIndex", ge=0, le=3)


class ArmPlan(ConditionalProtection):
    monitoring_minutes: int | None = Field(default=None, alias="monitoringMinutes",
        ge=MONITORING_POLICY["minMinutes"], le=MONITORING_POLICY["maxMinutes"],
        multiple_of=MONITORING_POLICY["stepMinutes"])
    expires_at: float | None = Field(default=None, alias="expiresAt", gt=0)
    preview_binding: str = Field(alias="previewBinding", pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def one_monitoring_window(self):
        if (self.monitoring_minutes is None) == (self.expires_at is None):
            raise ValueError("Provide one monitoring duration or a legacy expiry")
        return self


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


async def reconcile_standard_outcome(service, row):
    """Look up one retained exact command without replaying an uncertain send."""
    if row is None or row.get("state") != "pending":
        return row
    initial = json.loads(row["receipt_json"]) if row.get("receipt_json") else {}
    if initial.get("dispatchMode") != "standard" or initial.get("status") != "outcome_unknown":
        return row
    repository = service.repository
    operation = row["operation_id"]
    update = None
    async with locked(repository, operation, require=False) as acquired:
        if not acquired:
            return row
        current = await read_row(repository, operation)
        if current is None or current["state"] != "pending" or current["receipt_json"] != row["receipt_json"]:
            return current or row
        try:
            found = await service._orders_client.list_orders({"command_id":"copilot-plan:"+operation, "page_size":2})
            items = found.items
            if not isinstance(items, (list, tuple)) or len(items) != 1:
                return current
            from .copilot_conditional_handoff import promote_retained_order
            outcome = await promote_retained_order(repository, initial, items[0], current["receipt_json"])
        except Exception:
            return current
        if outcome is initial:
            return current
        update = outcome
        row = await read_row(repository, operation)
    if update is not None:
        await notify(service, update)
    return row


def public(receipt):
    return {key: value for key, value in receipt.items()
            if not key.startswith("_") and key != "orderProtection"}


async def notify(service, receipt):
    current_prices = getattr(service, "copilot_current_prices", None)
    if current_prices is not None and receipt.get("_provenance", {}).get("automation"):
        current_prices.update(receipt)
    else:
        live_monitor = getattr(service, "copilot_live_entry", None)
        if live_monitor is not None:
            live_monitor.update(receipt)
    publisher = getattr(service, "_event_publisher", None)
    if publisher is None:
        return
    try:
        provenance = receipt.get("_provenance") or {}
        await publisher.publish(STATUS_TOPIC, {
            "username": receipt["_username"], "operationId": receipt["operationId"],
            "revision": receipt["revision"],
            **({"automation": True, "runId": provenance["turnId"]} if provenance.get("automation") else {}),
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
    deadline = evidence.get("adviceValidUntil")
    if deadline is None or now.timestamp() >= deadline:
        raise reject("COPILOT_CONDITIONAL_ADVICE_EXPIRED")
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
    tick = resolve_min_price_increment(evidence["symbol"], "FUT")
    if tick is None:
        raise reject("COPILOT_CONDITIONAL_TICK_SIZE_UNAVAILABLE")
    targets = configured["takeProfitPrices"]
    first_quantity = configured.get("partialCloseQuantity")
    target = targets[1 if first_quantity else target_index]
    minimum = evidence.get("minimumRewardRisk")
    boundary = configured["entryPrice"]
    if minimum is not None:
        minimum = Decimal(minimum)
        expected_boundary = conditional_entry_boundary(evidence["side"], evidence["entryPrice"],
            evidence["stopLossPrice"], evidence["takeProfitPrices"], tick, minimum)
        if expected_boundary is None or expected_boundary != Decimal(str(evidence["entryPriceBoundary"])):
            raise reject("COPILOT_CONDITIONAL_PRICE_BOUNDARY_UNAVAILABLE", 422)
        if choices is None or choices.entry_price is None:
            boundary = format(expected_boundary.normalize(), "f")
        if not meets_reward_risk(evidence["side"], boundary, configured["stopLossPrice"],
                                 targets if first_quantity else [target], minimum):
            raise reject("COPILOT_CONDITIONAL_ENTRY_REWARD_RISK_TOO_LOW", 422)
    plan = {
        "schemaVersion": "ati.copilot.conditional-plan.v1",
        "symbol": evidence["symbol"], "timeframe": "5m", "side": evidence["side"],
        "trigger": evidence["trigger"], "breakoutPrice": evidence["entryPrice"],
        "stopLossPrice": configured["stopLossPrice"], "takeProfitPrice": target, "targetIndex": target_index,
        "takeProfitChoices": targets,
        **({"protection": {
            "entryPrice": boundary, "stopLossPrice": configured["stopLossPrice"],
            "takeProfitPrices": targets, "firstTakeProfitQuantity": first_quantity, "eeMode": choices.ee_mode,
            "entryLimitEdited": choices.entry_price is not None, "quantity": choices.quantity,
        }} if choices is not None else {}),
        "maxRetestBars": MAX_RETEST_BARS if evidence["trigger"] == "close_break_retest" else 0,
        "tickSize": str(tick), "contract": {"id": cid, "localSymbol": local},
        "sourceSubscriptionId": stream, "entryPriceBoundary": boundary,
        "priceEvidence": "market_data_latest_price_after_close" if getattr(service, "copilot_live_entry", None) is not None
                         else "finalized_trade_bar_close",
        "adviceValidUntil": deadline,
        **({"minimumGrossRewardRisk": format(minimum, "f")} if minimum is not None else {}),
    }
    try:
        cap = entry_cap(plan)
        plan["entryPriceBoundary"] = format(cap.normalize(), "f")
        room = (cap - Decimal(str(plan["breakoutPrice"]))) * (1 if plan["side"] == "buy" else -1)
        if minimum is not None and room > 0:
            plan["entryRoomPoints"] = format(room.normalize(), "f")
    except (ValueError, ArithmeticError) as error:
        raise reject("COPILOT_CONDITIONAL_PRICE_BOUNDARY_UNAVAILABLE", 422) from error
    return plan


def has_edited_choices(choices):
    return choices.ee_mode != "fixed" or any(value is not None for value in (
        choices.entry_price, choices.stop_loss_price, choices.take_profit_prices, choices.first_take_profit_quantity,
    ))


def preview_binding(identity, turn_id, plan_id, evidence, provenance, plan):
    """Seal the owned evidence, native contract, and exact server-validated draft."""
    sealed = {
        "version": "ati.copilot.conditional-preview.v1",
        "owner": identity["owner"],
        "turnId": turn_id,
        "planId": plan_id,
        "contextHash": provenance.get("contextHash"),
        "takeProfitChoices": evidence["takeProfitPrices"],
        "dispatchMode": "standard",
        "policy": plan,
    }
    return hashlib.sha256(canonical(sealed).encode()).hexdigest()


async def _target(service, identity, turn_id, plan_id):
    return await owned_plan(service.repository, identity["owner"], turn_id, plan_id)


def _now():
    return datetime.now(UTC)


async def verify_arming_price(service, plan):
    monitor = getattr(service, 'copilot_live_entry', None)
    contract = plan['contract']
    identity = plan['symbol'], contract['id'], contract['localSymbol']
    quote = await monitor.price_for_admission(identity) if monitor is not None else None
    if quote is None or not quote.is_current(_now(), POST_CLOSE_PRICE_AGE):
        raise reject('COPILOT_CONDITIONAL_PRE_ARM_TRADE_UNAVAILABLE')
    touched = touched_protection(plan['side'], quote.price, quote.price,
                                 amount(plan['stopLossPrice']), amount(first_target(plan)))
    if touched:
        raise reject(STOP_TOUCHED if touched == 'stop' else TARGET_TOUCHED)


def first_eligible_bar(now):
    interval = int(BAR.total_seconds())
    return datetime.fromtimestamp(ceil(now.timestamp() / interval) * interval, UTC)


def listener_ready(request):
    ready = getattr(request.app.state, "copilot_conditional_listener_ready", None)
    return ready is not None and ready.is_set()


@router.get("/spec/copilot/plans/{turn_id}/{plan_id}/conditional")
async def get_conditional(
    turn_id: str, plan_id: str, request: Request, user=Depends(get_current_user),
    target_index: int = Query(default=0, ge=0, le=3, alias="targetIndex"),
    active_only: bool = Query(default=False, alias="activeOnly"),
):
    if active_only:
        identity = await authority(request, user, write=False)
        service = request.app.state.strategy_spec_service
        operation = operation_id(identity["owner"], turn_id, plan_id)
        # Only the retained waiting journal. No reconciliation, preview or
        # schema mutation here: a saved watch already requires this table.
        row = await read_row(service.repository, operation)
        if row and row.get("state") == "conditional" and row.get("owner") == identity["owner"]:
            try:
                receipt = _receipt(row)
                if receipt and expire(receipt, _now())["status"] in ACTIVE:
                    return public(receipt)
            except (HTTPException, KeyError, TypeError, ValueError):
                pass
        raise reject("COPILOT_CONDITIONAL_NO_ACTIVE_WATCH", 404)
    return await _preview(turn_id, plan_id, request, user, target_index=target_index)


@router.post("/spec/copilot/plans/{turn_id}/{plan_id}/conditional/preview")
async def preview_conditional(
    turn_id: str, plan_id: str, payload: ConditionalProtection, request: Request,
    user=Depends(get_current_user),
):
    # Validation only: no writer binding, durable arm or order.
    return await _preview(turn_id, plan_id, request, user, target_index=payload.target_index,
                          choices=payload if has_edited_choices(payload) else None)


async def _preview(turn_id, plan_id, request, user, *, target_index, choices=None):
    identity = await authority(request, user, write=False)
    service = request.app.state.strategy_spec_service
    operation = operation_id(identity["owner"], turn_id, plan_id)
    await service.repository.execute(SCHEMA)
    now = _now()
    row = await reconcile_standard_outcome(service, await read_row(service.repository, operation))
    receipt = _receipt(row)
    rollout = conditional_rollout_enabled(service)
    if receipt is not None:
        return {**public(expire(receipt, now)), "conditionalRolloutEnabled":rollout}
    evidence, provenance = await _target(service, identity, turn_id, plan_id)
    if not rollout:
        return {"status":"not_started", "operationId":operation, "revision":0, "executionMode":"conditional",
                "dispatchMode":"standard", "brokerSubmitted":False, "barsWaited":0,
                "canArm":False, "conditionalRolloutEnabled":False, "reason":"COPILOT_CONDITIONAL_ROLLOUT_DISABLED"}
    protected = None
    if choices is not None:
        protected, _ = apply_confirmed_choices(evidence, choices, provenance)
    plan = await make_plan(service, evidence, now, target_index=target_index, protected=protected, choices=choices)
    reason = ("COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE" if not listener_ready(request) else
              "COPILOT_CONDITIONAL_ENTRY_CAP_REQUIRES_REVIEW" if not cap_allows_trigger(plan) else
              "COPILOT_CONDITIONAL_ADVICE_EXPIRED" if _now().timestamp() >= plan["adviceValidUntil"] else None)
    return {"status": "not_started", "operationId": operation, "executionMode": "conditional",
            "dispatchMode": "standard", "brokerSubmitted": False, "barsWaited": 0,
            "revision": 0, "conditionalPlan": plan, "canArm": reason is None, "conditionalRolloutEnabled":True,
            "monitoringPolicy": MONITORING_POLICY,
            "previewBinding": preview_binding(identity, turn_id, plan_id, evidence, provenance, plan),
            **({"reason": reason} if reason is not None else {})}


@router.post("/spec/copilot/plans/{turn_id}/{plan_id}/conditional")
async def arm_conditional(
    turn_id: str, plan_id: str, payload: ArmPlan, request: Request, user=Depends(get_current_user),
):
    identity = await authority(request, user, write=True)
    service = request.app.state.strategy_spec_service
    repository = service.repository
    operation = operation_id(identity["owner"], turn_id, plan_id)
    request_values = payload.model_dump(by_alias=True, exclude_none=True)
    if request_values["eeMode"] == "fixed":
        request_values.pop("eeMode")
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
        evidence, provenance = await _target(service, identity, turn_id, plan_id)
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
        if not cap_allows_trigger(plan):
            raise reject("COPILOT_CONDITIONAL_ENTRY_CAP_REQUIRES_REVIEW", 422)
        expected = preview_binding(identity, turn_id, plan_id, evidence, provenance, plan)
        if not hmac.compare_digest(payload.preview_binding, expected):
            raise reject("COPILOT_CONDITIONAL_PREVIEW_CHANGED")
        await verify_arming_price(service, plan)
        if not listener_ready(request):
            raise reject("COPILOT_CONDITIONAL_FINAL_BAR_SOURCE_UNAVAILABLE", 503)
        armed = _now()
        if armed.timestamp() >= plan["adviceValidUntil"]:
            raise reject("COPILOT_CONDITIONAL_ADVICE_EXPIRED")
        next_start = first_eligible_bar(armed)
        window = {}
        if payload.monitoring_minutes is not None:
            last_close = next_start + timedelta(minutes=payload.monitoring_minutes)
            window = {"lastEligibleCloseAt": last_close.timestamp()}
            effective_expiry = (last_close + MAX_FINAL_EVENT_AGE).timestamp()
        else:
            effective_expiry = min(payload.expires_at, plan["adviceValidUntil"])
            required_bars = 2 if plan["trigger"] == "close_break_retest" else 1
            if (next_start + required_bars * BAR).timestamp() >= effective_expiry:
                raise reject("COPILOT_CONDITIONAL_EXPIRY_TOO_SOON")
        plan["quantity"] = payload.quantity
        if not conditional_rollout_enabled(service):
            raise reject("COPILOT_CONDITIONAL_ROLLOUT_DISABLED", 503)
        receipt = {
            "status": "waiting_breakout", "operationId": operation, "executionMode": "conditional",
            "dispatchMode": "standard", "brokerSubmitted": False, "barsWaited": 0,
            "revision": 1, "conditionalPlan": plan, "armedAt": armed.timestamp(),
            "expiresAt": effective_expiry, "firstEligibleBarStart": next_start.isoformat(),
            **window,
            "previewBinding": expected,
            "_username": user.username, "_provenance": provenance,
        }
        await repository.execute(f"""INSERT INTO {JOURNAL}
            (operation_id,owner,turn_id,plan_id,request_hash,request_json,armed_at,expires_at,state,receipt_json,created_at)
            VALUES (?,?,?,?,?,?,?,?,'conditional',?,?)""",
            (operation, identity["owner"], turn_id, plan_id, request_hash, request_json,
             armed.timestamp(), effective_expiry, canonical(receipt), armed.timestamp()))
    await notify(service, receipt)
    return public(receipt)


async def persist(repository, receipt):
    await repository.execute(f"UPDATE {JOURNAL} SET receipt_json=?,expires_at=? WHERE operation_id=? AND state='conditional'",
                             (canonical(receipt), receipt["expiresAt"], receipt["operationId"]))


@router.delete("/spec/copilot/plans/{turn_id}/{plan_id}/conditional")
async def cancel_conditional(turn_id: str, plan_id: str, request: Request, user=Depends(get_current_user)):
    identity = await authority(request, user, write=True)
    service = request.app.state.strategy_spec_service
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
    automation = getattr(service, "copilot_automation", None)
    if automation is not None:
        await automation.bar(bar)
    repository = service.repository
    # Keyset pagination, not an arbitrary first-N cap. Locks/cancellation can
    # remove rows from the active set while paging without skipping later IDs.
    cursor = ""
    while True:
        rows = await repository.fetch_all(f"""SELECT operation_id FROM {JOURNAL}
            WHERE state='conditional' AND operation_id > ? AND armed_at <= ? AND expires_at > ?
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.status')) IN ('waiting_breakout','waiting_retest','waiting_entry')
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.conditionalPlan.symbol')) = ?
              AND JSON_EXTRACT(receipt_json,'$.conditionalPlan.contract.id') = ?
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.conditionalPlan.sourceSubscriptionId')) = ?
            ORDER BY operation_id LIMIT {SCAN_PAGE_SIZE}""",
            (cursor, bar.start.timestamp(), bar.end.timestamp(), bar.symbol, bar.contract_id, bar.subscription_id))
        if not rows:
            return
        for row in rows:
            operation = row["operation_id"]
            try:
                await consume_operation(service, operation, bar)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                LOGGER.warning("Copilot conditional operation processing unavailable (%s)",
                               type(error).__name__)
                await retain_processing_error(service, operation)
        if len(rows) < SCAN_PAGE_SIZE:
            return
        cursor = rows[-1]["operation_id"]


async def consume_operation(service, operation, bar):
    repository = service.repository
    async with locked(repository, operation, require=False) as acquired:
        if not acquired:
            return  # An unseen slot never gets replayed after lock contention.
        current = _receipt(await read_row(repository, operation))
        if current is None or (getattr(service, "copilot_current_prices", None) is not None
                               and current.get("_provenance", {}).get("automation")):
            return
        if (current["status"] in ACTIVE and current.get("dispatchMode") == "standard"
                and not conditional_rollout_enabled(service)):
            update = terminal(current, "invalidated", "COPILOT_CONDITIONAL_ROLLOUT_DISABLED")
        else:
            update = step(current, bar, _now())
        if update is current:
            return
        if update["status"] == "setup_confirmed" and current.get("dispatchMode") == "standard":
            if current["conditionalPlan"].get("priceEvidence") in POST_CLOSE_PRICE_SOURCES:
                entry_started = _now()
                update = expire({**update, "status":"waiting_entry", "liveEntrySince":entry_started.isoformat()}, entry_started)
                await persist(repository, update)
            else:
                from .copilot_conditional_handoff import attempt
                update = await attempt(service, update, bar, _now, persist, conditional_rollout_enabled)
        else:
            if update["status"] == "setup_confirmed":
                update = {**update, "status":"invalidated", "reason":"COPILOT_CONDITIONAL_LEGACY_OBSERVATION"}
            await persist(repository, update)
    await notify(service, update)


async def restore_automated_entries(service):
    """Resume existing armed plans with their recorded contract, price, and expiry."""
    repository = service.repository
    await repository.execute(SCHEMA)
    rows = await repository.fetch_all(f"""SELECT operation_id FROM {JOURNAL}
        WHERE state='conditional' AND expires_at > ?
          AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.status')) IN
                  ('waiting_breakout','waiting_retest','waiting_entry','waiting_touch','waiting_review','waiting_data_review','waiting_price')
          AND JSON_EXTRACT(receipt_json,'$._provenance.automation') IS NOT NULL""", (_now().timestamp(),))
    for row in rows:
        operation = row["operation_id"]
        async with locked(repository, operation, require=False) as acquired:
            if not acquired:
                continue
            native = await read_row(repository, operation)
            if native is None or native["state"] != "conditional":
                continue
            receipt = _receipt(native)
            update = expire(receipt, _now())
            if update["status"] in ACTIVE and update["status"] != "waiting_price":
                update = terminal(update, "waiting_price", None)
                update["conditionalPlan"] = dict(receipt["conditionalPlan"], priceEvidence="market_data_latest_price")
                for key in ("reviewAt", "touchAt", "touchPrice", "lastBarEnd"):
                    update.pop(key, None)
            if update is not receipt:
                await persist(repository, update)
        await notify(service, update)


async def restore_manual_price_watches(service):
    repository = service.repository
    rows = await repository.fetch_all(f"""SELECT receipt_json FROM {JOURNAL}
        WHERE state='conditional' AND expires_at > ?
          AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.status')) IN
                  ('waiting_breakout','waiting_retest','waiting_entry')
          AND JSON_EXTRACT(receipt_json,'$._provenance.automation') IS NULL""", (_now().timestamp(),))
    for row in rows:
        service.copilot_live_entry.update(json.loads(row["receipt_json"]))


async def consume_current_price(service, operation, identity, quote):
    from .copilot_current_price import confirms_entry, plan_identity

    repository = service.repository
    async with locked(repository, operation, require=False) as acquired:
        if not acquired:
            return
        row = await read_row(repository, operation)
        if row is None or row["state"] != "conditional":
            return
        current = _receipt(row)
        plan = current["conditionalPlan"]
        automation = current.get("_provenance", {}).get("automation")
        if (current["status"] != "waiting_price" or not automation
                or plan_identity(plan) != identity):
            return
        update = expire(current, _now())
        if update is not current:
            await persist(repository, update)
        else:
            from .copilot_conditional_handoff import attempt
            # Different retained plans from one task must not race the final
            # order-history check before either entry is visible to Orders.
            async with locked(repository, "entry:" + automation["taskId"], require=False) as task_acquired:
                if not task_acquired or not confirms_entry(plan, quote, now=_now(), armed_at=current["armedAt"]):
                    return
                monitor = getattr(service, "copilot_current_prices", None)
                execution_quote = monitor.execution_quote(identity, quote) if monitor else quote
                update = dict(current, setupConfirmed=True, revision=current["revision"] + 1)
                update = await attempt(service, update, quote, _now, persist, conditional_rollout_enabled,
                                       execution_quote=execution_quote)
    await notify(service, update)


async def consume_latest_price(service, operation, identity, quote):
    repository = service.repository
    async with locked(repository, operation, require=False) as acquired:
        if not acquired:
            return False
        row = await read_row(repository, operation)
        if row is None or row["state"] != "conditional":
            return
        current = _receipt(row)
        plan = current["conditionalPlan"]
        if (plan.get("priceEvidence") not in POST_CLOSE_PRICE_SOURCES or current["status"] != "waiting_entry"
                or (plan["symbol"], plan["contract"]["id"], plan["contract"]["localSymbol"]) != identity):
            return
        now = _now()
        update = expire(current, now)
        if not conditional_rollout_enabled(service) and update is current:
            update = terminal(current, "invalidated", "COPILOT_CONDITIONAL_ROLLOUT_DISABLED")
        if update is not current:
            await persist(repository, update)
        else:
            reason, _ = latest_price_release(current, quote, now)
            if reason in {"COPILOT_CONDITIONAL_TRADE_STALE", "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY"}:
                return
            if reason is not None:
                update = terminal(current, "invalidated", reason)
                await persist(repository, update)
            else:
                from .copilot_conditional_handoff import attempt
                # Advance the revision even if pretrade validation refuses the tick.
                update = {**current, "revision":current["revision"] + 1}
                update = await attempt(service, update, quote, _now, persist, conditional_rollout_enabled)
    await notify(service, update)


async def abandon_live_entry(service, operation):
    repository = service.repository
    async with locked(repository, operation, require=False) as acquired:
        if not acquired:
            return
        row = await read_row(repository, operation)
        if row is None or row["state"] != "conditional":
            return
        receipt = _receipt(row)
        if receipt["status"] != "waiting_entry":
            return
        now = _now()
        update = expire(receipt, now)
        if update is receipt:
            update = terminal(receipt, "invalidated", "COPILOT_CONDITIONAL_REALTIME_TRADE_UNAVAILABLE")
        await persist(repository, update)
    await notify(service, update)


async def retain_processing_error(service, operation):
    """Only invalidate an unsubmitted active plan. Never overwrite pending/known orders."""
    repository = service.repository
    try:
        async with locked(repository, operation, require=False) as acquired:
            if not acquired:
                return
            row = await read_row(repository, operation)
            if row is None or row["state"] != "conditional":
                return
            current = _receipt(row)
            if current is None or current["status"] not in ACTIVE:
                return
            update = terminal(current, "invalidated", "COPILOT_CONDITIONAL_PROCESSING_UNAVAILABLE")
            await persist(repository, update)
        await notify(service, update)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning("Copilot conditional error receipt unavailable (%s)", type(error).__name__)


async def expire_waiting_operations(service, now):
    """Publish expiry even when the market stops producing eligible closes."""
    repository = service.repository
    cursor = ""
    while True:
        rows = await repository.fetch_all(f"""SELECT operation_id FROM {JOURNAL}
            WHERE state='conditional' AND operation_id > ? AND expires_at <= ?
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.status')) IN
                  ('waiting_breakout','waiting_retest','waiting_entry','waiting_touch','waiting_review','waiting_data_review','waiting_price')
            ORDER BY operation_id LIMIT {SCAN_PAGE_SIZE}""", (cursor, now.timestamp()))
        for row in rows:
            operation = row["operation_id"]
            async with locked(repository, operation, require=False) as acquired:
                if not acquired:
                    continue
                current = await read_row(repository, operation)
                if current is None or current["state"] != "conditional":
                    continue
                receipt = _receipt(current)
                result = expire(receipt, now)
                if result is receipt:
                    continue
                await persist(repository, result)
            await notify(service, result)
        if len(rows) < SCAN_PAGE_SIZE:
            return
        cursor = rows[-1]["operation_id"]


async def sweep_conditional_expiry(service):
    from .copilot_limit_expiry import expire_automated_limits

    await service.repository.execute(SCHEMA)
    while True:
        try:
            now = _now()
            await expire_waiting_operations(service, now)
            await expire_automated_limits(service, now)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.warning("Copilot conditional expiry check unavailable (%s)", type(error).__name__)
        await asyncio.sleep(5)


async def listen_confirmed_bars(service, redis_manager, ready):
    await service.repository.execute(SCHEMA)
    # Trades during downtime cannot be recovered as fresh entry observations.
    if getattr(service, "copilot_live_entry", None) is not None:
        rows = await service.repository.fetch_all(f"""SELECT operation_id FROM {JOURNAL}
            WHERE state='conditional' AND JSON_EXTRACT(receipt_json,'$._provenance.automation') IS NULL
              AND JSON_UNQUOTE(JSON_EXTRACT(receipt_json,'$.status')) = 'waiting_entry'""")
        for row in rows:
            await abandon_live_entry(service, row["operation_id"])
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
