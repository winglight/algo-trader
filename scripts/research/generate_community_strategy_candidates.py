#!/usr/bin/env python3
"""Generate TradingView/Reddit community strategy workflow candidates.

This creates Strategy Studio workflow/SPEC drafts only. It does not read local
market data and does not calculate backtest metrics. The generated coded_signal
logic is strategy logic inside the workflow; Studio services still own data
loading, execution modeling, backtest metrics, simulation, and optimization.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.generate_intraday_strategy_candidates import write_json
from scripts.research.studio_protocol_defaults import apply_runtime_and_simulation_specs


GENERATED_AT = "2026-06-18T08:40:00Z"
OUT_ROOT = ROOT / "artifacts" / "community_strategy_candidates_20260618"

BACKTEST_PROTOCOL = {
    "timeframe": "5m",
    "windows": {
        "inSample": {"startTime": "2024-06-03T00:00:00Z", "endTime": "2025-06-30T23:59:59Z"},
        "outOfSample": {"startTime": "2025-07-01T00:00:00Z", "endTime": "2025-12-31T23:59:59Z"},
        "paperObservation": {"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-06-18T00:00:00Z"},
    },
    "execution": {
        "fillModel": {"type": "next_bar_open"},
        "commissionModel": "fixed_bps_research",
        "baseCostBpsPerPositionChange": 1.0,
        "costStressMultipliers": [1, 2, 3],
        "allowPyramiding": False,
        "flattenAtEnd": True,
    },
    "gates": {
        "outOfSample": "OOS PnL > 0, Sharpe >= 0.5, max drawdown <= 15%, and at least 30 OOS trades.",
        "costPressure": "The selected OOS variant must remain profitable under 3x configured costs.",
        "parameterStability": "At least two neighboring variants must pass OOS/cost gates; reject isolated peaks.",
        "paperTradeAdmission": "Only candidates passing OOS/cost/stability may run paper-observation; require positive paper PnL/Sharpe and drawdown <= 8%.",
        "simulation": "Run simulation only after backtest gates are not poor; skip simulation for rejected backtests.",
    },
    "lookaheadPolicy": "Coded signals use only completed bars through the signal timestamp; Studio executes fills on the next bar open. OOS and paper windows are locked evaluation periods.",
}


SOURCES: dict[str, dict[str, str]] = {
    "tv_orb": {
        "title": "TradingView public scripts: Opening Range Breakout",
        "url": "https://www.tradingview.com/scripts/openingrangebreakout/",
        "summary": "Public TradingView ORB scripts describe completed opening-range high/low breakouts, failed-breakout reversals, retests, session windows, volume context, ATR trailing stops, and end-of-session exits.",
    },
    "reddit_mnq_orb": {
        "title": "Reddit r/Daytrading: tested the opening range breakout on MNQ",
        "url": "https://www.reddit.com/r/Daytrading/comments/1rrn609/i_tested_the_opening_range_breakout_on_mnq/",
        "summary": "Public Reddit post reports an MNQ 15-minute ORB test with commission, first US-session range, breakout entries, opposite-side stop concept, SMA trend filter, one-loss-per-session rule, and OOS/parameter-plateau discussion.",
    },
    "reddit_simple_orb": {
        "title": "Reddit r/Daytrading: simplest ORB strategy outperformed every indicator strategy",
        "url": "https://www.reddit.com/r/Daytrading/comments/1u4qwdz/my_simplest_orb_strategy_outperformed_every/",
        "summary": "Public Reddit discussion emphasizes simple Nasdaq ORB on M15, fixed reward/risk, break-even style management, and volatility filters; useful as a stripped-down community baseline.",
    },
    "reddit_orb_fakeouts": {
        "title": "Reddit r/Daytrading: opening range breakout not working anymore",
        "url": "https://www.reddit.com/r/Daytrading/comments/1tne4s9/opening_range_breakout_not_working_anymore/",
        "summary": "Public Reddit discussion highlights fakeout risk in short opening ranges, motivating failed-breakout and confirmation variants instead of naive first-touch breakouts.",
    },
    "tv_vwap": {
        "title": "TradingView public scripts: VWAP",
        "url": "https://www.tradingview.com/scripts/vwap/",
        "summary": "Public TradingView VWAP scripts include anchored/session VWAP, volume-weighted sigma bands, extension zones, and alerts that users combine with trend and market structure.",
    },
    "tv_supertrend": {
        "title": "TradingView public scripts: Supertrend",
        "url": "https://www.tradingview.com/scripts/supertrend/",
        "summary": "Public TradingView Supertrend scripts describe pivot SuperTrend flips, range detectors using SMA plus ATR thresholds, adaptive multipliers, confirmation gates, VWAP/ADX context, and parameter-sensitivity plateaus.",
    },
}


CODED_SIGNAL_SOURCE = r'''
def _f(row, key, default=0.0):
    value = row.get(key)
    if value is None:
        value = row.get(key.lower())
    try:
        return float(value)
    except:
        return default


def _ts(row):
    value = row.get("timestamp") or row.get("time") or row.get("end") or row.get("start")
    text = str(value or "")
    if len(text) > 10 and text[10] == " ":
        text = text[:10] + "T" + text[11:]
    return text


def _date(row):
    text = _ts(row)
    return text[:10]


def _time(row):
    text = _ts(row)
    if len(text) >= 16:
        return text[11:16]
    return ""


def _session_start_utc(row):
    text = _ts(row)
    month = 6
    if len(text) >= 7:
        month = int(text[5:7])
    if month >= 3 and month <= 11:
        return "13:30"
    return "14:30"


def _sma(values, end_index, length):
    if length <= 0 or end_index + 1 < length:
        return None
    total = 0.0
    count = 0
    start = end_index - length + 1
    for idx in range(start, end_index + 1):
        total = total + float(values[idx])
        count = count + 1
    if count <= 0:
        return None
    return total / count


def _std(values, end_index, length, mean_value):
    if length <= 1 or end_index + 1 < length:
        return None
    total = 0.0
    count = 0
    start = end_index - length + 1
    for idx in range(start, end_index + 1):
        diff = float(values[idx]) - mean_value
        total = total + diff * diff
        count = count + 1
    if count <= 1:
        return None
    return (total / count) ** 0.5


def _avg_range(highs, lows, end_index, length):
    if length <= 0 or end_index + 1 < length:
        return None
    total = 0.0
    count = 0
    start = end_index - length + 1
    for idx in range(start, end_index + 1):
        total = total + abs(float(highs[idx]) - float(lows[idx]))
        count = count + 1
    if count <= 0:
        return None
    return total / count


def _append(signals, bar, action, intent, reason, confidence):
    signals.append({
        "timestamp": _ts(bar),
        "time": _ts(bar),
        "symbol": "MNQ",
        "action": action,
        "side": action,
        "intent": intent,
        "price": _f(bar, "close"),
        "confidence": confidence,
        "reason": reason,
    })


def _generate_orb(bars, params, mode):
    range_bars = int(params.get("rangeBars") or 3)
    confirm_bars = int(params.get("confirmBars") or 1)
    trend_len = int(params.get("trendSmaBars") or 0)
    min_range_points = float(params.get("minRangePoints") or 0.0)
    max_range_points = float(params.get("maxRangePoints") or 999999.0)
    require_volume = bool(params.get("requireVolume") or False)
    one_trade = bool(params.get("oneTradePerSession") if params.get("oneTradePerSession") is not None else True)
    exit_time = str(params.get("exitTimeUtc") or "19:55")
    signals = []
    closes = [_f(row, "close") for row in bars]
    volumes = [_f(row, "volume") for row in bars]
    session = ""
    started = False
    count = 0
    high = None
    low = None
    position = ""
    traded = False
    breakout_side = ""
    breakout_seen = False
    breakout_count = 0
    for i, bar in enumerate(bars):
        day = _date(bar)
        minute = _time(bar)
        if day != session:
            session = day
            started = False
            count = 0
            high = None
            low = None
            position = ""
            traded = False
            breakout_side = ""
            breakout_seen = False
            breakout_count = 0
        if minute < _session_start_utc(bar):
            continue
        if minute >= exit_time:
            if position == "LONG":
                _append(signals, bar, "SELL", "EXIT", "session_exit", 0.5)
                position = ""
            elif position == "SHORT":
                _append(signals, bar, "BUY", "EXIT", "session_exit", 0.5)
                position = ""
            continue
        if not started:
            started = True
            count = 0
            high = None
            low = None
        if count < range_bars:
            h = _f(bar, "high")
            l = _f(bar, "low")
            high = h if high is None else max(high, h)
            low = l if low is None else min(low, l)
            count = count + 1
            continue
        if high is None or low is None:
            continue
        width = float(high) - float(low)
        if width < min_range_points or width > max_range_points:
            continue
        close = _f(bar, "close")
        prev_close = closes[i - 1] if i > 0 else close
        trend_ok_long = True
        trend_ok_short = True
        if trend_len > 0:
            trend = _sma(closes, i - 1, trend_len)
            if trend is None:
                continue
            trend_ok_long = close >= trend
            trend_ok_short = close <= trend
        if require_volume:
            vol_avg = _sma(volumes, i - 1, 20)
            if vol_avg is None or volumes[i] < vol_avg:
                continue
        if mode == "breakout":
            if one_trade and traded:
                continue
            if close > high and trend_ok_long:
                _append(signals, bar, "BUY", "ENTRY", "orb_breakout_long", 0.62)
                position = "LONG"
                traded = True
            elif close < low and trend_ok_short:
                _append(signals, bar, "SELL", "ENTRY", "orb_breakout_short", 0.62)
                position = "SHORT"
                traded = True
        elif mode == "confirmed_breakout":
            if one_trade and traded:
                continue
            if close > high:
                if breakout_side == "LONG":
                    breakout_count = breakout_count + 1
                else:
                    breakout_side = "LONG"
                    breakout_count = 1
            elif close < low:
                if breakout_side == "SHORT":
                    breakout_count = breakout_count + 1
                else:
                    breakout_side = "SHORT"
                    breakout_count = 1
            else:
                breakout_side = ""
                breakout_count = 0
            if breakout_side == "LONG" and breakout_count >= confirm_bars and trend_ok_long:
                _append(signals, bar, "BUY", "ENTRY", "orb_confirmed_long", 0.66)
                position = "LONG"
                traded = True
            elif breakout_side == "SHORT" and breakout_count >= confirm_bars and trend_ok_short:
                _append(signals, bar, "SELL", "ENTRY", "orb_confirmed_short", 0.66)
                position = "SHORT"
                traded = True
        elif mode == "failed_break":
            if one_trade and traded:
                continue
            if prev_close > high and close <= high:
                _append(signals, bar, "SELL", "ENTRY", "orb_failed_break_short", 0.61)
                position = "SHORT"
                traded = True
            elif prev_close < low and close >= low:
                _append(signals, bar, "BUY", "ENTRY", "orb_failed_break_long", 0.61)
                position = "LONG"
                traded = True
        elif mode == "retest":
            if one_trade and traded:
                continue
            tolerance = float(params.get("retestTolerancePoints") or 5.0)
            if close > high:
                breakout_seen = True
                breakout_side = "LONG"
            elif close < low:
                breakout_seen = True
                breakout_side = "SHORT"
            if breakout_seen and breakout_side == "LONG" and abs(close - high) <= tolerance and trend_ok_long:
                _append(signals, bar, "BUY", "ENTRY", "orb_retest_long", 0.64)
                position = "LONG"
                traded = True
            elif breakout_seen and breakout_side == "SHORT" and abs(close - low) <= tolerance and trend_ok_short:
                _append(signals, bar, "SELL", "ENTRY", "orb_retest_short", 0.64)
                position = "SHORT"
                traded = True
    return signals


def _generate_vwap(bars, params, mode):
    threshold = float(params.get("threshold") or 0.002)
    sigma_mult = float(params.get("sigmaMult") or 2.0)
    exit_time = str(params.get("exitTimeUtc") or "19:55")
    signals = []
    session = ""
    pv = 0.0
    vv = 0.0
    position = ""
    typicals = []
    for i, bar in enumerate(bars):
        day = _date(bar)
        minute = _time(bar)
        if day != session:
            session = day
            pv = 0.0
            vv = 0.0
            position = ""
            typicals = []
        if minute < _session_start_utc(bar):
            continue
        price = (_f(bar, "high") + _f(bar, "low") + _f(bar, "close")) / 3.0
        volume = max(_f(bar, "volume"), 1.0)
        pv = pv + price * volume
        vv = vv + volume
        typicals.append(price)
        if vv <= 0:
            continue
        vwap = pv / vv
        close = _f(bar, "close")
        if minute >= exit_time:
            if position == "LONG":
                _append(signals, bar, "SELL", "EXIT", "vwap_session_exit", 0.5)
                position = ""
            elif position == "SHORT":
                _append(signals, bar, "BUY", "EXIT", "vwap_session_exit", 0.5)
                position = ""
            continue
        distance = (close - vwap) / vwap if vwap else 0.0
        if mode == "reclaim":
            if i > 0 and position == "":
                prev = bars[i - 1]
                prev_close = _f(prev, "close")
                if prev_close <= vwap and close > vwap * (1.0 + threshold):
                    _append(signals, bar, "BUY", "ENTRY", "vwap_reclaim_long", 0.58)
                    position = "LONG"
                elif prev_close >= vwap and close < vwap * (1.0 - threshold):
                    _append(signals, bar, "SELL", "ENTRY", "vwap_reclaim_short", 0.58)
                    position = "SHORT"
        elif mode == "sigma_fade":
            mean = sum(typicals) / len(typicals)
            dev = 0.0
            for value in typicals:
                diff = value - mean
                dev = dev + diff * diff
            dev = (dev / len(typicals)) ** 0.5 if typicals else 0.0
            band = sigma_mult * dev
            if position == "" and band > 0:
                if close > vwap + band:
                    _append(signals, bar, "SELL", "ENTRY", "vwap_sigma_fade_short", 0.57)
                    position = "SHORT"
                elif close < vwap - band:
                    _append(signals, bar, "BUY", "ENTRY", "vwap_sigma_fade_long", 0.57)
                    position = "LONG"
        elif mode == "stretch_fade":
            if position == "" and distance > threshold:
                _append(signals, bar, "SELL", "ENTRY", "vwap_stretch_fade_short", 0.56)
                position = "SHORT"
            elif position == "" and distance < -threshold:
                _append(signals, bar, "BUY", "ENTRY", "vwap_stretch_fade_long", 0.56)
                position = "LONG"
    return signals


def _generate_range_trend(bars, params, mode):
    lookback = int(params.get("lookback") or 20)
    atr_mult = float(params.get("atrMult") or 1.5)
    exit_time = str(params.get("exitTimeUtc") or "19:55")
    signals = []
    closes = [_f(row, "close") for row in bars]
    highs = [_f(row, "high") for row in bars]
    lows = [_f(row, "low") for row in bars]
    position = ""
    for i, bar in enumerate(bars):
        minute = _time(bar)
        if minute < _session_start_utc(bar):
            continue
        if minute >= exit_time:
            if position == "LONG":
                _append(signals, bar, "SELL", "EXIT", "range_trend_exit", 0.5)
                position = ""
            elif position == "SHORT":
                _append(signals, bar, "BUY", "EXIT", "range_trend_exit", 0.5)
                position = ""
            continue
        mean = _sma(closes, i - 1, lookback)
        atr = _avg_range(highs, lows, i - 1, lookback)
        if mean is None or atr is None:
            continue
        upper = mean + atr_mult * atr
        lower = mean - atr_mult * atr
        close = closes[i]
        prev = closes[i - 1] if i > 0 else close
        if mode == "range_break":
            if position == "" and prev <= upper and close > upper:
                _append(signals, bar, "BUY", "ENTRY", "range_detector_break_long", 0.6)
                position = "LONG"
            elif position == "" and prev >= lower and close < lower:
                _append(signals, bar, "SELL", "ENTRY", "range_detector_break_short", 0.6)
                position = "SHORT"
        elif mode == "range_reject":
            if position == "" and prev > upper and close <= upper:
                _append(signals, bar, "SELL", "ENTRY", "range_boundary_reject_short", 0.58)
                position = "SHORT"
            elif position == "" and prev < lower and close >= lower:
                _append(signals, bar, "BUY", "ENTRY", "range_boundary_reject_long", 0.58)
                position = "LONG"
        elif mode == "trend_flip":
            if position == "" and close > mean + atr * atr_mult and prev <= mean:
                _append(signals, bar, "BUY", "ENTRY", "supertrend_proxy_flip_long", 0.6)
                position = "LONG"
            elif position == "" and close < mean - atr * atr_mult and prev >= mean:
                _append(signals, bar, "SELL", "ENTRY", "supertrend_proxy_flip_short", 0.6)
                position = "SHORT"
    return signals


def generate_signal(inputs, config, helpers):
    bars = inputs.get("bars") or []
    if not isinstance(bars, list):
        return {"type": "decision_result", "data": {"action": "HOLD", "signals": [], "runtimeSignals": [], "latestSignal": None}}
    params = dict(config.get("parameters") or {})
    input_params = inputs.get("parameters")
    if isinstance(input_params, dict):
        params.update(input_params)
    strategy = str(config.get("communityStrategy") or "")
    if strategy == "orb_breakout":
        signals = _generate_orb(bars, params, "breakout")
    elif strategy == "orb_confirmed":
        signals = _generate_orb(bars, params, "confirmed_breakout")
    elif strategy == "orb_failed_break":
        signals = _generate_orb(bars, params, "failed_break")
    elif strategy == "orb_retest":
        signals = _generate_orb(bars, params, "retest")
    elif strategy == "vwap_reclaim":
        signals = _generate_vwap(bars, params, "reclaim")
    elif strategy == "vwap_sigma_fade":
        signals = _generate_vwap(bars, params, "sigma_fade")
    elif strategy == "vwap_stretch_fade":
        signals = _generate_vwap(bars, params, "stretch_fade")
    elif strategy == "range_break":
        signals = _generate_range_trend(bars, params, "range_break")
    elif strategy == "range_reject":
        signals = _generate_range_trend(bars, params, "range_reject")
    else:
        signals = _generate_range_trend(bars, params, "trend_flip")
    latest = signals[-1] if signals else None
    action = latest.get("action") if latest else "HOLD"
    return {
        "type": "decision_result",
        "data": {
            "action": action,
            "signals": signals,
            "runtimeSignals": signals,
            "latestSignal": latest,
            "summary": {"bars": len(bars), "signals": len(signals), "strategy": strategy},
        },
        "meta": {"engine": "community_coded_signal", "noLookahead": True},
    }
'''


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    name: str
    source_key: str
    strategy: str
    parameters: dict[str, Any]
    variants: list[dict[str, Any]]
    theory: str


def candidates() -> list[Candidate]:
    raw = [
        ("community-001", "MNQ Reddit 15m ORB with SMA filter", "reddit_mnq_orb", "orb_breakout", {"rangeBars": 3, "trendSmaBars": 200, "minRangePoints": 20, "maxRangePoints": 180, "oneTradePerSession": True}, [{"rangeBars": 3, "trendSmaBars": 150}, {"rangeBars": 3, "trendSmaBars": 200}, {"rangeBars": 6, "trendSmaBars": 200}], "Translate the MNQ community ORB test into completed 15m/30m opening-range breakouts gated by a long intraday SMA."),
        ("community-002", "MNQ simple 15m ORB baseline", "reddit_simple_orb", "orb_breakout", {"rangeBars": 3, "trendSmaBars": 0, "minRangePoints": 15, "maxRangePoints": 160, "oneTradePerSession": True}, [{"rangeBars": 3, "minRangePoints": 10}, {"rangeBars": 3, "minRangePoints": 15}, {"rangeBars": 6, "minRangePoints": 20}], "Simple Nasdaq/MNQ ORB baseline without indicator stacking, retaining only range-quality controls."),
        ("community-003", "MNQ confirmed ORB close", "tv_orb", "orb_confirmed", {"rangeBars": 3, "confirmBars": 2, "trendSmaBars": 100, "minRangePoints": 15, "maxRangePoints": 180}, [{"confirmBars": 1, "trendSmaBars": 100}, {"confirmBars": 2, "trendSmaBars": 100}, {"confirmBars": 2, "trendSmaBars": 200}], "Require one or more completed closes outside the opening range before entry to reduce first-touch noise."),
        ("community-004", "MNQ 30m ORB continuation", "tv_orb", "orb_confirmed", {"rangeBars": 6, "confirmBars": 1, "trendSmaBars": 120, "minRangePoints": 25, "maxRangePoints": 220}, [{"rangeBars": 6, "confirmBars": 1}, {"rangeBars": 6, "confirmBars": 2}, {"rangeBars": 9, "confirmBars": 1}], "Use a wider completed opening range inspired by TradingView ORB scripts that offer 15m/30m/1h ranges."),
        ("community-005", "MNQ ORB volume-confirmed breakout", "tv_orb", "orb_breakout", {"rangeBars": 3, "requireVolume": True, "trendSmaBars": 120, "minRangePoints": 15, "maxRangePoints": 180}, [{"rangeBars": 3, "requireVolume": True}, {"rangeBars": 6, "requireVolume": True}, {"rangeBars": 3, "trendSmaBars": 200, "requireVolume": True}], "Require above-average completed-bar volume context before accepting ORB breakouts."),
        ("community-006", "MNQ failed ORB reversal", "reddit_orb_fakeouts", "orb_failed_break", {"rangeBars": 3, "minRangePoints": 15, "maxRangePoints": 180, "oneTradePerSession": True}, [{"rangeBars": 3, "minRangePoints": 10}, {"rangeBars": 3, "minRangePoints": 15}, {"rangeBars": 6, "minRangePoints": 20}], "Turn fakeout concern into a failed-break reversal: fade closes that return back inside a completed opening range."),
        ("community-007", "MNQ 30m failed ORB reversal", "tv_orb", "orb_failed_break", {"rangeBars": 6, "minRangePoints": 25, "maxRangePoints": 220, "oneTradePerSession": True}, [{"rangeBars": 6}, {"rangeBars": 9}, {"rangeBars": 12}], "Reversal variant of wider ORB scripts: trade failed continuation after a completed 30-60 minute range."),
        ("community-008", "MNQ ORB retest continuation", "tv_orb", "orb_retest", {"rangeBars": 3, "retestTolerancePoints": 6, "trendSmaBars": 100, "minRangePoints": 15, "maxRangePoints": 180}, [{"retestTolerancePoints": 4}, {"retestTolerancePoints": 6}, {"rangeBars": 6, "retestTolerancePoints": 8}], "Wait for a breakout and then a retest near the OR boundary before entry."),
        ("community-009", "MNQ volatility-filtered simple ORB", "reddit_simple_orb", "orb_breakout", {"rangeBars": 3, "minRangePoints": 30, "maxRangePoints": 140, "trendSmaBars": 0}, [{"minRangePoints": 20, "maxRangePoints": 120}, {"minRangePoints": 30, "maxRangePoints": 140}, {"minRangePoints": 40, "maxRangePoints": 180}], "Use opening-range width as a volatility filter to avoid tiny ranges and excessively wide risk windows."),
        ("community-010", "MNQ ORB one-trade trend continuation", "reddit_mnq_orb", "orb_breakout", {"rangeBars": 3, "trendSmaBars": 300, "minRangePoints": 20, "maxRangePoints": 180, "oneTradePerSession": True}, [{"trendSmaBars": 150}, {"trendSmaBars": 300}, {"rangeBars": 6, "trendSmaBars": 300}], "Stricter one-trade ORB with slower intraday trend filter and daily-style restraint."),
        ("community-011", "MNQ VWAP reclaim continuation", "tv_vwap", "vwap_reclaim", {"threshold": 0.0005}, [{"threshold": 0.0003}, {"threshold": 0.0005}, {"threshold": 0.0008}], "Follow price reclaim/rejection of same-session VWAP after the reclaim bar is complete."),
        ("community-012", "MNQ VWAP sigma band fade", "tv_vwap", "vwap_sigma_fade", {"sigmaMult": 1.5}, [{"sigmaMult": 1.25}, {"sigmaMult": 1.5}, {"sigmaMult": 2.0}], "Fade completed-bar excursions beyond session VWAP sigma bands."),
        ("community-013", "MNQ VWAP stretch fade", "tv_vwap", "vwap_stretch_fade", {"threshold": 0.0025}, [{"threshold": 0.0018}, {"threshold": 0.0025}, {"threshold": 0.0035}], "Mean-revert large same-session distance from VWAP after the stretched bar closes."),
        ("community-014", "MNQ VWAP tight reclaim", "tv_vwap", "vwap_reclaim", {"threshold": 0.0002}, [{"threshold": 0.0001}, {"threshold": 0.0002}, {"threshold": 0.0004}], "Higher-frequency VWAP reclaim variant with small confirmation threshold."),
        ("community-015", "MNQ range detector breakout", "tv_supertrend", "range_break", {"lookback": 20, "atrMult": 1.2}, [{"lookback": 16, "atrMult": 1.0}, {"lookback": 20, "atrMult": 1.2}, {"lookback": 28, "atrMult": 1.5}], "Use an SMA plus ATR range detector; enter only after a completed close breaks the dynamic range."),
        ("community-016", "MNQ range boundary rejection", "tv_supertrend", "range_reject", {"lookback": 20, "atrMult": 1.5}, [{"lookback": 16, "atrMult": 1.2}, {"lookback": 20, "atrMult": 1.5}, {"lookback": 28, "atrMult": 1.8}], "Fade rejection back inside a dynamic SMA/ATR range boundary."),
        ("community-017", "MNQ Supertrend proxy flip", "tv_supertrend", "trend_flip", {"lookback": 20, "atrMult": 1.5}, [{"lookback": 14, "atrMult": 1.2}, {"lookback": 20, "atrMult": 1.5}, {"lookback": 30, "atrMult": 1.8}], "Approximate confirmed Supertrend-style flips with completed closes through SMA/ATR bands."),
        ("community-018", "MNQ calibrated Supertrend proxy", "tv_supertrend", "trend_flip", {"lookback": 30, "atrMult": 2.0}, [{"lookback": 24, "atrMult": 1.6}, {"lookback": 30, "atrMult": 2.0}, {"lookback": 40, "atrMult": 2.2}], "Wider calibrated multiplier variant inspired by TradingView Supertrend parameter-stability scripts."),
        ("community-019", "MNQ hybrid pivot range breakout proxy", "tv_supertrend", "range_break", {"lookback": 34, "atrMult": 1.8}, [{"lookback": 24, "atrMult": 1.5}, {"lookback": 34, "atrMult": 1.8}, {"lookback": 48, "atrMult": 2.0}], "Hybrid range/Supertrend proxy that waits for larger completed-bar structure breaks."),
        ("community-020", "MNQ compression range rejection", "tv_supertrend", "range_reject", {"lookback": 34, "atrMult": 1.2}, [{"lookback": 24, "atrMult": 1.0}, {"lookback": 34, "atrMult": 1.2}, {"lookback": 48, "atrMult": 1.5}], "Rejection variant for compressed dynamic ranges, intended as a fakeout-resistant Supertrend/range counterpart."),
    ]
    return [Candidate(*item) for item in raw]


def workflow_for(candidate: Candidate) -> dict[str, Any]:
    workflow = {
        "workflowId": f"research_{candidate.candidate_id}",
        "name": candidate.name,
        "description": candidate.theory,
        "runtimeMode": "research",
        "metadata": {
            "researchCandidateId": candidate.candidate_id,
            "sourceUrl": SOURCES[candidate.source_key]["url"],
            "generatedAt": GENERATED_AT,
            "stage": "community_candidate_coded_signal",
        },
        "nodes": [
            {
                "nodeId": "market_bars",
                "type": "input.market_bars",
                "title": "MNQ 5m Market Bars",
                "config": {"symbol": "MNQ", "symbols": ["MNQ"], "timeframe": "5m", "lookbackBars": 5000},
                "outputObjectType": "market_bars",
            },
            {
                "nodeId": "community_signal",
                "type": "decision.coded_signal",
                "title": "Community Coded Signal",
                "config": {
                    "entryFunction": "generate_signal",
                    "sourceCode": CODED_SIGNAL_SOURCE,
                    "communityStrategy": candidate.strategy,
                    "parameters": candidate.parameters,
                    "noLookahead": True,
                    "decisionTime": "bar_close",
                },
                "outputObjectType": "decision_result",
            },
            {
                "nodeId": "trade_signal_batch",
                "type": "execution.trade_signal_batch",
                "title": "Trade Signal Batch",
                "config": {"channel": "strategy_studio.trade_signals", "execution": BACKTEST_PROTOCOL["execution"]},
                "outputObjectType": "trade_signal_batch",
            },
        ],
        "edges": [
            {"fromNodeId": "market_bars", "toNodeId": "community_signal", "fromPath": "$.data.bars", "toInputKey": "bars"},
            {"fromNodeId": "community_signal", "toNodeId": "trade_signal_batch", "fromPath": "$", "toInputKey": "decision"},
        ],
        "executionProfile": {
            "subscriptionTargets": [{"symbol": "MNQ", "timeframe": "5m"}],
            "runtimeMode": "research",
        },
        "outputNodeId": "trade_signal_batch",
        "outputContract": {"type": "trade_signal_batch", "publishable": True},
    }
    return apply_runtime_and_simulation_specs(
        workflow,
        symbols=["MNQ"],
        timeframe=BACKTEST_PROTOCOL["timeframe"],
        asset_class="FUTURE",
        include_ee_spec=True,
    )


def spec_for(candidate: Candidate) -> dict[str, Any]:
    source = SOURCES[candidate.source_key]
    return {
        "candidateId": candidate.candidate_id,
        "name": candidate.name,
        "generatedAt": GENERATED_AT,
        "status": "pending_studio_backtest",
        "source": source,
        "sourceSummary": source["summary"],
        "theory": candidate.theory,
        "workflow": workflow_for(candidate),
        "parameterVariants": candidate.variants,
        "implementableFields": {
            "symbols": ["MNQ"],
            "timeframe": "5m",
            "signalNode": "decision.coded_signal",
            "communityStrategy": candidate.strategy,
            "parameters": candidate.parameters,
            "nodeTypes": ["input.market_bars", "decision.coded_signal", "execution.trade_signal_batch"],
            "backtestProtocol": BACKTEST_PROTOCOL,
        },
        "noLookahead": {
            "statement": "The coded signal iterates bars chronologically and only uses completed bars at or before the emitted signal timestamp. Studio must still fill on next_bar_open.",
            "guards": [
                "Opening-range levels are unavailable until the configured number of range bars have completed.",
                "Trend/VWAP/range calculations use cumulative or rolling values through the current completed bar only.",
                "No OOS or paper-observation data is used to choose parameters; each variant is predeclared before Studio runs.",
                "Exit signals are generated from time/position state already seen by the signal loop; no future bar prices are read.",
            ],
        },
        "screeningState": {
            "backtest": "pending",
            "simulation": "blocked_until_backtest_not_poor",
            "optimization": "blocked_until_simulation_evidence",
            "failureReason": "not_evaluated_by_studio_backtest_or_simulation",
        },
    }


def backtest_queue_item(spec: dict[str, Any]) -> dict[str, Any]:
    workflow = spec["workflow"]
    items = []
    base_params = dict(spec["implementableFields"]["parameters"])
    for variant_id, params in enumerate(spec["parameterVariants"], start=1):
        merged = {**base_params, **params}
        for window_name in ["inSample", "outOfSample", "paperObservation"]:
            window = BACKTEST_PROTOCOL["windows"][window_name]
            items.append(
                {
                    "candidateId": spec["candidateId"],
                    "variantId": f"{spec['candidateId']}-v{variant_id}",
                    "window": window_name,
                    "workflowId": workflow["workflowId"],
                    "workflowName": workflow["name"],
                    "symbols": ["MNQ"],
                    "timeframe": "5m",
                    "startTime": window["startTime"],
                    "endTime": window["endTime"],
                    "parameters": {
                        "strategyInputs": {"parameters": merged},
                        "nodeOverrides": {"community_signal": {"parameters": merged}},
                    },
                    "execution": BACKTEST_PROTOCOL["execution"],
                    "tags": ["community-research-candidate", spec["candidateId"], window_name],
                }
            )
    return {"candidateId": spec["candidateId"], "workflowId": workflow["workflowId"], "items": items}


def research_payload(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": f"{spec['candidateId']} {spec['name']}",
        "description": json.dumps(spec, ensure_ascii=False, indent=2),
        "contentFormat": "markdown",
        "sourceUrl": spec["source"]["url"],
        "author": "Codex community research run 2026-06-18",
        "symbolsMentioned": ["MNQ"],
        "timeframesMentioned": ["5m"],
        "tags": ["intraday", "candidate-workflow", "public-source", "tradingview", "reddit", "pending-backtest"],
        "rightsStatus": "public_summary",
        "note": "Workflow/SPEC draft only. Backtest, simulation, and optimization must be run by Studio services.",
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", default=str(OUT_ROOT))
    args = parser.parse_args()

    out = Path(args.output_dir)
    specs = [spec_for(item) for item in candidates()]
    for spec in specs:
        write_json(out / "specs" / f"{spec['candidateId']}.json", spec)
        write_json(out / "workflows" / f"{spec['workflow']['workflowId']}.json", spec["workflow"])

    queue = [backtest_queue_item(spec) for spec in specs]
    payloads = [research_payload(spec) for spec in specs]
    summary: dict[str, Any] = {
        "generatedAt": GENERATED_AT,
        "totalCandidates": len(specs),
        "retainedCount": 0,
        "retained": [],
        "pendingEvaluation": [{"candidateId": spec["candidateId"], "workflowId": spec["workflow"]["workflowId"]} for spec in specs],
        "rejected": [],
        "protocol": BACKTEST_PROTOCOL,
        "note": "Community TradingView/Reddit batch using decision.coded_signal to avoid unsupported strategyType fallback.",
    }
    write_json(out / "candidate_specs.json", specs)
    write_json(out / "studio_backtest_queue.json", queue)
    write_json(out / "experiment_summary.json", summary)
    write_json(
        out / "experiment_results.json",
        [
            {
                "candidateId": spec["candidateId"],
                "status": "pending_studio_backtest",
                "failureReasons": ["not_evaluated_by_studio_backtest_or_simulation"],
            }
            for spec in specs
        ],
    )
    (out / "research_payloads.jsonl").write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in payloads),
        encoding="utf-8",
    )
    md = [
        "# Community Intraday Strategy Candidate Experiment",
        "",
        f"Generated at: {GENERATED_AT}",
        "",
        "Status: TradingView/Reddit workflow/SPEC candidates generated; official Studio backtest/simulation pending.",
        "",
        "## Pending Studio Backtest",
    ]
    md.extend(f"- {spec['candidateId']} {spec['name']} -> {spec['workflow']['workflowId']}" for spec in specs)
    (out / "experiment_log.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
