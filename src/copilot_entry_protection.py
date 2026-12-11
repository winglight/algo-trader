"""Copilot protection levels and the automatic short entry policy."""

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

STOP_TOUCHED = 'COPILOT_CONDITIONAL_PRE_ARM_STOP_TOUCHED'
TARGET_TOUCHED = 'COPILOT_CONDITIONAL_PRE_ARM_TARGET_TOUCHED'
TOUCH_REVIEW = 'touch_review_market'


def fill_protection(side, entry, risk, reward_risk, tick):
    """Round prices away from the fill, preserving the configured minimum ratio."""
    entry, risk, reward_risk, tick = map(lambda value: Decimal(str(value)), (entry, risk, reward_risk, tick))
    if not all(value.is_finite() and value > 0 for value in (entry, risk, reward_risk, tick)):
        raise ValueError('invalid Copilot fill protection inputs')
    long = side in {'buy', 'long'}
    direction = 1 if long else -1
    stop = ((entry - direction * risk) / tick).to_integral_value(
        rounding=ROUND_FLOOR if long else ROUND_CEILING) * tick
    target = ((entry + direction * abs(entry - stop) * reward_risk) / tick).to_integral_value(
        rounding=ROUND_CEILING if long else ROUND_FLOOR) * tick
    if min(stop, target) <= 0:
        raise ValueError('Copilot fill protection prices must be positive')
    return stop, target


def touched_protection(side, low, high, stop, target):
    long = side == 'buy'
    stop_touched = low <= stop if long else high >= stop
    target_touched = high >= target if long else low <= target
    if stop_touched:
        return 'stop'
    if target_touched:
        return 'target'
    return None
