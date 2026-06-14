"""Shared indicator calculations for deterministic strategy replay."""

from __future__ import annotations

from math import sqrt
from typing import Sequence


def wma_series(values: Sequence[float | None], period: int) -> list[float | None]:
    result: list[float | None] = []
    weights = list(range(1, period + 1))
    divisor = float(sum(weights))
    for index in range(len(values)):
        if index + 1 < period:
            result.append(None)
            continue
        window = values[index - period + 1 : index + 1]
        if any(item is None for item in window):
            result.append(None)
            continue
        weighted = sum(float(value) * weight for value, weight in zip(window, weights, strict=False))
        result.append(weighted / divisor)
    return result


def hma_series(values: Sequence[float | None], period: int) -> list[float | None]:
    if period <= 1:
        return [float(value) if value is not None else None for value in values]
    half_period = max(int(period / 2), 1)
    sqrt_period = max(int(sqrt(period)), 1)
    wma_half = wma_series(values, half_period)
    wma_full = wma_series(values, period)
    diff: list[float | None] = []
    for half, full in zip(wma_half, wma_full, strict=False):
        if half is None or full is None:
            diff.append(None)
        else:
            diff.append((2.0 * half) - full)
    return wma_series(diff, sqrt_period)
