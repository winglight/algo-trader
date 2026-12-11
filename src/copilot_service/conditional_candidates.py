"""Suggest evidenced breakout triggers with server-calculated protection."""

from ati_shared_sdk.common.copilot.trade_plans import MINIMUM_RECOMMENDATION_REWARD_RISK
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment

from .chart_live import current_chart_bar
from .conditional_advice import PROTECTION_UNAVAILABLE, atr_protection, conditional_entry_window, near_term, stamp
from .hold_rationale import LOOKBACK, closed_bars, swing_points


def nearby_candidates(context, market, *, rejected=None, minimum_reward_risk=MINIMUM_RECOMMENDATION_REWARD_RISK):
    scope = context['scope']
    captured = stamp(context['capturedAt'])
    bars, _ = closed_bars(market.primary, scope['instrument'].strip().upper(), scope['timeframe'],
                          captured, limit=64, continuous=True)
    if len(bars) < 3:
        return []
    lows, highs = swing_points(bars)
    forming = current_chart_bar(context)
    recent_start = bars[-LOOKBACK].index if len(bars) >= LOOKBACK else bars[0].index
    latest = bars[-1]
    rejected = rejected if rejected is not None else {}
    rows = market.primary['data']['items']
    tick = resolve_min_price_increment(scope['instrument'], 'FUT')

    candidates = []
    for side, levels, field, sign in (('buy', highs, 'high', 1), ('sell', lows, 'low', -1)):
        failures = rejected.setdefault(side, {})
        if sign * getattr(latest, field) > sign * getattr(bars[-2], field):
            levels = [*levels, latest]
        for entry in sorted(levels, key=lambda bar: (abs(getattr(bar, field) - market.price), -bar.index)):
            if entry.index < recent_start:
                continue
            level = getattr(entry, field)
            passed = next((bar for bar in reversed(bars) if bar.index > entry.index and sign * bar.close > sign * level), None)
            if passed is not None:
                failures.setdefault('COPILOT_ADVICE_TRIGGER_ALREADY_PASSED', dict(
                    level=level, close=passed.close, bar_start=stamp(rows[passed.index]['timestamp'])))
                continue
            protection = atr_protection(side, level, market.atr, tick, minimum_reward_risk)
            if protection is None:
                failures.setdefault(PROTECTION_UNAVAILABLE, dict(level=level))
                continue
            stop, target = protection
            fact = dict(id=side + '_entry', label='entry', operation='value', sources=[
                dict(evidenceRef=market.primary['id'], pointer=f'/items/{entry.index}/{field}')])
            signal = dict(id=side + '_breakout', side=side, trigger='close_break', entryFact=fact['id'])
            details = {}
            reason, _ = near_term([dict(signal, entryPrice=str(level), stopLossPrice=str(stop), takeProfitPrices=[str(target)])],
                                  context, captured, facts=[fact], diagnostics=details,
                                  forming_bar=forming['data'] if forming else None, market=market)
            if reason:
                failures.setdefault(reason, details or dict(level=level))
                continue
            window = conditional_entry_window(side, level, stop, [target], tick, minimum_reward_risk)
            if not window.qualifies:
                failures.setdefault(PROTECTION_UNAVAILABLE, dict(level=level))
                continue
            candidates.append(dict(proposal=signal, facts=[fact], distanceFromTrade=str(abs(level - market.price)),
                                   stopLossPrice=format(stop.normalize(), 'f'), takeProfitPrice=format(target.normalize(), 'f'),
                                   entryPriceBoundary=format(window.boundary.normalize(), 'f'),
                                   entryRoomPoints=format(window.available.normalize(), 'f')))
            break
    return candidates
