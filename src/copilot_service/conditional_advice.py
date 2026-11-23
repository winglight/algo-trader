"""Market-only plausibility filter for a short-lived Copilot recommendation."""
from datetime import datetime, time, timedelta, timezone
from statistics import median
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.broker.contract_builder import infer_security_type
from ati_shared_sdk.common.copilot.facts import numeric
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds

POLICY = "near_term_confirmed_bars.v1"
BAR = timedelta(minutes=5)
LOOKBACK = 6
HORIZON = 2
QUOTE_AGE = timedelta(seconds=30)
CLOSE_GRACE = timedelta(seconds=60)
NY = ZoneInfo("America/New_York")


def stamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("source clock must include an offset")
    return result.astimezone(timezone.utc)


def near_term(plans, context, now=None, *, facts=None, diagnostics=None):
    """Return a reason or a server-authored deadline; this is not a forecast."""
    try:
        scope = context["scope"]
        symbol = scope["instrument"].strip().upper()
        if (scope["timeframe"] != "5m"
                or infer_security_type(symbol, None, {}) != "FUT"):
            return "COPILOT_ADVICE_WINDOW_UNAVAILABLE", None
        primary = [part for part in context["parts"] if part["kind"] == "market.bars"
                   and part["source"] == "market-data" and part["nativePath"] == "/market/historical"]
        quotes = [part for part in context["parts"] if part["kind"] == "market.price"
                  and part["source"] == "market-data" and part["nativePath"] == "/market/price/latest"]
        if len(primary) != 1 or len(quotes) != 1:
            return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None
        bars, quote = primary[0]["data"], quotes[0]["data"]
        captured = stamp(context["capturedAt"])
        at = now or captured
        quote_at = stamp(quote["timestamp"])
        window_end = stamp(bars["windowEnd"])
        if (quote.get("symbol") != symbol or bars.get("symbol") != symbol
                or quote.get("price_source") != "last"
                or require_fixed_bar_timeframe_seconds(bars["timeframe"]) != BAR.total_seconds()
                or not timedelta(0) <= captured - quote_at <= QUOTE_AGE
                or not timedelta(0) <= at - quote_at <= QUOTE_AGE
                or not timedelta(0) <= at - window_end < BAR):
            return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None

        local = at.astimezone(NY)
        start = datetime.combine(local.date(), time(9, 30), NY)
        stop = datetime.combine(local.date(), time(11, 30), NY)
        rows = bars["items"][-(LOOKBACK + 1):]
        if len(rows) != LOOKBACK + 1:
            return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None
        previous_end = previous_close = None
        ranges = []
        for row in rows:
            begin = stamp(row["timestamp"])
            end = stamp(row["end"]) if row.get("is_closed") is True and row.get("end") else begin + BAR
            low, high, close = (numeric(row[key]) for key in ("low", "high", "close"))
            if (row.get("is_closed") is False or end - begin != BAR
                    or begin.minute % 5 or begin.second or begin.microsecond
                    or end > window_end or not 0 < low <= close <= high
                    or (previous_end is not None and begin != previous_end)):
                return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None
            if previous_close is not None:
                ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
            previous_end, previous_close = end, close
        if not timedelta(0) <= at - previous_end < BAR:
            return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None

        earliest = previous_end if previous_end == at else previous_end + BAR
        deadline = min(stop, earliest + HORIZON * BAR + CLOSE_GRACE)
        if local.weekday() >= 5 or not start <= local < stop:
            return "COPILOT_ADVICE_WINDOW_UNAVAILABLE", None
        normal_range = median(ranges)
        current = numeric(quote["price"])
        if normal_range <= 0 or current <= 0:
            return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None
        for plan in plans:
            fact = next((fact for fact in (facts or []) if fact["id"] == plan["entryFact"]), None)
            if (not fact or fact["operation"] != "value" or len(fact["sources"]) != 1
                    or fact["sources"][0]["evidenceRef"] != primary[0]["id"]):
                return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None
            path = fact["sources"][0]["pointer"].split("/")
            if len(path) != 4 or path[1] != "items" or path[3] not in {"open", "high", "low", "close"}:
                return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None
            # A same-day observed level can be valid even when it was formed
            # before the last six bars; its distance is checked separately.
            level_bar = bars["items"][int(path[2])]
            level_label = stamp(level_bar["timestamp"])
            level_end = stamp(level_bar["end"]) if level_bar.get("is_closed") is True and level_bar.get("end") else level_label + BAR
            if (level_bar.get("is_closed") is False or level_end - level_label != BAR
                    or level_end > window_end or level_label.astimezone(NY).date() != local.date()):
                return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None
            steps = HORIZON if plan["trigger"] == "close_break_retest" else 1
            if earliest + steps * BAR >= deadline:
                return "COPILOT_ADVICE_WINDOW_UNAVAILABLE", None
            level = numeric(plan["entryPrice"])
            direction = 1 if plan["side"] == "buy" else -1
            distance = abs(level - current)
            # A live print beyond the threshold is not a closed-bar break.
            if (level - previous_close) * direction < 0:
                return "COPILOT_ADVICE_TRIGGER_ALREADY_PASSED", None
            if distance > normal_range * HORIZON:
                if diagnostics is not None:
                    diagnostics.update(distance=distance, budget=normal_range * HORIZON)
                return "COPILOT_ADVICE_TRIGGER_TOO_FAR", None
        return None, deadline.timestamp()
    except (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError):
        return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None
