"""Suggest evidence-backed breakout setups while the trigger is still pending."""

from ati_shared_sdk.common.copilot.facts import numeric
from ati_shared_sdk.common.copilot.trade_plans import MINIMUM_RECOMMENDATION_REWARD_RISK

from .conditional_advice import stamp
from .hold_rationale import LOOKBACK, closed_bars, swing_points


def nearby_candidates(context, market):
    scope = context['scope']
    bars, _ = closed_bars(market.primary, scope['instrument'].strip().upper(), scope['timeframe'],
                          stamp(context['capturedAt']), limit=64, continuous=True)
    if len(bars) < 3:
        return []
    lows, highs = swing_points(bars)
    current = next((part['data'] for part in context['parts']
                    if part.get('kind') == 'market.current_bar' and part['data']['symbol'] == scope['instrument'].strip().upper()
                    and part['data']['timeframe'] == scope['timeframe']), None)

    candidates = []
    for side, levels, stops, trigger_field, stop_field, sign in (
        ('buy', highs, lows, 'high', 'low', 1),
        ('sell', lows, highs, 'low', 'high', -1),
    ):
        projected_price = sign * market.price
        intrabar_extreme = min(projected_price, sign * numeric(current[stop_field])) if current else projected_price
        intrabar_target = max(projected_price, sign * numeric(current[trigger_field])) if current else projected_price
        recent_start = bars[-LOOKBACK].index if len(bars) >= LOOKBACK else bars[0].index
        for entry in sorted(levels, key=lambda bar: (abs(getattr(bar, trigger_field) - market.price), -bar.index)):
            threshold = sign * getattr(entry, trigger_field)
            if entry.index < recent_start or abs(threshold - projected_price) > market.budget:
                continue
            if any(sign * bar.close > threshold for bar in bars if bar.index > entry.index):
                continue
            stop = next((bar for bar in reversed(stops) if bar.index > entry.index), None)
            if stop is None:
                continue
            stop_price = sign * getattr(stop, stop_field)
            if stop_price >= min(threshold, intrabar_extreme):
                continue
            # Use the nearest verified obstacle beyond the trigger, even if a
            # more distant level would give a better ratio.
            target = min((bar for bar in levels if bar.index < entry.index
                          and sign * getattr(bar, trigger_field) > threshold),
                         key=lambda bar: sign * getattr(bar, trigger_field), default=None)
            if target is None or sign * getattr(target, trigger_field) <= intrabar_target:
                continue
            reward = sign * getattr(target, trigger_field) - threshold
            if reward < (threshold - stop_price) * MINIMUM_RECOMMENDATION_REWARD_RISK:
                continue
            fields = (('entry', entry, trigger_field), ('stop', stop, stop_field), ('target', target, trigger_field))
            facts = [dict(id=side + '_' + key, label=key, operation='value', sources=[
                dict(evidenceRef=market.primary['id'], pointer=f'/items/{bar.index}/{field}')])
                     for key, bar, field in fields]
            candidates.append(dict(proposal=dict(id=side + '_breakout', side=side, trigger='close_break',
                                                 entryFact=facts[0]['id'], stopFact=facts[1]['id'], targetFacts=[facts[2]['id']]),
                                   facts=facts, distanceFromTrade=str(abs(threshold - projected_price))))
            break
    return candidates
