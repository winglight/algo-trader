"""Frozen, non-executing conditional plan state machine and price checks."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from zoneinfo import ZoneInfo

UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")
BAR = timedelta(minutes=5)
MAX_FINAL_EVENT_AGE = timedelta(seconds=60)
MAX_QUOTE_AGE = timedelta(seconds=5)
MINIMUM_NET_RR = Decimal("2")
MAX_RETEST_BARS = 3
ACTIVE = frozenset({"waiting_breakout", "waiting_retest"})
SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(11, 30)


def from_iso(value):
    if not isinstance(value, str):
        raise ValueError("timestamp required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("offset required")
    return parsed.astimezone(UTC)


def session_window(now):
    day = now.astimezone(NEW_YORK).date()
    return (datetime.combine(day, SESSION_OPEN, NEW_YORK).astimezone(UTC),
            datetime.combine(day, SESSION_CLOSE, NEW_YORK).astimezone(UTC))


def amount(value):
    result = Decimal(str(value))
    if not result.is_finite() or result <= 0:
        raise ValueError("positive finite price required")
    return result


def price_boundary(side, stop, target, cost, tick):
    """Worst fill still meeting minimum net RR, with same all-in cost on each outcome."""
    stop, target, tick = amount(stop), amount(target), amount(tick)
    cost = Decimal(str(cost))
    if (side not in {"buy", "sell"} or not cost.is_finite() or cost < 0
            or (side == "buy" and stop >= target) or (side == "sell" and stop <= target)):
        raise ValueError("invalid cost or plan")
    sign = Decimal(1 if side == "buy" else -1)
    boundary = (target + MINIMUM_NET_RR * stop - sign * (1 + MINIMUM_NET_RR) * cost) / (1 + MINIMUM_NET_RR)
    boundary = (boundary / tick).to_integral_value(
        rounding=ROUND_FLOOR if sign > 0 else ROUND_CEILING
    ) * tick
    if (boundary - stop) * sign <= 0 or (target - boundary) * sign <= 0:
        raise ValueError("no valid price boundary")
    return boundary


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
class QuoteEvidence:
    contract_id: int
    observed_at: datetime
    bid: Decimal
    ask: Decimal
    round_trip_cost_points: Decimal


def first_target(plan):
    protection = plan.get("protection") or {}
    if protection.get("firstTakeProfitQuantity"):
        return protection["takeProfitPrices"][0]
    return plan["takeProfitPrice"]


def validate_entry(plan, quote, risk_approved, now):
    """A quote/check is never permission to place an order; this returns only price evidence."""
    if quote is None:
        return "COPILOT_CONDITIONAL_QUOTE_UNAVAILABLE", None
    if (quote.contract_id != plan["contract"]["id"] or quote.observed_at.tzinfo is None
            or not timedelta(0) <= now - quote.observed_at <= MAX_QUOTE_AGE):
        return "COPILOT_CONDITIONAL_QUOTE_STALE", None
    try:
        bid, ask = amount(quote.bid), amount(quote.ask)
        if bid > ask:
            raise ValueError
        stop, target = amount(plan["stopLossPrice"]), amount(first_target(plan))
        boundary = price_boundary(plan["side"], stop, target, quote.round_trip_cost_points, plan["tickSize"])
    except (ValueError, ArithmeticError):
        return "COPILOT_CONDITIONAL_NET_RR_UNAVAILABLE", None
    if plan["side"] == "buy":
        allowed = stop < ask <= boundary < target
    else:
        allowed = target < boundary <= bid < stop
    if not allowed:
        return "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY", boundary
    if risk_approved is not True:
        return "COPILOT_CONDITIONAL_RISK_UNAVAILABLE_OR_DENIED", boundary
    return None, boundary


def terminal(receipt, status, reason):
    return {**receipt, "status": status, "reason": reason, "revision": receipt["revision"] + 1}


def expire(receipt, now):
    if receipt["status"] in ACTIVE and now.timestamp() >= receipt["expiresAt"]:
        return terminal(receipt, "expired", "COPILOT_CONDITIONAL_EXPIRED")
    return receipt


def confirmed_setup(advanced, plan, now):
    # The listener can use a trusted handoff; nothing dispatches by default.
    reason, _ = validate_entry(plan, None, None, now)
    return {**advanced, "status": "invalidated", "setupConfirmed": True, "reason": reason}


def step(receipt, bar, now):
    """Accept a single exact, fresh finalized slot. Return original object on no-op."""
    expired = expire(receipt, now)
    if expired is not receipt or receipt["status"] not in ACTIVE:
        return expired
    plan = receipt["conditionalPlan"]
    if (bar.symbol != plan["symbol"] or bar.contract_id != plan["contract"]["id"]
            or bar.local_symbol != plan["contract"]["localSymbol"]
            or bar.subscription_id != plan["sourceSubscriptionId"]):
        return receipt
    if not timedelta(0) <= now - bar.end <= MAX_FINAL_EVENT_AGE:
        return receipt
    session_start = from_iso(plan["session"]["startsAt"])
    session_end = from_iso(plan["session"]["endsAt"])
    if (bar.start < session_start or bar.end > session_end
            or bar.start.timestamp() < receipt["armedAt"] or bar.end.timestamp() > receipt["expiresAt"]):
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
    advanced = {**receipt, "lastBarEnd": bar.end.isoformat(), "revision": receipt["revision"] + 1}
    exit_touched = (bar.low <= stop or bar.high >= target) if long else (bar.high >= stop or bar.low <= target)
    if exit_touched:
        return {**advanced, "status": "invalidated", "reason": "COPILOT_CONDITIONAL_EXIT_LEVEL_ALREADY_TOUCHED"}
    beyond = bar.close > threshold if long else bar.close < threshold
    if receipt["status"] == "waiting_breakout":
        if beyond:
            advanced["breakoutBarEnd"] = bar.end.isoformat()
            if plan.get("trigger") == "close_break":
                return confirmed_setup(advanced, plan, now)
            return {**advanced, "status": "waiting_retest"}
        return advanced
    bars_waited = receipt["barsWaited"] + 1
    advanced["barsWaited"] = bars_waited
    touched = bar.low <= threshold if long else bar.high >= threshold
    if touched and not beyond:
        return {**advanced, "status": "invalidated", "reason": "COPILOT_CONDITIONAL_RETEST_FAILED"}
    if touched:
        return confirmed_setup(advanced, plan, now)
    if bars_waited >= MAX_RETEST_BARS:
        return {**advanced, "status": "expired", "reason": "COPILOT_CONDITIONAL_RETEST_TIMEOUT"}
    return advanced
