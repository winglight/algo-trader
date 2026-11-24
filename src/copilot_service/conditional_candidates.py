"""Suggest evidence-backed breakout setups while the trigger is still pending."""

from ati_shared_sdk.common.copilot.facts import numeric
from ati_shared_sdk.common.copilot.trade_plans import MINIMUM_RECOMMENDATION_REWARD_RISK

from .chart_live import current_chart_bar
from .conditional_advice import stamp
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

    candidates = []
    for side, levels, stops, trigger_field, stop_field, sign in (
        ('buy', highs, lows, 'high', 'low', 1),
        ('sell', lows, highs, 'low', 'high', -1),
    ):
        projected_price = sign * market.price
        intrabar_extreme = min(projected_price, sign * numeric(current[stop_field])) if current else projected_price
        intrabar_target = max(projected_price, sign * numeric(current[trigger_field])) if current else projected_price
        entries = levels
        if sign * getattr(latest, trigger_field) > sign * getattr(bars[-2], trigger_field):
            # A newly extended high/low is already observable at the close.
            # It can be monitored without first waiting for a right-hand bar.
            entries = [*levels, latest]
        for entry in sorted(entries, key=lambda bar: (abs(getattr(bar, trigger_field) - market.price), -bar.index)):
            threshold = sign * getattr(entry, trigger_field)
            if entry.index < recent_start or any(sign * bar.close > threshold for bar in bars if bar.index > entry.index):
                continue
            distance = abs(threshold - projected_price)
            if distance > market.budget:
                previous = rejected.get('COPILOT_ADVICE_TRIGGER_TOO_FAR')
                if previous is None or distance < previous['distance']:
                    rejected['COPILOT_ADVICE_TRIGGER_TOO_FAR'] = dict(distance=distance, budget=market.budget)
                continue
            stop = next((bar for bar in reversed(stops) if entry is latest or bar.index > entry.index), None)
            if stop is None or sign * getattr(stop, stop_field) >= threshold:
                rejected.setdefault('COPILOT_ADVICE_NO_STRUCTURAL_STOP', {})
                continue
            stop_price = sign * getattr(stop, stop_field)
            if (stop_price >= intrabar_extreme
                    or any(sign * getattr(bar, stop_field) < stop_price for bar in bars if bar.index > stop.index)):
                rejected.setdefault('COPILOT_ADVICE_INVALIDATED_STRUCTURE', {})
                continue
            # Use the nearest verified obstacle beyond the trigger, even if a
            # more distant level would give a better ratio.
            target = min((bar for bar in levels if bar.index < entry.index
                          and sign * getattr(bar, trigger_field) > threshold),
                         key=lambda bar: sign * getattr(bar, trigger_field), default=None)
            if target is None:
                rejected.setdefault('COPILOT_ADVICE_NO_STRUCTURAL_TARGET', {})
                continue
            if sign * getattr(target, trigger_field) <= intrabar_target:
                rejected.setdefault('COPILOT_ADVICE_INVALIDATED_STRUCTURE', {})
                continue
            reward = sign * getattr(target, trigger_field) - threshold
            risk = threshold - stop_price
            if reward < risk * minimum_reward_risk:
                previous = rejected.get('COPILOT_OUTPUT_PLAN_QUALITY')
                if previous is None or reward * previous['risk'] > previous['reward'] * risk:
                    rejected['COPILOT_OUTPUT_PLAN_QUALITY'] = dict(risk=risk, reward=reward)
                continue
            fields = (('entry', entry, trigger_field), ('stop', stop, stop_field), ('target', target, trigger_field))
            facts = [dict(id=side + '_' + key, label=key, operation='value', sources=[
                dict(evidenceRef=market.primary['id'], pointer=f'/items/{bar.index}/{field}')])
                     for key, bar, field in fields]
            candidates.append(dict(proposal=dict(id=side + '_breakout', side=side, trigger='close_break',
                                                 entryFact=facts[0]['id'], stopFact=facts[1]['id'], targetFacts=[facts[2]['id']]),
                                   facts=facts, distanceFromTrade=str(distance)))
            break
    return candidates
