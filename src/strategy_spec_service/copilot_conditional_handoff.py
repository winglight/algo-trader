"""Release one market-confirmed setup through the original Copilot Risk/Orders lane."""
from datetime import timedelta
from types import SimpleNamespace

from fastapi import HTTPException
from ati_shared_sdk.common.copilot.contracts import canonical
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment
from src.copilot_entry_protection import apply_fill_protection

from .copilot_automation_contract import (
    DEFAULT_MAX_INITIAL_STOP_POINTS, INITIAL_STOP_TOO_WIDE, initial_stop_exceeds_limit,
)
from .copilot_automation_cooldown import ENTRY_BLOCKS
from .copilot_conditional_state import POST_CLOSE_PRICE_SOURCES, amount, latest_price_release, release_price
from .copilot_current_price import CurrentPrice, favorable_entry_price
from .copilot_direct import evaluate, order_snapshot, prepare_native_intent, submit_native_intent
from .copilot_order_protection import build, restore


async def attempt(service, confirmed, observation, clock, persist, rollout_enabled, *, execution_quote=None):
    """Called under the existing same-operation lock, with no broker lookup."""
    repo = service.repository
    plan = confirmed["conditionalPlan"]
    latest = isinstance(observation, CurrentPrice)
    current = latest and confirmed["status"] == "waiting_price"
    price = (execution_quote or observation).price if latest else observation.close

    def recheck_manual_price():
        if latest:
            return latest_price_release(confirmed, observation, clock())
        return release_price(plan, observation, clock())

    async def invalidated(reason, *, status="invalidated"):
        result = {**confirmed, "status":status, "reason":reason}
        await persist(repo, result)
        return result

    if latest:
        entry_verified = current or (
            confirmed["status"] == "waiting_entry" and plan.get("priceEvidence") in POST_CLOSE_PRICE_SOURCES
        )
    else:
        entry_verified = (plan.get("priceEvidence") not in POST_CLOSE_PRICE_SOURCES
                          and confirmed["lastBarEnd"] == observation.end.isoformat())
    if not (confirmed.get("setupConfirmed") is True and confirmed.get("dispatchMode") == "standard" and entry_verified):
        return await invalidated("COPILOT_CONDITIONAL_RELEASE_UNAVAILABLE")
    if not rollout_enabled(service):
        return await invalidated("COPILOT_CONDITIONAL_ROLLOUT_DISABLED")
    if confirmed["expiresAt"] <= clock().timestamp():
        return await invalidated("COPILOT_CONDITIONAL_EXPIRED", status="expired")
    reason, entry = (None, amount(plan["breakoutPrice"])) if current else recheck_manual_price()
    if reason:
        return await invalidated(reason)
    breakout = current and plan["trigger"] != "immediate"
    market = breakout and favorable_entry_price(plan["side"], price, entry)
    stop_limit = plan.get("maxInitialStopPoints", DEFAULT_MAX_INITIAL_STOP_POINTS)

    try:
        if current and initial_stop_exceeds_limit(entry, plan["stopLossPrice"], stop_limit):
            return await invalidated(INITIAL_STOP_TOO_WIDE)
        operation = confirmed["operationId"]
        command = "copilot-plan:" + operation
        provenance = confirmed["_provenance"]
        frozen = plan.get("protection")
        credited = {**plan, "entryPrice":str(entry), "takeProfitPrices":[plan["takeProfitPrice"]]}
        protection_plan = credited
        fill_policy = None
        trail = current and plan.get("trailStop", False)
        target_index, mode = 0, "trail_stop" if trail else "fixed"
        if current and (trail or plan["trigger"] != "immediate"):
            direction = 1 if plan["side"] == "buy" else -1
            distance = direction * (entry - amount(plan["stopLossPrice"]))
            fill_policy = {"riskDistance": str(distance),
                           "tickSize": str(resolve_min_price_increment(plan["symbol"], "FUT"))}
            if trail:
                fill_policy["targetDistance"] = str(direction * (amount(plan["takeProfitPrice"]) - entry))
                if "fillAtr" in plan:
                    fill_policy["atr"] = plan["fillAtr"]
            elif "fillAtr" in plan and "minimumGrossRewardRisk" in plan:
                fill_policy.update(rewardRisk=plan["minimumGrossRewardRisk"], atr=plan["fillAtr"])
            else:
                fill_policy["targetPrice"] = plan["takeProfitPrice"]
            stop, target = apply_fill_protection(plan["side"], price if market else entry, fill_policy)
            if initial_stop_exceeds_limit(price if market else entry, stop, stop_limit):
                return await invalidated(INITIAL_STOP_TOO_WIDE)
            credited = {**credited, "stopLossPrice": str(stop), "takeProfitPrices": [str(target)]}
            if not trail:
                protection_plan = credited
        elif frozen is not None:
            credited.update(takeProfitPrices=frozen["takeProfitPrices"],
                            partialCloseQuantity=frozen["firstTakeProfitQuantity"])
            target_index, mode = plan["targetIndex"], frozen["eeMode"]
        value = build(protection_plan, operation, provenance, ee_mode=mode, target_index=target_index,
                      fill_policy=fill_policy)
        protection = restore(value)
        owner = dict(package_key="copilot", package_name="copilot", metrics_owner_id=command)
        # Same existing OrderIntent and Risk headers, with only the qualified
        # market identity from the reviewed plan. No account or adapter route.
        contract = {"sec_type":"FUT", "contract_id":plan["contract"]["id"],
                    "local_symbol":plan["contract"]["localSymbol"]}
        prepared = prepare_native_intent(
            credited, SimpleNamespace(quantity=plan["quantity"], target_index=target_index), owner, protection,
            operation, provenance, price=float(price), entry=float(entry), kind="market" if market else "limit",
            contract=contract,
        )
        if prepared["intent"]["intentId"] != command:
            return await invalidated("COPILOT_CONDITIONAL_IDENTITY_CHANGED")
        if provenance.get("automation"):
            automation = getattr(service, "copilot_automation", None)
            if automation is None:
                return await invalidated("COPILOT_TASK_UNAVAILABLE")
            prepared["intent"]["metadata"].update(
                account=provenance["executionAccount"]["nativeAccount"],
                copilotExecutionBinding=provenance["executionAccount"],
                copilotExecutionDeadline=confirmed["expiresAt"],
            )
        decision = await evaluate(service, prepared, owner, protection)
        risk_at = clock()
        if decision.permitted is not True:
            return await invalidated("COPILOT_CONDITIONAL_RISK_UNAVAILABLE_OR_DENIED")
    except Exception:
        return await invalidated("COPILOT_CONDITIONAL_PRETRADE_UNAVAILABLE")

    if not rollout_enabled(service):
        return await invalidated("COPILOT_CONDITIONAL_ROLLOUT_DISABLED")
    if confirmed["expiresAt"] <= clock().timestamp():
        return await invalidated("COPILOT_CONDITIONAL_EXPIRED", status="expired")
    if not current and (reason := recheck_manual_price()[0]) is not None:
        return await invalidated(reason)

    # Existing Risk reads 'pending' and 'started' owners. Store the exact
    # protection first, before the ordinary Orders intent can be delivered.
    evidence = ({"observedMarketPrice":str(price), "releasePriceSource":"market_data_latest_price"} if latest else
                {"observedClosePrice":str(price), "releasePriceSource":"finalized_trade_bar_close"})
    if breakout:
        evidence.update(breakoutConfirmedPrice=str(observation.price), breakoutConfirmedAt=observation.time.isoformat())
    pending = {**confirmed, "status":"outcome_unknown", "reason":"COPILOT_CONDITIONAL_OUTCOME_UNKNOWN",
               "orderProtection":value, "_preparedNative":prepared, "brokerSubmitted":False,
               **evidence}
    payload = canonical(pending)
    await repo.execute("""UPDATE strategy_copilot_plan_executions SET state='pending',receipt_json=?
        WHERE operation_id=? AND state='conditional'""", (payload, operation))

    try:
        row = await repo.fetch_one("""SELECT state,receipt_json FROM strategy_copilot_plan_executions
            WHERE operation_id=?""", (operation,))
        if row is None or row["state"] != "pending" or row["receipt_json"] != payload:
            return pending
        reason = ("COPILOT_CONDITIONAL_ROLLOUT_DISABLED" if not rollout_enabled(service) else
                  "COPILOT_CONDITIONAL_EXPIRED" if confirmed["expiresAt"] <= clock().timestamp() else
                  "COPILOT_CONDITIONAL_RISK_UNAVAILABLE_OR_DENIED"
                  if not current and not timedelta(0) <= clock() - risk_at <= timedelta(seconds=5)
                  else recheck_manual_price()[0] if not current else None)
        if reason is not None:
            # A known pre-send refusal is not an unknown broker outcome. No
            # native call occurred and no protection owner may be advertised.
            stopped = {**confirmed, "status":"expired" if reason == "COPILOT_CONDITIONAL_EXPIRED" else "invalidated",
                       "reason":reason, "revision":pending["revision"] + 1}
            await repo.execute("""UPDATE strategy_copilot_plan_executions SET state='conditional',receipt_json=?
                WHERE operation_id=? AND state='pending' AND receipt_json=?""",
                (canonical(stopped), operation, payload))
            return stopped
        if provenance.get("automation"):
            try:
                await automation.authorize_entry(provenance, plan, operation=operation)
            except Exception as error:
                detail = error.detail if isinstance(error, HTTPException) and isinstance(error.detail, dict) else {}
                code = detail.get("code")
                stopped = {**confirmed, "status": "invalidated",
                           "reason": code if code in ENTRY_BLOCKS or code == INITIAL_STOP_TOO_WIDE
                           else "COPILOT_TASK_AUTHORIZATION_CHANGED"}
                if "cooldownUntil" in detail:
                    stopped["cooldownUntil"] = detail["cooldownUntil"]
                await repo.execute("""UPDATE strategy_copilot_plan_executions SET state='conditional',receipt_json=?
                    WHERE operation_id=? AND state='pending' AND receipt_json=?""",
                    (canonical(stopped), operation, payload))
                return stopped
        order = await submit_native_intent(service, prepared)
    except Exception:
        return pending  # Ordinary lookup-on-lost-response may reconcile; no resend from this worker.

    return await promote_retained_order(repo, pending, order, payload)


def matches_order(receipt, order):
    """Trust only the exact already-admitted ordinary order; no account context."""
    raw = order.model_dump(mode="python") if hasattr(order, "model_dump") else order
    if not isinstance(raw, dict):
        return False
    try:
        command = "copilot-plan:" + receipt["operationId"]
        plan = receipt["conditionalPlan"]
        intent = receipt["_preparedNative"]["intent"]
        order_type = {"market":"MKT", "limit":"LMT"}.get(intent.get("orderType", "limit"))
        identity = (
            type(raw.get("id")) is int and raw["id"] > 0
            and raw.get("command_id") == raw.get("metrics_owner_id") == intent["intentId"] == command
            and raw.get("contract_fingerprint") == f"conid:{plan['contract']['id']}"
            and raw.get("symbol") == intent["symbol"] == plan["symbol"]
            and raw.get("side", "").lower() == intent["side"] == plan["side"]
            and order_type is not None and raw.get("order_type") == order_type and raw.get("position_effect") == "OPEN"
            and amount(raw.get("quantity")) == amount(intent["quantity"])
        )
        return identity
    except (ValueError, ArithmeticError, KeyError, AttributeError, TypeError):
        return False


async def promote_retained_order(repo, pending, order, expected_payload):
    if not matches_order(pending, order):
        return pending
    raw = order.model_dump(mode="python") if hasattr(order, "model_dump") else order
    if raw.get("status") not in {"PendingSubmit", "PreSubmitted", "Submitted", "PartiallyFilled", "Filled",
                                 "PendingCancel", "Cancelled", "ApiCancelled", "Rejected", "Inactive", "Failed", "Error"}:
        return pending
    rejected = raw["status"] in {"Rejected", "Inactive", "Failed", "Error"}
    prepared = pending["_preparedNative"]
    levels = prepared["intent"]["metadata"]["entrySignal"]["referenceLevels"]
    targets = [levels[name] for name in ("copilotPartialTarget", "copilotTarget") if name in levels]
    frozen = pending["conditionalPlan"].get("protection") or {}
    result = {**pending, "status":"rejected" if rejected else "submitted",
              "reason":"COPILOT_CONDITIONAL_ORDER_REJECTED" if rejected else None,
              "revision":pending["revision"] + 1, "order":order_snapshot(order),
              "brokerSubmitted":bool(raw.get("adapter_order_id")) and raw["status"] in {
                  "PreSubmitted", "Submitted", "PartiallyFilled", "Filled",
              },
              "orderOutcome":raw["status"], "orderType":prepared["orderType"],
              "marketPrice":prepared["marketPrice"], "entryPrice":prepared["entryPrice"],
              "firstTakeProfitQuantity":frozen.get("firstTakeProfitQuantity")}
    fill_policy = pending["orderProtection"].get("metadata", {}).get("fillProtection")
    if fill_policy:
        try:
            amount(raw.get("filled_quantity"))
            fill = amount(raw.get("avg_fill_price"))
            stop, target = apply_fill_protection(pending["conditionalPlan"]["side"], fill, fill_policy)
        except (ArithmeticError, ValueError):
            pass  # The admitted order is still authoritative; Risk owns its protection.
        else:
            result.update(entryPrice=str(fill), confirmedStopLossPrice=str(stop), confirmedTakeProfitPrices=[str(target)])
    else:
        result.update(confirmedStopLossPrice=str(levels["copilotStop"]),
                      confirmedTakeProfitPrices=[str(target) for target in targets])
    protection = restore(pending["orderProtection"])
    if protection.trailing_points:
        result.update(eeMode="trail_stop", trailingPoints=protection.trailing_points)
    await repo.execute("""UPDATE strategy_copilot_plan_executions SET state='started',receipt_json=?
        WHERE operation_id=? AND state='pending' AND receipt_json=?""",
        (canonical(result), pending["operationId"], expected_payload))
    row = await repo.fetch_one("""SELECT state,receipt_json FROM strategy_copilot_plan_executions
        WHERE operation_id=?""", (pending["operationId"],))
    return result if row and row["state"] == "started" and row["receipt_json"] == canonical(result) else pending
