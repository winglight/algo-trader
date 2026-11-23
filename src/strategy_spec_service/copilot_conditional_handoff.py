"""Existing Copilot entry / Risk protection handoff to a separately guarded writer."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from types import SimpleNamespace

from .copilot_conditional_paper import ConditionalPaperAuthority
from .copilot_conditional_state import ACTIVE, amount, validate_entry
from .copilot_direct import evaluate, order_snapshot, prepare_native_intent, submit_native_intent
from .copilot_order_protection import build, restore
from .copilot_plans import conditional_rollout_enabled

VALIDATION_CAPABILITY = "copilot.conditional-paper-fixture.v1"


@dataclass(frozen=True)
class PaperObservation:
    profile_id: str
    broker_account_id: str
    native_account: str
    configured_environment: str
    observed_environment: str
    adapter_id: str
    connection_epoch: str
    connected_since: datetime
    native_ioc: bool

    def valid(self, now):
        # The adapter package name alone is not a Paper identity.
        return (
            self.configured_environment == self.observed_environment == "PAPER"
            and bool(self.profile_id and self.broker_account_id and self.native_account
                     and self.adapter_id and self.connection_epoch)
            and self.connected_since.tzinfo is not None and self.connected_since <= now
            and self.native_ioc is True
        )


def blocked(receipt, reason):
    return {**receipt, "reason": reason}


def safe_limit(plan, quote, now):
    reason, boundary = validate_entry(plan, quote, True, now)
    if reason is not None:
        return reason, None, boundary
    tick = amount(plan["tickSize"])
    buy = plan["side"] == "buy"
    near = quote.ask if buy else quote.bid
    price = (near / tick).to_integral_value(rounding=ROUND_CEILING if buy else ROUND_FLOOR) * tick
    protection = plan.get("protection") or {}
    if protection.get("entryLimitEdited"):
        edited = amount(protection["entryPrice"])
        boundary = min(boundary, edited) if buy else max(boundary, edited)
    if (buy and price > boundary) or (not buy and price < boundary):
        return "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY", None, boundary
    return None, price, boundary


async def attempt(service, validation, confirmed, clock, persist):
    """Called only within the same operation lock as bar/cancel handling."""
    repo = service.repository
    plan = confirmed["conditionalPlan"]
    if confirmed.get("setupConfirmed") is not True or confirmed["status"] in ACTIVE:
        return confirmed

    async def refuse(reason):
        result = blocked(confirmed, reason)
        await persist(repo, result)
        return result

    paper = isinstance(validation, ConditionalPaperAuthority)
    binding = confirmed.get("_paperBinding")
    if (paper and (confirmed.get("dispatchMode") != "paper" or binding is None)
            or not paper and (confirmed.get("dispatchMode") != "shadow"
                              or getattr(validation, "capability", None) != VALIDATION_CAPABILITY)):
        return await refuse("COPILOT_CONDITIONAL_PAPER_UNAVAILABLE")

    async def still_available():
        if paper:
            return conditional_rollout_enabled(service) and await validation.available(plan)
        return scope.valid(clock()) and await validation.scope() == scope

    try:
        scope = None if paper else await validation.scope()
        if (not paper and type(scope) is not PaperObservation) or not await still_available():
            return await refuse("COPILOT_CONDITIONAL_PAPER_UNAVAILABLE")
        account = binding["nativeAccount"] if paper else scope.native_account
        if confirmed["expiresAt"] <= clock().timestamp():
            return await refuse("COPILOT_CONDITIONAL_EXPIRED")
        quote = await validation.quote(plan["contract"]["id"])
        reason, limit, boundary = safe_limit(plan, quote, clock())
        if reason is not None:
            return await refuse(reason)
        operation = confirmed["operationId"]
        frozen = plan.get("protection")
        credited_plan = {**plan, "entryPrice":str(limit), "takeProfitPrices":[plan["takeProfitPrice"]]}
        target_index, mode = 0, "fixed"
        if frozen is not None:
            credited_plan.update(entryPrice=frozen["entryPrice"], takeProfitPrices=frozen["takeProfitPrices"],
                                 partialCloseQuantity=frozen["firstTakeProfitQuantity"])
            target_index, mode = plan["targetIndex"], frozen["eeMode"]
        evidence = confirmed["_provenance"]
        value = build(credited_plan, operation, evidence, ee_mode=mode, target_index=target_index)
        protection = restore(value)
        owner = dict(package_key="copilot", package_name="copilot", metrics_owner_id="copilot-plan:" + operation)
        command = "copilot-plan:" + operation
        contract = {
            "sec_type": "FUT", "contract_id": plan["contract"]["id"], "local_symbol": plan["contract"]["localSymbol"],
            "account": account, "executionPurpose": "VALIDATION",
        }
        if not paper:
            contract.update(
                executionContext={"profileId": scope.profile_id, "accountId": scope.broker_account_id,
                                  "environment": "PAPER", "connectionEpoch": scope.connection_epoch},
                conditionalTimeInForce="IOC",
            )
        prepared = prepare_native_intent(
            credited_plan, SimpleNamespace(quantity=plan["quantity"], target_index=target_index), owner, protection,
            operation, evidence, price=float(quote.ask if plan["side"] == "buy" else quote.bid),
            entry=float(limit), kind="limit", contract=contract,
        )
        levels = prepared["intent"]["metadata"]["entrySignal"]["referenceLevels"]
        if mode == "trail_stop":
            resolved = {**plan, "protection": None,
                        "stopLossPrice": levels["copilotStop"],
                        "takeProfitPrice": levels.get("copilotPartialTarget", levels["copilotTarget"])}
            if safe_limit(resolved, quote, clock())[0] is not None:
                return await refuse("COPILOT_CONDITIONAL_NET_RR_UNAVAILABLE")
        if prepared["intent"]["intentId"] != command:
            return await refuse("COPILOT_CONDITIONAL_IDENTITY_CHANGED")
        if paper:
            decision = await validation.evaluate(binding, operation,
                                                 lambda: evaluate(service, prepared, owner, protection))
        else:
            decision = await evaluate(service, prepared, owner, protection)
        risk_at = clock()
        if decision.permitted is not True:
            return await refuse("COPILOT_CONDITIONAL_RISK_UNAVAILABLE_OR_DENIED")
        if not await still_available():
            return await refuse("COPILOT_CONDITIONAL_PAPER_SCOPE_CHANGED")
        # Check current price independently again after Risk. Never chase by
        # increasing the buy cap or decreasing the sell floor already scored.
        last_quote = await validation.quote(plan["contract"]["id"])
        reason, new_limit, current_boundary = safe_limit(plan, last_quote, clock())
        buy = plan["side"] == "buy"
        if (reason or (buy and (new_limit > limit or limit > current_boundary))
                or (not buy and (new_limit < limit or limit < current_boundary))):
            return await refuse(reason or "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY")
        if confirmed["expiresAt"] <= clock().timestamp() or not await still_available():
            return await refuse("COPILOT_CONDITIONAL_PAPER_SCOPE_CHANGED")
        retained = await service._orders_client.list_orders({"command_id": command, "page_size": 2})
        if retained.items:
            # No backfill/retry; even a real prior receipt needs original journal ownership.
            return await refuse("COPILOT_CONDITIONAL_EXISTING_COMMAND")
    except Exception:
        return await refuse("COPILOT_CONDITIONAL_PRETRADE_UNAVAILABLE")

    pending = {**confirmed, "status": "outcome_unknown", "reason": "COPILOT_CONDITIONAL_OUTCOME_UNKNOWN",
               "orderProtection": value, "_preparedNative": prepared, "entryPriceBoundary": str(boundary),
               # Fake transport never claims a real broker was contacted.
               "brokerSubmitted": False, "dispatchMode": "paper" if paper else "offline_validation"}
    # Same existing table and state consumed by native Risk active_records. The
    # full exact protection is present *before* an opening fill can be observed.
    from ati_shared_sdk.common.copilot.contracts import canonical
    await repo.execute("""UPDATE strategy_copilot_plan_executions SET state='pending',receipt_json=?
        WHERE operation_id=? AND state='conditional'""", (canonical(pending), operation))

    try:
        row = await repo.fetch_one("""SELECT state,receipt_json FROM strategy_copilot_plan_executions
            WHERE operation_id=?""", (operation,))
        if row is None or row["state"] != "pending" or row["receipt_json"] != canonical(pending):
            return pending
        if (not await still_available()
                or confirmed["expiresAt"] <= clock().timestamp()
                or not timedelta(0) <= clock() - risk_at <= timedelta(seconds=5)
                or safe_limit(plan, last_quote, clock())[0] is not None):
            return pending  # Suppress any later dispatch after terminal admission became uncertain.
        order = (await validation.submit(prepared, binding, risk_at, last_quote.observed_at)
                 if paper else await submit_native_intent(service, prepared))
    except Exception:
        return pending  # No retry based on an empty Orders read, no replay after restart.

    raw = order.model_dump(mode="python") if hasattr(order, "model_dump") else order
    if (not isinstance(raw, dict) or raw.get("command_id") != command
            or raw.get("metrics_owner_id") != owner["metrics_owner_id"]
            or raw.get("contract_fingerprint") != f"conid:{plan['contract']['id']}"
            or raw.get("account") != account or not raw.get("id")
            or (paper and (raw.get("adapter_id") != "ibkr_paper" or not raw.get("adapter_order_id")))):
        return pending
    targets = [levels[name] for name in ("copilotPartialTarget", "copilotTarget") if name in levels]
    result = {**pending, "status": "submitted", "reason": None, "order": order_snapshot(order),
              "brokerSubmitted": paper,
              "orderOutcome": raw.get("status"), "confirmedStopLossPrice": str(levels["copilotStop"]),
              "confirmedTakeProfitPrices": [str(target) for target in targets]}
    await repo.execute("""UPDATE strategy_copilot_plan_executions SET state='started',receipt_json=?
        WHERE operation_id=? AND state='pending'""", (canonical(result), operation))
    return result
