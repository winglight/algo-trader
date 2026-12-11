"""Suggest evidence-backed breakout setups while the trigger is still pending."""

from ati_shared_sdk.common.copilot.facts import numeric
from ati_shared_sdk.common.copilot.trade_plans import MINIMUM_RECOMMENDATION_REWARD_RISK
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment

from .chart_live import current_chart_bar
from .conditional_advice import STOP_TOO_CLOSE, conditional_entry_window, stamp
from .hold_rationale import LOOKBACK, closed_bars, swing_points


def nearby_candidates(context, market, *, rejected=None, minimum_reward_risk=MINIMUM_RECOMMENDATION_REWARD_RISK):
    scope = context['scope']
    bars, _ = closed_bars(market.primary, scope['instrument'].strip().upper(), scope['timeframe'],
                          stamp(context['capturedAt']), limit=64, continuous=True)
    if len(bars) < 3:
        return []
    lows, highs = swing_points(bars)
    current_part = current_chart_bar(context)
    current = current_part['data'] if current_part else None
    recent_start = bars[-LOOKBACK].index if len(bars) >= LOOKBACK else bars[0].index
    latest = bars[-1]
    rejected = rejected if rejected is not None else {}
    rows = market.primary['data']['items']
    tick = resolve_min_price_increment(scope['instrument'], 'FUT')

    candidates = []
    for side, levels, stops, trigger_field, stop_field, sign in (
        ('buy', highs, lows, 'high', 'low', 1),
        ('sell', lows, highs, 'low', 'high', -1),
    ):
        failures = rejected.setdefault(side, {})
        projected_price = sign * market.price
        intrabar_extreme = min(projected_price, sign * numeric(current[stop_field])) if current else projected_price
        intrabar_target = max(projected_price, sign * numeric(current[trigger_field])) if current else projected_price
        entries = levels
        if sign * getattr(latest, trigger_field) > sign * getattr(bars[-2], trigger_field):
            # A newly extended high/low is already observable at the close.
            # It can be monitored without first waiting for a right-hand bar.
            entries = [*levels, latest]
        for entry in sorted(entries, key=lambda bar: (abs(getattr(bar, trigger_field) - market.price), -bar.index)):
            if entry.index < recent_start:
                continue
            level = getattr(entry, trigger_field)
            threshold = sign * level
            passed = next((bar for bar in reversed(bars) if bar.index > entry.index and sign * bar.close > threshold), None)
            if passed is not None:
                failures.setdefault('COPILOT_ADVICE_TRIGGER_ALREADY_PASSED', dict(
                    level=level, close=passed.close, bar_start=stamp(rows[passed.index]['timestamp'])))
                continue
            distance = abs(threshold - projected_price)
            if distance > market.budget:
                failures.setdefault('COPILOT_ADVICE_TRIGGER_TOO_FAR', dict(
                    level=level, price=market.price, distance=distance, budget=market.budget))
                continue
            stop = next((bar for bar in reversed(stops) if entry is latest or bar.index > entry.index), None)
            stop_level = getattr(stop, stop_field) if stop is not None else None
            if stop_level is None or sign * stop_level >= threshold:
                failures.setdefault('COPILOT_ADVICE_NO_STRUCTURAL_STOP', dict(
                    level=level, stop=stop_level, later_swing_required=entry is not latest))
                continue
            # Use the nearest verified obstacle beyond the trigger, even if a
            # more distant level would give a better ratio.
            target = min((bar for bar in levels if bar.index < entry.index
                          and sign * getattr(bar, trigger_field) > threshold),
                         key=lambda bar: sign * getattr(bar, trigger_field), default=None)
            stop_price = sign * stop_level
            crossed_stop = next((bar for bar in reversed(bars)
                                 if bar.index > stop.index and sign * getattr(bar, stop_field) < stop_price), None)
            if stop_price >= intrabar_extreme or crossed_stop is not None:
                if stop_price >= intrabar_extreme:
                    observed = sign * intrabar_extreme
                    source = 'forming' if current and numeric(current[stop_field]) == observed else 'trade'
                    bar_start = stamp(current['timestamp']) if source == 'forming' else None
                else:
                    observed = getattr(crossed_stop, stop_field)
                    source = 'closed'
                    bar_start = stamp(rows[crossed_stop.index]['timestamp'])
                failures.setdefault('COPILOT_ADVICE_INVALIDATED_STRUCTURE', dict(
                    level=level, invalidated='stop', threshold=stop_level, observed=observed,
                    source=source, bar_start=bar_start, field=stop_field, target_missing=target is None))
                continue
            if target is None:
                failures.setdefault('COPILOT_ADVICE_NO_STRUCTURAL_TARGET', dict(level=level))
                continue
            target_level = getattr(target, trigger_field)
            if sign * target_level <= intrabar_target:
                observed = sign * intrabar_target
                source = 'forming' if current and numeric(current[trigger_field]) == observed else 'trade'
                failures.setdefault('COPILOT_ADVICE_INVALIDATED_STRUCTURE', dict(
                    level=level, invalidated='target', threshold=target_level, observed=observed, source=source,
                    bar_start=stamp(current['timestamp']) if source == 'forming' else None, field=trigger_field))
                continue
            reward = sign * target_level - threshold
            risk = threshold - stop_price
            if risk < market.median_true_range:
                failures.setdefault(STOP_TOO_CLOSE, dict(level=level, stop=stop_level,
                                                          risk=risk, required=market.median_true_range))
                continue
            if reward < risk * minimum_reward_risk:
                previous = failures.get('COPILOT_OUTPUT_PLAN_QUALITY')
                if previous is None or reward * previous['risk'] > previous['reward'] * risk:
                    failures['COPILOT_OUTPUT_PLAN_QUALITY'] = dict(level=level, risk=risk, reward=reward)
                continue
            window = conditional_entry_window(side, level, stop_level, [target_level], tick, minimum_reward_risk)
            if not window.qualifies:
                failures.setdefault('COPILOT_ADVICE_NO_ENTRY_ROOM', dict(level=level, available=window.available, required=window.required))
                continue
            fields = (('entry', entry, trigger_field), ('stop', stop, stop_field), ('target', target, trigger_field))
            facts = [dict(id=side + '_' + key, label=key, operation='value', sources=[
                dict(evidenceRef=market.primary['id'], pointer=f'/items/{bar.index}/{field}')])
                     for key, bar, field in fields]
            candidates.append(dict(proposal=dict(id=side + '_breakout', side=side, trigger='close_break',
                                                 entryFact=facts[0]['id'], stopFact=facts[1]['id'], targetFacts=[facts[2]['id']]),
                                   facts=facts, distanceFromTrade=str(distance),
                                   entryPriceBoundary=format(window.boundary.normalize(), 'f'),
                                   entryRoomPoints=format(window.available.normalize(), 'f')))
            break
    return candidates
