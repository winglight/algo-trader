"""Copilot protection levels anchored to the opening price."""

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

STOP_TOUCHED = 'COPILOT_CONDITIONAL_PRE_ARM_STOP_TOUCHED'
TARGET_TOUCHED = 'COPILOT_CONDITIONAL_PRE_ARM_TARGET_TOUCHED'


def fill_protection(side, entry, risk, reward_risk, tick, *, target_price=None):
    """Round the stop away from the fill and retain the plan's target policy."""
    entry, risk, tick = map(lambda value: Decimal(str(value)), (entry, risk, tick))
    if not all(value.is_finite() and value > 0 for value in (entry, risk, tick)):
        raise ValueError('invalid Copilot fill protection inputs')
    long = side in {'buy', 'long'}
    direction = 1 if long else -1
    stop = ((entry - direction * risk) / tick).to_integral_value(
        rounding=ROUND_FLOOR if long else ROUND_CEILING) * tick
    if target_price is None:
        ratio = Decimal(str(reward_risk))
        if not ratio.is_finite() or ratio <= 0:
            raise ValueError('invalid Copilot fill reward/risk ratio')
        target = ((entry + direction * abs(entry - stop) * ratio) / tick).to_integral_value(
            rounding=ROUND_CEILING if long else ROUND_FLOOR) * tick
    else:
        target = Decimal(str(target_price))
    if stop <= 0 or not target.is_finite() or target <= 0:
        raise ValueError('Copilot fill protection prices must be positive')
    return stop, target


def apply_fill_protection(side, entry, policy):
    return fill_protection(side, entry, policy["riskDistance"], policy.get("rewardRisk"), policy["tickSize"],
                           target_price=policy.get("targetPrice"))


def touched_protection(side, low, high, stop, target):
    long = side == 'buy'
    stop_touched = low <= stop if long else high >= stop
    target_touched = high >= target if long else low <= target
    if stop_touched:
        return 'stop'
    if target_touched:
        return 'target'
    return None
