"""Exact synthetic rows shared with SDK graph tests; not production calendar data."""

import random
from datetime import datetime, timedelta, timezone


def bar(i, **kwargs):
    r = dict(
        symbol="TEST",
        timeframe="5m",
        timestamp=(
            datetime(2020, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=5 * i)
        ).isoformat(),
        open=100.0,
        high=105.0,
        low=95.0,
        close=100.0,
        is_closed=True,
        barIndex=i,
    )
    r.update(kwargs)
    return r


def inputs(n=1500):
    rng = random.Random(772)
    rows = []
    price = 100.0
    for i in range(n):
        o = price
        c = max(1.0, o + rng.uniform(-2.8, 2.8))
        h = max(o, c) + rng.uniform(0.01, 2.0)
        low_value = min(o, c) - rng.uniform(0.01, 2.0)
        price = c
        pool = {k: -1 for k in ("up", "down", "revUp", "revDown")}
        for a, b in [("up", "revUp"), ("down", "revDown")]:
            if rng.random() < 0.18:
                source = rng.randrange(4)
                pool[a] = source
                pool[a + "Level"] = {"kind": "S" + str(source)}
                if source:
                    pool[b] = source
                    pool[b + "Level"] = {"kind": "S" + str(source)}
        r = bar(
            i,
            open=o,
            high=h,
            low=low_value,
            close=c,
            atr=None if i < 13 else 2.0,
            volume=rng.choice([None, 0.0, 50.0, 150.0, 300.0]),
            volumeAverage=None if i < 20 else 100.0,
            ema200=c - 1.0,
            higherTimeframeDirection=1 if i % 70 < 35 else -1,
            liquidityValue=pool,
            structurePivotHigh=c + rng.uniform(-2, 2) if i % 19 == 0 else None,
            structurePivotLow=c + rng.uniform(-2, 2) if i % 23 == 0 else None,
            internalPivotHigh=c + 1.0 if i % 7 == 0 else None,
            internalPivotLow=c - 1.0 if i % 11 == 0 else None,
        )
        rows.append(r)
    return rows


def raw_inputs(n=400):
    from datetime import datetime, timedelta

    rows = inputs(n)
    for i, r in enumerate(rows):
        for k in (
            "structurePivotHigh",
            "structurePivotLow",
            "internalPivotHigh",
            "internalPivotLow",
            "liquidityValue",
        ):
            r.pop(k)
        start = datetime.fromisoformat(r["timestamp"])
        r["start"] = start.isoformat()
        r["end"] = (start + timedelta(minutes=5)).isoformat()
        r["syntheticDayIdentity"] = "SYNTHETIC_TEST_ONLY_DAY_" + str(i // 70)
        r["syntheticWeekIdentity"] = "SYNTHETIC_TEST_ONLY_WEEK_" + str(i // 210)
    return rows
