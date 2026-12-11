"""Identify which candidate exit level the observed market range reached."""

STOP_TOUCHED = 'COPILOT_CONDITIONAL_PRE_ARM_STOP_TOUCHED'
TARGET_TOUCHED = 'COPILOT_CONDITIONAL_PRE_ARM_TARGET_TOUCHED'


def touched_protection(side, low, high, stop, target):
    long = side == 'buy'
    stop_touched = low <= stop if long else high >= stop
    target_touched = high >= target if long else low <= target
    if stop_touched:
        return 'stop'
    if target_touched:
        return 'target'
    return None
