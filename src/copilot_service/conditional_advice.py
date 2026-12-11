"""Market-only plausibility filter for a short-lived Copilot recommendation."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import re
from statistics import median
from typing import Literal

from ati_shared_sdk.common.broker.contract_builder import infer_security_type
from ati_shared_sdk.common.copilot.contracts import CopilotError
from ati_shared_sdk.common.copilot.facts import numeric
from ati_shared_sdk.common.copilot.trade_plans import conditional_entry_boundary
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment
from ati_shared_sdk.common.strategy_semantics.indicators import atr_series
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds
from pydantic import BaseModel, ConfigDict, Field

from src.copilot_entry_protection import STOP_TOUCHED, TARGET_TOUCHED, touched_protection

LEGACY_POLICY = "near_term_confirmed_bars.v1"
POLICY = "near_term_atr_protection.v2"
BAR = timedelta(minutes=5)
LOOKBACK = 6
ATR_PERIOD = 14
STOP_ATR_MULTIPLE = 2
HORIZON = 2
ENTRY_ROOM_TICKS = 4
QUOTE_AGE = timedelta(seconds=30)
CLOSE_GRACE = timedelta(seconds=60)
HISTORICAL_BAR_PATH = '/market/historical'
VERIFIED_BAR_PATH = '/market/historical/verified'
COMPLETED_BAR_PATHS = {HISTORICAL_BAR_PATH, VERIFIED_BAR_PATH}
PLAN_REQUEST = re.compile(r'(交易|条件|入场|突破|跌破)\s*(计划|方案)|\b(trade|trading|entry|conditional|breakout)\s+plans?\b', re.I)
CLOSED_BARS_UNAVAILABLE = 'COPILOT_ADVICE_CLOSED_BARS_UNAVAILABLE'
FRESH_TRADE_UNAVAILABLE = 'COPILOT_ADVICE_FRESH_TRADE_UNAVAILABLE'
PROTECTION_UNAVAILABLE = 'COPILOT_ADVICE_ATR_LEVELS_UNAVAILABLE'


class ConditionalSignal(BaseModel):
    # Earlier model responses included stop and target facts. Price calculation
    # now uses the same server policy for all conditional proposals.
    model_config = ConfigDict(extra='ignore')
    id: str = Field(pattern=r'^[A-Za-z][A-Za-z0-9_]{0,31}$')
    side: Literal['buy', 'sell']
    trigger: Literal['close_break', 'close_break_retest']
    entryFact: str


def stamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("source clock must include an offset")
    return result.astimezone(timezone.utc)


@dataclass(frozen=True)
class ConditionalMarket:
    primary: dict
    latest_close: Decimal
    price: Decimal
    median_true_range: Decimal
    atr: Decimal
    cutoff: datetime
    deadline: datetime

    @property
    def budget(self):
        return self.median_true_range * HORIZON


@dataclass(frozen=True)
class ConditionalEntryWindow:
    boundary: Decimal | None
    available: Decimal
    required: Decimal | None

    @property
    def qualifies(self):
        return self.boundary is not None and self.required is not None and self.available >= self.required


def minimum_entry_room(tick):
    return ENTRY_ROOM_TICKS * numeric(str(tick)) if tick is not None else None


def conditional_entry_window(side, trigger, stop, targets, tick, minimum):
    boundary = conditional_entry_boundary(side, trigger, stop, targets, tick, minimum)
    available = abs(boundary - numeric(str(trigger))) if boundary is not None else Decimal(0)
    return ConditionalEntryWindow(boundary, available, minimum_entry_room(tick))


def atr_protection(side, trigger, atr, tick, minimum):
    """Set both protection prices from the worst permitted fill, starting with risk."""
    if tick is None or not minimum.is_finite() or minimum <= 0:
        return None
    tick = numeric(str(tick))
    if atr <= 0 or tick <= 0 or trigger % tick:
        return None
    direction = 1 if side == 'buy' else -1
    limit = trigger + direction * minimum_entry_room(tick)
    stop_ticks = (atr * STOP_ATR_MULTIPLE / tick).to_integral_value(rounding=ROUND_CEILING)
    risk = stop_ticks * tick
    stop = limit - direction * risk
    target = limit + direction * risk * minimum
    rounding = ROUND_CEILING if direction == 1 else ROUND_FLOOR
    target = (target / tick).to_integral_value(rounding=rounding) * tick
    if min(stop, limit, target) <= 0 or direction * (trigger - stop) <= 0:
        return None
    return stop, target


def conditional_chart(symbol, timeframe):
    return timeframe == '5m' and infer_security_type(symbol, None, {}) == 'FUT'


def conditional_chart_request(scope, question):
    return (bool(question) and scope.get('domain') in {'chart', 'trading'} and PLAN_REQUEST.search(question) is not None
            and conditional_chart(str(scope.get('instrument') or '').strip().upper(), scope.get('timeframe')))


def closed_bar_boundary(at):
    return at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)


def recent_closed_sequence(bars, at):
    """Require the exact consecutive five-minute slots used by plan validation."""
    window_end = stamp(bars['windowEnd'])
    rows = bars['items'][-(ATR_PERIOD + 1):]
    if (require_fixed_bar_timeframe_seconds(bars['timeframe']) != BAR.total_seconds()
            or not timedelta(0) <= at - window_end < BAR or len(rows) != ATR_PERIOD + 1):
        raise ValueError('Incomplete recent bar window')
    previous_end = previous_close = None
    ranges, highs, lows, closes = [], [], [], []
    for row in rows:
        begin = stamp(row['timestamp'])
        end = stamp(row['end']) if row.get('is_closed') is True and row.get('end') else begin + BAR
        low, high, close = (numeric(row[key]) for key in ('low', 'high', 'close'))
        if (row.get('is_closed') is False or end - begin != BAR
                or begin.minute % 5 or begin.second or begin.microsecond
                or end > window_end or not 0 < low <= close <= high
                or (previous_end is not None and begin != previous_end)):
            raise ValueError('Invalid or discontinuous recent bars')
        if previous_close is not None:
            ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
        highs.append(float(high))
        lows.append(float(low))
        closes.append(float(close))
        previous_end, previous_close = end, close
    if not timedelta(0) <= at - previous_end < BAR:
        raise ValueError('Latest closed bar is stale')
    atr = atr_series(highs, lows, closes, ATR_PERIOD)[-1]
    return window_end, previous_end, previous_close, ranges[-LOOKBACK:], numeric(atr)


def fresh_trade(quote, symbol, at):
    """Return a verified last trade for the instrument at the specified clock."""
    try:
        trade_at = stamp(quote['timestamp'])
        price = numeric(quote['price'])
        if (quote.get('symbol') == symbol and quote.get('price_source') == 'last'
                and price > 0 and timedelta(0) <= at - trade_at <= QUOTE_AGE):
            return price
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def conditional_market(context, now=None):
    """Resolve recent closed bars and a fresh last trade for a conditional plan."""
    try:
        scope = context["scope"]
        symbol = scope["instrument"].strip().upper()
        if not conditional_chart(symbol, scope['timeframe']):
            return None, "COPILOT_ADVICE_WINDOW_UNAVAILABLE"
        primary = [part for part in context["parts"] if part["kind"] == "market.bars"
                   and part["source"] == "market-data" and part["nativePath"] in COMPLETED_BAR_PATHS]
        quotes = [part for part in context["parts"] if part["kind"] == "market.price"
                  and part["source"] == "market-data" and part["nativePath"] == "/market/price/latest"]
        captured = stamp(context["capturedAt"])
        at = now or captured
        if len(primary) != 1 or primary[0]['data'].get('symbol') != symbol:
            return None, CLOSED_BARS_UNAVAILABLE
        try:
            window_end, previous_end, previous_close, ranges, atr = recent_closed_sequence(primary[0]['data'], at)
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            return None, CLOSED_BARS_UNAVAILABLE
        if len(quotes) != 1:
            return None, FRESH_TRADE_UNAVAILABLE
        quote = quotes[0]['data']
        current = fresh_trade(quote, symbol, at)
        if current is None or fresh_trade(quote, symbol, captured) is None:
            return None, FRESH_TRADE_UNAVAILABLE

        earliest = previous_end if previous_end == at else previous_end + BAR
        deadline = earliest + HORIZON * BAR + CLOSE_GRACE
        normal_range = median(ranges)
        if normal_range <= 0 or atr <= 0:
            return None, "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE"
        return ConditionalMarket(primary[0], previous_close, current, normal_range, atr, window_end, deadline), None
    except (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None, "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE"


def completed_trigger(market, facts, entry_fact):
    fact = next((fact for fact in facts if fact['id'] == entry_fact), None)
    if fact is None:
        raise ValueError('trigger fact unavailable')
    source, = fact['sources']
    root, collection, index, field = source['pointer'].split('/')
    if (root or fact['operation'] != 'value' or source['evidenceRef'] != market.primary['id']
            or collection != 'items' or not index.isascii() or not index.isdecimal()
            or field not in {'open', 'high', 'low', 'close'}):
        raise ValueError('expected a completed-bar trigger')
    row = market.primary['data']['items'][int(index)]
    bar_start = stamp(row['timestamp'])
    bar_end = stamp(row['end']) if row.get('is_closed') is True and row.get('end') else bar_start + BAR
    level = numeric(row[field])
    if (level <= 0 or row.get('is_closed') is False or bar_end - bar_start != BAR or bar_end > market.cutoff
            or ('value' in fact and numeric(fact['value']) != level)):
        raise ValueError('expected a verified completed-bar trigger')
    return level


def price_conditional(signal, facts, context, market, minimum):
    """Resolve the trigger from frozen closed-bar evidence and seal computed prices."""
    try:
        signal = ConditionalSignal.model_validate(signal)
        level = completed_trigger(market, facts, signal.entryFact)
        symbol = context['scope']['instrument'].strip().upper()
        levels = atr_protection(signal.side, level, market.atr, resolve_min_price_increment(symbol, 'FUT'), minimum)
    except (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise CopilotError('COPILOT_OUTPUT_PLAN_INVALID', 502) from None
    if levels is None:
        raise CopilotError(PROTECTION_UNAVAILABLE, 422)
    stop, target = levels
    return dict(signal.model_dump(), symbol=symbol, timeframe='5m', entryPrice=format(level.normalize(), 'f'),
                stopLossPrice=format(stop.normalize(), 'f'), takeProfitPrices=[format(target.normalize(), 'f')],
                atr=format(market.atr, 'f'))


def near_term(plans, context, now=None, *, facts=None, diagnostics=None, forming_bar=None, market=None):
    """Return a server-authored deadline or the reason to withhold the plan."""
    if market is None:
        market, reason = conditional_market(context, now)
        if reason is not None:
            return reason, None
    try:
        for plan in plans:
            level = completed_trigger(market, facts or [], plan['entryFact'])
            direction = 1 if plan["side"] == "buy" else -1
            stop = numeric(plan['stopLossPrice'])
            target = min(map(numeric, plan['takeProfitPrices']), key=lambda price: direction * price)
            low = high = market.price
            bar_start = None
            if forming_bar is not None:
                started = stamp(forming_bar['timestamp'])
                if started <= (now or stamp(context['capturedAt'])) < started + BAR:
                    low, high = numeric(forming_bar['low']), numeric(forming_bar['high'])
                    bar_start = started
            touched = touched_protection(plan['side'], market.price, market.price, stop, target)
            if touched is None:
                touched = touched_protection(plan['side'], low, high, stop, target)
            else:
                bar_start = None
                low = high = market.price
            if touched:
                use_high = (touched == 'target') == (direction == 1)
                if diagnostics is not None:
                    diagnostics.update(side=plan['side'], level=level, invalidated=touched,
                                       threshold=stop if touched == 'stop' else target,
                                       observed=high if use_high else low, bar_start=bar_start,
                                       source='forming' if bar_start else 'trade', field='high' if use_high else 'low')
                return (STOP_TOUCHED if touched == 'stop' else TARGET_TOUCHED), None
            distance = abs(level - market.price)
            # A live print beyond the threshold is not a closed-bar break.
            if (level - market.latest_close) * direction < 0:
                if diagnostics is not None:
                    diagnostics.update(side=plan['side'], level=level, close=market.latest_close)
                return "COPILOT_ADVICE_TRIGGER_ALREADY_PASSED", None
            if distance > market.budget:
                if diagnostics is not None:
                    diagnostics.update(side=plan['side'], level=level, price=market.price,
                                       distance=distance, budget=market.budget)
                return "COPILOT_ADVICE_TRIGGER_TOO_FAR", None
        return None, market.deadline.timestamp()
    except (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError):
        return "COPILOT_ADVICE_MARKET_EVIDENCE_UNAVAILABLE", None
