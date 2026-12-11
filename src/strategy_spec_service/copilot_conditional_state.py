"""Advance conditional entries with qualified finalized bars or native trades."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from src.copilot_entry_protection import touched_protection

from .copilot_automation_contract import REVIEW_GRACE

UTC = timezone.utc
BAR = timedelta(minutes=5)
MAX_FINAL_EVENT_AGE = timedelta(seconds=60)
MAX_LIVE_TRADE_AGE = timedelta(seconds=5)
MAX_RETEST_BARS = 3
TOUCH_STATES = frozenset({"waiting_touch", "waiting_review"})
LIVE_STATES = TOUCH_STATES | {"waiting_entry"}
ACTIVE = LIVE_STATES | {"waiting_breakout", "waiting_retest", "waiting_data_review"}
EXIT_TOUCHED = "COPILOT_CONDITIONAL_EXIT_LEVEL_ALREADY_TOUCHED"
TRADE_GAP = "COPILOT_CONDITIONAL_TRADE_GAP_UNVERIFIED"


def from_iso(value):
    if not isinstance(value, str):
        raise ValueError("timestamp required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("offset required")
    return parsed.astimezone(UTC)


def amount(value):
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError("positive finite price required")
    return result


@dataclass(frozen=True)
class FinalBar:
    symbol: str
    contract_id: int
    local_symbol: str
    subscription_id: str
    start: datetime
    end: datetime
    low: Decimal
    high: Decimal
    close: Decimal

    @classmethod
    def from_confirmed_event(cls, payload):
        if (not isinstance(payload, dict) or payload.get("schemaVersion") != "market.confirmed-close.v1"
                or payload.get("isClosed") is not True or payload.get("timeframe") != "5m"):
            raise ValueError("unsupported event")
        identity = payload.get("contractId")
        symbol, local_symbol = payload.get("symbol"), payload.get("localSymbol")
        subscription_id = payload.get("subscriptionId")
        if (type(identity) is not int or identity <= 0 or not isinstance(symbol, str)
                or not symbol or not isinstance(local_symbol, str) or not local_symbol
                or not isinstance(subscription_id, str) or not subscription_id):
            raise ValueError("exact source required")
        start, end = from_iso(payload["start"]), from_iso(payload["end"])
        if end - start != BAR or end.second or end.microsecond or end.minute % 5:
            raise ValueError("invalid 5 minute slot")
        low, high, close = (amount(payload[name]) for name in ("low", "high", "close"))
        if not low <= close <= high:
            raise ValueError("invalid OHLC")
        return cls(symbol, identity, local_symbol, subscription_id, start, end, low, high, close)


@dataclass(frozen=True)
class LiveTrade:
    time: datetime
    price: Decimal

    @classmethod
    def from_native(cls, payload):
        if (not isinstance(payload, dict) or payload.get("past_limit") not in (False, None)
                or payload.get("unreported") not in (False, None)):
            raise ValueError("reported native trade required")
        amount(payload["size"])
        return cls(from_iso(payload["time"]), amount(payload["price"]))


def first_target(plan):
    protection = plan.get("protection") or {}
    if protection.get("firstTakeProfitQuantity"):
        return protection["takeProfitPrices"][0]
    return plan["takeProfitPrice"]


def matches_source(plan, bar):
    return (
        bar.symbol == plan["symbol"] and bar.contract_id == plan["contract"]["id"]
        and bar.local_symbol == plan["contract"]["localSymbol"]
        and bar.subscription_id == plan["sourceSubscriptionId"]
    )


def entry_cap(plan):
    price = amount(plan["entryPriceBoundary"])
    if price % amount(plan["tickSize"]):
        raise ValueError("reviewed entry must be aligned to the native tick")
    stop, target = amount(plan["stopLossPrice"]), amount(first_target(plan))
    long = plan["side"] == "buy"
    if not (stop < price < target if long else target < price < stop):
        raise ValueError("reviewed entry is outside the protective limits")
    return price


def cap_allows_trigger(plan):
    cap, trigger = entry_cap(plan), amount(plan["breakoutPrice"])
    return cap > trigger if plan["side"] == "buy" else cap < trigger


def release_price(plan, bar, now):
    """Use only the final traded close already proving the trigger, never a bid/ask."""
    if not matches_source(plan, bar) or not timedelta(0) <= now - bar.end <= MAX_FINAL_EVENT_AGE:
        return "COPILOT_CONDITIONAL_BAR_STALE", None
    try:
        cap = entry_cap(plan)
    except (ValueError, ArithmeticError):
        return "COPILOT_CONDITIONAL_PRICE_BOUNDARY_UNAVAILABLE", None
    if (plan["side"] == "buy" and bar.close > cap) or (plan["side"] == "sell" and bar.close < cap):
        return "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY", None
    return None, cap


def live_release_price(receipt, trade, now):
    if (not timedelta(0) <= now - trade.time <= MAX_LIVE_TRADE_AGE
            or trade.time <= from_iso(receipt["liveEntrySince"])):
        return "COPILOT_CONDITIONAL_TRADE_STALE", None
    plan = receipt["conditionalPlan"]
    try:
        cap = entry_cap(plan)
        trigger, stop, target = (amount(value) for value in
                                 (plan["breakoutPrice"], plan["stopLossPrice"], first_target(plan)))
    except (ValueError, ArithmeticError):
        return "COPILOT_CONDITIONAL_PRICE_BOUNDARY_UNAVAILABLE", None
    price = trade.price
    long = plan["side"] == "buy"
    if touched_protection(plan["side"], price, price, stop, target):
        return "COPILOT_CONDITIONAL_EXIT_LEVEL_ALREADY_TOUCHED", None
    if plan.get("trigger") == "immediate":
        allowed = price <= cap if long else price >= cap
    else:
        allowed = trigger < price <= cap if long else cap <= price < trigger
    if not allowed:
        return "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY", None
    return None, cap


def terminal(receipt, status, reason):
    return {**receipt, "status": status, "reason": reason, "revision": receipt["revision"] + 1}


def expire(receipt, now):
    if receipt["status"] in ACTIVE and now.timestamp() >= receipt["expiresAt"]:
        reason = {"waiting_review": "COPILOT_CONDITIONAL_TOUCH_REVIEW_EXPIRED", "waiting_data_review": TRADE_GAP,
                  "waiting_touch": "COPILOT_CONDITIONAL_ENTRY_NOT_TOUCHED"}.get(
                      receipt["status"], "COPILOT_CONDITIONAL_EXPIRED")
        return terminal(receipt, "expired", reason)
    return receipt


def confirmed_setup(advanced):
    return {**advanced, "status": "setup_confirmed", "setupConfirmed": True, "reason": None}


def next_touch_review(anchor, interval, after):
    """The next scheduled slot, strictly after the first observed touch."""
    return anchor + max(0, (after - anchor) // interval + 1) * interval


def defer_unverified_trade_gap(receipt, now):
    review = receipt.get("reviewAt")
    if review is None:
        review = next_touch_review(receipt["reviewAnchorAt"], receipt["reviewIntervalSeconds"], now.timestamp())
    deadline = min(receipt["expiresAt"], review + REVIEW_GRACE.total_seconds())
    result = terminal(receipt, "waiting_data_review", TRADE_GAP)
    return {**result, "reviewAt": review if review < deadline else None, "expiresAt": deadline}


def touch_review_protection(plan, price):
    touched = touched_protection("sell", price, price, amount(plan["stopLossPrice"]), amount(first_target(plan)))
    return {"stop": "COPILOT_CONDITIONAL_PRE_ENTRY_STOP_TOUCHED",
            "target": "COPILOT_CONDITIONAL_PRE_ENTRY_TARGET_TOUCHED"}.get(touched)


def touch_review_release_price(receipt, trade, now):
    if (not timedelta(0) <= now - trade.time <= MAX_LIVE_TRADE_AGE
            or not receipt["reviewAt"] <= trade.time.timestamp() <= now.timestamp() < receipt["expiresAt"]):
        return "COPILOT_CONDITIONAL_TOUCH_REVIEW_EXPIRED", None
    plan = receipt["conditionalPlan"]
    if reason := touch_review_protection(plan, trade.price):
        return reason, None
    if trade.price <= amount(plan["breakoutPrice"]):
        return "COPILOT_CONDITIONAL_TOUCH_REVIEW_NO_REBOUND", None
    return None, trade.price


def observe_touch_review(receipt, trade, now):
    expired = expire(receipt, now)
    if expired is not receipt or receipt["status"] not in TOUCH_STATES:
        return expired
    if (not timedelta(0) <= now - trade.time <= MAX_LIVE_TRADE_AGE
            or trade.time.timestamp() <= receipt["armedAt"]):
        return receipt
    plan = receipt["conditionalPlan"]
    if reason := touch_review_protection(plan, trade.price):
        return terminal(receipt, "invalidated", reason)
    if receipt["status"] == "waiting_touch":
        if trade.price > amount(plan["breakoutPrice"]):
            return receipt
        review = next_touch_review(receipt["reviewAnchorAt"], receipt["reviewIntervalSeconds"], trade.time.timestamp())
        cutoff = min(receipt["expiresAt"], review + REVIEW_GRACE.total_seconds())
        if review >= cutoff or now.timestamp() >= cutoff:
            return terminal(receipt, "expired", "COPILOT_CONDITIONAL_TOUCH_REVIEW_EXPIRED")
        return dict(receipt, status="waiting_review", touchAt=trade.time.isoformat(), touchPrice=str(trade.price),
                    reviewAt=review, expiresAt=cutoff, revision=receipt["revision"] + 1)
    if trade.time.timestamp() < receipt["reviewAt"]:
        return receipt
    reason, _ = touch_review_release_price(receipt, trade, now)
    if reason is not None:
        return terminal(receipt, "invalidated", reason)
    return dict(receipt, setupConfirmed=True, revision=receipt["revision"] + 1)


def step(receipt, bar, now):
    """Accept a single exact, fresh finalized slot. Return original object on no-op."""
    expired = expire(receipt, now)
    if expired is not receipt or receipt["status"] not in ACTIVE or receipt["status"] in TOUCH_STATES | {"waiting_data_review"}:
        return expired
    plan = receipt["conditionalPlan"]
    if not matches_source(plan, bar):
        return receipt
    if not timedelta(0) <= now - bar.end <= MAX_FINAL_EVENT_AGE:
        return receipt
    last_close = receipt.get("lastEligibleCloseAt", receipt["expiresAt"])
    if bar.start.timestamp() < receipt["armedAt"] or bar.end.timestamp() > last_close:
        return receipt
    previous = from_iso(receipt["lastBarEnd"]) if receipt.get("lastBarEnd") else None
    if previous is not None and bar.end <= previous:
        return receipt
    expected_start = previous
    if expected_start is None:
        try:
            expected_start = from_iso(receipt["firstEligibleBarStart"])
        except (KeyError, ValueError):
            return terminal(receipt, "invalidated", "COPILOT_CONDITIONAL_BAR_CLOCK_UNKNOWN")
    if bar.start < expected_start:
        return receipt
    if bar.start != expected_start:
        return terminal(receipt, "invalidated", "COPILOT_CONDITIONAL_BAR_GAP")
    long = plan["side"] == "buy"
    threshold, stop, target = amount(plan["breakoutPrice"]), amount(plan["stopLossPrice"]), amount(first_target(plan))
    advanced = {
        **receipt,
        "lastBarEnd": bar.end.isoformat(),
        "lastBarClosePrice": format(bar.close, "f"),
        "revision": receipt["revision"] + 1,
    }
    if touched_protection(plan["side"], bar.low, bar.high, stop, target):
        return {**advanced, "status": "invalidated", "reason": "COPILOT_CONDITIONAL_EXIT_LEVEL_ALREADY_TOUCHED"}
    if receipt["status"] == "waiting_entry":
        return advanced
    beyond = bar.close > threshold if long else bar.close < threshold
    if receipt["status"] == "waiting_breakout":
        if beyond:
            advanced["breakoutBarEnd"] = bar.end.isoformat()
            if plan.get("trigger") == "close_break":
                return confirmed_setup(advanced)
            return {**advanced, "status": "waiting_retest"}
        return advanced
    bars_waited = receipt["barsWaited"] + 1
    advanced["barsWaited"] = bars_waited
    touched = bar.low <= threshold if long else bar.high >= threshold
    if touched and not beyond:
        return {**advanced, "status": "invalidated", "reason": "COPILOT_CONDITIONAL_RETEST_FAILED"}
    if touched:
        return confirmed_setup(advanced)
    if bars_waited >= MAX_RETEST_BARS:
        return {**advanced, "status": "expired", "reason": "COPILOT_CONDITIONAL_RETEST_TIMEOUT"}
    return advanced
