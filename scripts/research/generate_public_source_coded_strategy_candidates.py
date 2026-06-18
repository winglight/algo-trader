#!/usr/bin/env python3
"""Generate coded_signal versions of the public-source intraday candidates.

This script creates Strategy Studio workflow/SPEC drafts only. It does not read
market data and does not calculate backtest results locally. Strategy logic is
embedded in `decision.coded_signal` so Studio backtest executes the intended
idea instead of falling back through generic `strategyType` handling.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.generate_intraday_strategy_candidates import (  # noqa: E402
    BACKTEST_PROTOCOL,
    GENERATED_AT,
    SOURCES,
    Candidate,
    candidates,
    write_json,
)


OUT_ROOT = ROOT / "artifacts" / "public_source_coded_strategy_candidates_20260618"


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
    return _ts(row)[:10]


def _time(row):
    text = _ts(row)
    if len(text) >= 16:
        return text[11:16]
    return ""


def _append(signals, bar, symbol, action, intent, reason, confidence):
    signals.append({
        "timestamp": _ts(bar),
        "time": _ts(bar),
        "symbol": symbol,
        "action": action,
        "side": action,
        "intent": intent,
        "price": _f(bar, "close"),
        "confidence": confidence,
        "reason": reason,
    })


def _series(bars, key):
    return [_f(row, key) for row in bars]


def _sma(values, end, length):
    if length <= 0 or end + 1 < length:
        return None
    total = 0.0
    for idx in range(end - length + 1, end + 1):
        total = total + float(values[idx])
    return total / float(length)


def _std(values, end, length, mean):
    if length <= 1 or end + 1 < length:
        return None
    total = 0.0
    for idx in range(end - length + 1, end + 1):
        diff = float(values[idx]) - mean
        total = total + diff * diff
    return (total / float(length)) ** 0.5


def _ema(values, period):
    out = []
    alpha = 2.0 / (float(period) + 1.0)
    prior = None
    for value in values:
        value = float(value)
        if prior is None:
            prior = value
        else:
            prior = alpha * value + (1.0 - alpha) * prior
        out.append(prior)
    return out


def _rsi(values, period):
    out = []
    gains = []
    losses = []
    prior = None
    avg_gain = None
    avg_loss = None
    for value in values:
        value = float(value)
        if prior is None:
            out.append(None)
            prior = value
            continue
        change = value - prior
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
        if len(gains) < period:
            out.append(None)
        elif len(gains) == period:
            avg_gain = sum(gains[-period:]) / float(period)
            avg_loss = sum(losses[-period:]) / float(period)
            rs = avg_gain / avg_loss if avg_loss and avg_loss > 0 else 999.0
            out.append(100.0 - (100.0 / (1.0 + rs)))
        else:
            avg_gain = ((avg_gain or 0.0) * (period - 1) + gains[-1]) / float(period)
            avg_loss = ((avg_loss or 0.0) * (period - 1) + losses[-1]) / float(period)
            rs = avg_gain / avg_loss if avg_loss and avg_loss > 0 else 999.0
            out.append(100.0 - (100.0 / (1.0 + rs)))
        prior = value
    return out


def _avg_range(highs, lows, end, length):
    if length <= 0 or end + 1 < length:
        return None
    total = 0.0
    for idx in range(end - length + 1, end + 1):
        total = total + abs(float(highs[idx]) - float(lows[idx]))
    return total / float(length)


def _session_vwap_signal(bars, params, symbol, mode):
    threshold = float(params.get("threshold") or 0.001)
    signals = []
    session = ""
    pv = 0.0
    vv = 0.0
    position = ""
    for i, bar in enumerate(bars):
        day = _date(bar)
        if day != session:
            session = day
            pv = 0.0
            vv = 0.0
            position = ""
        typical = (_f(bar, "high") + _f(bar, "low") + _f(bar, "close")) / 3.0
        volume = max(_f(bar, "volume"), 1.0)
        pv = pv + typical * volume
        vv = vv + volume
        if vv <= 0:
            continue
        close = _f(bar, "close")
        vwap = pv / vv
        dist = (close - vwap) / vwap if vwap else 0.0
        if mode == "cross":
            prev_close = _f(bars[i - 1], "close") if i > 0 else close
            if position == "" and prev_close <= vwap and dist > threshold:
                _append(signals, bar, symbol, "BUY", "ENTRY", "vwap_reclaim_long", 0.58)
                position = "LONG"
            elif position == "" and prev_close >= vwap and dist < -threshold:
                _append(signals, bar, symbol, "SELL", "ENTRY", "vwap_reclaim_short", 0.58)
                position = "SHORT"
            elif position == "LONG" and close < vwap:
                _append(signals, bar, symbol, "SELL", "EXIT", "vwap_cross_exit", 0.5)
                position = ""
            elif position == "SHORT" and close > vwap:
                _append(signals, bar, symbol, "BUY", "EXIT", "vwap_cross_exit", 0.5)
                position = ""
        else:
            if position == "" and dist > threshold:
                _append(signals, bar, symbol, "SELL", "ENTRY", "vwap_fade_short", 0.56)
                position = "SHORT"
            elif position == "" and dist < -threshold:
                _append(signals, bar, symbol, "BUY", "ENTRY", "vwap_fade_long", 0.56)
                position = "LONG"
            elif position == "LONG" and close >= vwap:
                _append(signals, bar, symbol, "SELL", "EXIT", "vwap_fade_exit", 0.5)
                position = ""
            elif position == "SHORT" and close <= vwap:
                _append(signals, bar, symbol, "BUY", "EXIT", "vwap_fade_exit", 0.5)
                position = ""
    return signals


def _opening_range_signal(bars, params, symbol, mode):
    after = int(params.get("afterBar") or 1)
    threshold = float(params.get("threshold") or 0.0)
    atr_mult = float(params.get("atrMult") or 0.0)
    highs = _series(bars, "high")
    lows = _series(bars, "low")
    signals = []
    session = ""
    count = 0
    high = None
    low = None
    day_open = None
    position = ""
    for i, bar in enumerate(bars):
        day = _date(bar)
        if day != session:
            session = day
            count = 0
            high = None
            low = None
            day_open = _f(bar, "open")
            position = ""
        if count < after:
            high = _f(bar, "high") if high is None else max(high, _f(bar, "high"))
            low = _f(bar, "low") if low is None else min(low, _f(bar, "low"))
            count = count + 1
            continue
        if high is None or low is None:
            continue
        close = _f(bar, "close")
        prev_close = _f(bars[i - 1], "close") if i > 0 else close
        atr = _avg_range(highs, lows, i - 1, 14) or 0.0
        upper = high + atr_mult * atr
        lower = low - atr_mult * atr
        if mode == "breakout":
            if position == "" and prev_close <= upper and close > upper:
                _append(signals, bar, symbol, "BUY", "ENTRY", "opening_range_breakout_long", 0.62)
                position = "LONG"
            elif position == "" and prev_close >= lower and close < lower:
                _append(signals, bar, symbol, "SELL", "ENTRY", "opening_range_breakout_short", 0.62)
                position = "SHORT"
        elif mode == "failure":
            if position == "" and prev_close > high and close <= high:
                _append(signals, bar, symbol, "SELL", "ENTRY", "opening_price_failure_short", 0.58)
                position = "SHORT"
            elif position == "" and prev_close < low and close >= low:
                _append(signals, bar, symbol, "BUY", "ENTRY", "opening_price_failure_long", 0.58)
                position = "LONG"
            elif position == "" and day_open and abs(close - day_open) / day_open > threshold:
                action = "SELL" if close > day_open else "BUY"
                _append(signals, bar, symbol, action, "ENTRY", "opening_price_stretch_failure", 0.54)
                position = "SHORT" if action == "SELL" else "LONG"
        else:
            if position == "" and prev_close <= upper and close > upper:
                _append(signals, bar, symbol, "BUY", "ENTRY", "acd_atr_breakout_long", 0.63)
                position = "LONG"
            elif position == "" and prev_close >= lower and close < lower:
                _append(signals, bar, symbol, "SELL", "ENTRY", "acd_atr_breakout_short", 0.63)
                position = "SHORT"
    return signals


def _pair_spread_signal(primary, secondary, params, symbol):
    lookback = int(params.get("lookback") or 60)
    z_limit = float(params.get("z") or 2.0)
    beta = float(params.get("beta") or 1.0)
    n = min(len(primary), len(secondary))
    primary = primary[-n:]
    secondary = secondary[-n:]
    spreads = []
    signals = []
    position = ""
    for i in range(n):
        p = _f(primary[i], "close")
        s = _f(secondary[i], "close")
        if p <= 0 or s <= 0:
            continue
        spread = p / (beta * s)
        spreads.append(spread)
        mean = _sma(spreads, i - 1, lookback) if i > 0 else None
        if mean is None:
            continue
        dev = _std(spreads, i - 1, lookback, mean)
        if dev is None or dev <= 0:
            continue
        z = (spread - mean) / dev
        bar = primary[i]
        if position == "" and z < -z_limit:
            _append(signals, bar, symbol, "BUY", "ENTRY", "pair_spread_cheap_primary", 0.6)
            position = "LONG"
        elif position == "" and z > z_limit:
            _append(signals, bar, symbol, "SELL", "ENTRY", "pair_spread_rich_primary", 0.6)
            position = "SHORT"
        elif position == "LONG" and z >= 0:
            _append(signals, bar, symbol, "SELL", "EXIT", "pair_spread_mean_exit", 0.5)
            position = ""
        elif position == "SHORT" and z <= 0:
            _append(signals, bar, symbol, "BUY", "EXIT", "pair_spread_mean_exit", 0.5)
            position = ""
    return signals


def generate_signal(inputs, config, helpers):
    bars = inputs.get("bars") or []
    if not isinstance(bars, list):
        return {"type": "decision_result", "data": {"action": "HOLD", "signals": [], "runtimeSignals": [], "latestSignal": None}}
    params = dict(config.get("parameters") or {})
    input_params = inputs.get("parameters")
    if isinstance(input_params, dict):
        params.update(input_params)
    signal_type = str(config.get("signalType") or "")
    symbol = str(config.get("symbol") or inputs.get("symbol") or "SPY")
    closes = _series(bars, "close")
    highs = _series(bars, "high")
    lows = _series(bars, "low")
    volumes = _series(bars, "volume")
    signals = []
    position = ""

    if signal_type == "pair_spread_zscore":
        pair_payload = inputs.get("context")
        if isinstance(pair_payload, dict):
            pair_bars = pair_payload.get("bars")
            if pair_bars is None and isinstance(pair_payload.get("data"), dict):
                pair_bars = pair_payload.get("data", {}).get("bars")
        else:
            pair_bars = pair_payload
        if not isinstance(pair_bars, list):
            pair_node_payload = inputs.get("pair_market_bars")
            if isinstance(pair_node_payload, dict):
                pair_bars = pair_node_payload.get("bars")
                if pair_bars is None and isinstance(pair_node_payload.get("data"), dict):
                    pair_bars = pair_node_payload.get("data", {}).get("bars")
        if isinstance(pair_bars, list):
            signals = _pair_spread_signal(bars, pair_bars, params, symbol)
    elif signal_type == "vwap_cross":
        signals = _session_vwap_signal(bars, params, symbol, "cross")
    elif signal_type == "vwap_fade":
        signals = _session_vwap_signal(bars, params, symbol, "fade")
    elif signal_type == "opening_range_breakout":
        signals = _opening_range_signal(bars, params, symbol, "breakout")
    elif signal_type == "opening_price_failure":
        signals = _opening_range_signal(bars, params, symbol, "failure")
    elif signal_type == "acd_atr_breakout":
        signals = _opening_range_signal(bars, params, symbol, "acd")
    elif signal_type == "first_hour_continuation":
        after = int(params.get("afterBar") or 4)
        threshold = float(params.get("threshold") or 0.001)
        session = ""
        count = 0
        first_open = None
        direction = ""
        for bar in bars:
            day = _date(bar)
            if day != session:
                session = day
                count = 0
                first_open = _f(bar, "open")
                direction = ""
                position = ""
            count = count + 1
            if count == after and first_open:
                ret = (_f(bar, "close") - first_open) / first_open
                if ret > threshold:
                    direction = "LONG"
                elif ret < -threshold:
                    direction = "SHORT"
            elif count > after and position == "" and direction == "LONG":
                _append(signals, bar, symbol, "BUY", "ENTRY", "first_window_continuation_long", 0.6)
                position = "LONG"
            elif count > after and position == "" and direction == "SHORT":
                _append(signals, bar, symbol, "SELL", "ENTRY", "first_window_continuation_short", 0.6)
                position = "SHORT"
    elif signal_type == "ema_cross":
        fast = int(params.get("fast") or 6)
        slow = int(params.get("slow") or 18)
        fast_ema = _ema(closes, fast)
        slow_ema = _ema(closes, slow)
        for i in range(1, len(bars)):
            if fast_ema[i - 1] <= slow_ema[i - 1] and fast_ema[i] > slow_ema[i] and position != "LONG":
                _append(signals, bars[i], symbol, "BUY", "REVERSE" if position else "ENTRY", "ema_cross_long", 0.58)
                position = "LONG"
            elif fast_ema[i - 1] >= slow_ema[i - 1] and fast_ema[i] < slow_ema[i] and position != "SHORT":
                _append(signals, bars[i], symbol, "SELL", "REVERSE" if position else "ENTRY", "ema_cross_short", 0.58)
                position = "SHORT"
    elif signal_type == "donchian_breakout":
        lookback = int(params.get("lookback") or 20)
        for i in range(lookback, len(bars)):
            prior_high = max(highs[i - lookback:i])
            prior_low = min(lows[i - lookback:i])
            close = closes[i]
            if close > prior_high and position != "LONG":
                _append(signals, bars[i], symbol, "BUY", "REVERSE" if position else "ENTRY", "donchian_breakout_long", 0.6)
                position = "LONG"
            elif close < prior_low and position != "SHORT":
                _append(signals, bars[i], symbol, "SELL", "REVERSE" if position else "ENTRY", "donchian_breakout_short", 0.6)
                position = "SHORT"
    elif signal_type in {"bollinger_reversion", "atr_channel_reversion"}:
        lookback = int(params.get("lookback") or 20)
        z_value = float(params.get("z") or params.get("atrZ") or 2.0)
        for i in range(lookback, len(bars)):
            mean = _sma(closes, i - 1, lookback)
            if mean is None:
                continue
            if signal_type == "atr_channel_reversion":
                dev = _avg_range(highs, lows, i - 1, lookback)
            else:
                dev = _std(closes, i - 1, lookback, mean)
            if dev is None or dev <= 0:
                continue
            upper = mean + z_value * dev
            lower = mean - z_value * dev
            close = closes[i]
            if position == "" and close > upper:
                _append(signals, bars[i], symbol, "SELL", "ENTRY", "band_reversion_short", 0.56)
                position = "SHORT"
            elif position == "" and close < lower:
                _append(signals, bars[i], symbol, "BUY", "ENTRY", "band_reversion_long", 0.56)
                position = "LONG"
            elif position == "LONG" and close >= mean:
                _append(signals, bars[i], symbol, "SELL", "EXIT", "band_reversion_exit", 0.5)
                position = ""
            elif position == "SHORT" and close <= mean:
                _append(signals, bars[i], symbol, "BUY", "EXIT", "band_reversion_exit", 0.5)
                position = ""
    elif signal_type == "bollinger_squeeze_breakout":
        lookback = int(params.get("lookback") or 20)
        width_q = float(params.get("widthQuantile") or 0.2)
        widths = []
        for i in range(len(bars)):
            mean = _sma(closes, i, lookback)
            dev = _std(closes, i, lookback, mean) if mean is not None else None
            widths.append((2.0 * dev / mean) if mean and dev else None)
        for i in range(lookback * 2, len(bars)):
            valid = [item for item in widths[i - lookback:i] if item is not None]
            if not valid or widths[i - 1] is None:
                continue
            threshold_index = int(max(min(width_q, 1.0), 0.0) * (len(valid) - 1))
            threshold_width = sorted(valid)[threshold_index]
            if widths[i - 1] > threshold_width:
                continue
            prior_high = max(highs[i - lookback:i])
            prior_low = min(lows[i - lookback:i])
            if closes[i] > prior_high and position != "LONG":
                _append(signals, bars[i], symbol, "BUY", "REVERSE" if position else "ENTRY", "squeeze_breakout_long", 0.61)
                position = "LONG"
            elif closes[i] < prior_low and position != "SHORT":
                _append(signals, bars[i], symbol, "SELL", "REVERSE" if position else "ENTRY", "squeeze_breakout_short", 0.61)
                position = "SHORT"
    elif signal_type == "rsi_reversion":
        period = int(params.get("period") or 14)
        low = float(params.get("low") or 30)
        high = float(params.get("high") or 70)
        rsi = _rsi(closes, period)
        for i in range(1, len(bars)):
            if rsi[i] is None:
                continue
            if position == "" and rsi[i] <= low:
                _append(signals, bars[i], symbol, "BUY", "ENTRY", "rsi_reversion_long", 0.55)
                position = "LONG"
            elif position == "" and rsi[i] >= high:
                _append(signals, bars[i], symbol, "SELL", "ENTRY", "rsi_reversion_short", 0.55)
                position = "SHORT"
            elif position == "LONG" and rsi[i] >= 50:
                _append(signals, bars[i], symbol, "SELL", "EXIT", "rsi_reversion_exit", 0.5)
                position = ""
            elif position == "SHORT" and rsi[i] <= 50:
                _append(signals, bars[i], symbol, "BUY", "EXIT", "rsi_reversion_exit", 0.5)
                position = ""
    elif signal_type == "rsi_momentum":
        period = int(params.get("period") or 14)
        low = float(params.get("low") or 40)
        high = float(params.get("high") or 60)
        fast = int(params.get("trendFast") or 8)
        slow = int(params.get("trendSlow") or 26)
        rsi = _rsi(closes, period)
        fast_ema = _ema(closes, fast)
        slow_ema = _ema(closes, slow)
        for i in range(1, len(bars)):
            if rsi[i] is None:
                continue
            if position != "LONG" and rsi[i] > high and fast_ema[i] > slow_ema[i]:
                _append(signals, bars[i], symbol, "BUY", "REVERSE" if position else "ENTRY", "rsi_momentum_long", 0.58)
                position = "LONG"
            elif position != "SHORT" and rsi[i] < low and fast_ema[i] < slow_ema[i]:
                _append(signals, bars[i], symbol, "SELL", "REVERSE" if position else "ENTRY", "rsi_momentum_short", 0.58)
                position = "SHORT"
    elif signal_type == "macd_volume_cross":
        fast = int(params.get("fast") or 12)
        slow = int(params.get("slow") or 26)
        sig = int(params.get("signal") or 9)
        macd = []
        fast_ema = _ema(closes, fast)
        slow_ema = _ema(closes, slow)
        for i in range(len(closes)):
            macd.append(fast_ema[i] - slow_ema[i])
        macd_sig = _ema(macd, sig)
        for i in range(1, len(bars)):
            vol_avg = _sma(volumes, i - 1, 20)
            if vol_avg is None or volumes[i] < vol_avg:
                continue
            if macd[i - 1] <= macd_sig[i - 1] and macd[i] > macd_sig[i] and position != "LONG":
                _append(signals, bars[i], symbol, "BUY", "REVERSE" if position else "ENTRY", "macd_volume_long", 0.59)
                position = "LONG"
            elif macd[i - 1] >= macd_sig[i - 1] and macd[i] < macd_sig[i] and position != "SHORT":
                _append(signals, bars[i], symbol, "SELL", "REVERSE" if position else "ENTRY", "macd_volume_short", 0.59)
                position = "SHORT"
    elif signal_type == "keltner_breakout":
        lookback = int(params.get("lookback") or 20)
        mult = float(params.get("atrMult") or 1.5)
        ema = _ema(closes, lookback)
        for i in range(lookback, len(bars)):
            atr = _avg_range(highs, lows, i - 1, lookback)
            if atr is None:
                continue
            upper = ema[i - 1] + mult * atr
            lower = ema[i - 1] - mult * atr
            if closes[i] > upper and position != "LONG":
                _append(signals, bars[i], symbol, "BUY", "REVERSE" if position else "ENTRY", "keltner_breakout_long", 0.6)
                position = "LONG"
            elif closes[i] < lower and position != "SHORT":
                _append(signals, bars[i], symbol, "SELL", "REVERSE" if position else "ENTRY", "keltner_breakout_short", 0.6)
                position = "SHORT"

    latest = signals[-1] if signals else None
    return {
        "type": "decision_result",
        "data": {
            "action": latest.get("action") if latest else "HOLD",
            "signals": signals,
            "runtimeSignals": signals,
            "latestSignal": latest,
            "summary": {"bars": len(bars), "signals": len(signals), "signalType": signal_type},
        },
        "meta": {"engine": "public_source_coded_signal", "noLookahead": True},
    }
'''


def workflow_for(candidate: Candidate, parameters: dict[str, Any] | None = None, *, variant_id: str | None = None) -> dict[str, Any]:
    symbol = candidate.symbols[0]
    effective_parameters = dict(parameters or candidate.parameters)
    workflow_suffix = f"_{variant_id}" if variant_id else ""
    nodes: list[dict[str, Any]] = [
        {
            "nodeId": "market_bars",
            "type": "input.market_bars",
            "title": f"{symbol} Market Bars",
            "config": {
                "symbol": symbol,
                "symbols": [symbol],
                "timeframe": BACKTEST_PROTOCOL["timeframe"],
                "lookbackBars": 5000,
            },
            "outputObjectType": "market_bars",
        }
    ]
    edges = [
        {"fromNodeId": "market_bars", "toNodeId": "coded_signal", "fromPath": "$.data.bars", "toInputKey": "bars"}
    ]
    if len(candidate.symbols) > 1:
        pair_symbol = candidate.symbols[1]
        nodes.append(
            {
                "nodeId": "pair_market_bars",
                "type": "input.market_bars",
                "title": f"{pair_symbol} Pair Market Bars",
                "config": {
                    "symbol": pair_symbol,
                    "symbols": [pair_symbol],
                    "timeframe": BACKTEST_PROTOCOL["timeframe"],
                    "lookbackBars": 5000,
                },
                "outputObjectType": "market_bars",
            }
        )
        edges.append(
            {
                "fromNodeId": "pair_market_bars",
                "toNodeId": "coded_signal",
                "fromPath": "$.data.bars",
                "toInputKey": "context",
            }
        )
    nodes.append(
        {
            "nodeId": "coded_signal",
            "type": "decision.coded_signal",
            "title": "Public Source Coded Signal",
            "config": {
                "entryFunction": "generate_signal",
                "sourceCode": CODED_SIGNAL_SOURCE,
                "symbol": symbol,
                "signalType": candidate.signal_type,
                "parameters": effective_parameters,
                "noLookahead": True,
                "decisionTime": "bar_close",
            },
            "outputObjectType": "decision_result",
        }
    )
    return {
        "workflowId": f"research_coded_{candidate.candidate_id}{workflow_suffix}",
        "name": f"{candidate.name} coded{f' {variant_id}' if variant_id else ''}",
        "description": candidate.theory,
        "runtimeMode": "research",
        "metadata": {
            "researchCandidateId": candidate.candidate_id,
            "sourceUrl": SOURCES[candidate.source_key]["url"],
            "generatedAt": GENERATED_AT,
            "stage": "coded_signal_candidate_workflow",
            "supersedes": f"research_{candidate.candidate_id}",
            "variantId": variant_id,
            "effectiveParameters": effective_parameters,
        },
        "nodes": nodes,
        "edges": edges,
        "executionProfile": {
            "symbol": symbol,
            "timeframe": BACKTEST_PROTOCOL["timeframe"],
            "subscriptionTargets": [
                {"symbol": item, "timeframe": BACKTEST_PROTOCOL["timeframe"]} for item in candidate.symbols
            ],
            "runtimeMode": "research",
        },
        "universeSpec": {"symbols": list(candidate.symbols), "primaryTimeframe": BACKTEST_PROTOCOL["timeframe"]},
        "outputNodeId": "coded_signal",
        "outputContract": {"type": "decision_result", "publishable": True},
    }


def spec_for(candidate: Candidate) -> dict[str, Any]:
    source = SOURCES[candidate.source_key]
    variant_workflows = []
    for index, params in enumerate(candidate.variants, start=1):
        merged = {**candidate.parameters, **params}
        variant_id = f"v{index}"
        variant_workflows.append(
            {
                "variantId": f"{candidate.candidate_id}-{variant_id}",
                "workflowId": f"research_coded_{candidate.candidate_id}_{variant_id}",
                "parameters": merged,
            }
        )
    return {
        "candidateId": candidate.candidate_id,
        "name": f"{candidate.name} coded",
        "generatedAt": GENERATED_AT,
        "status": "pending_studio_backtest",
        "source": source,
        "sourceSummary": source["summary"],
        "theory": candidate.theory,
        "workflow": workflow_for(candidate),
        "variantWorkflows": variant_workflows,
        "parameterVariants": candidate.variants,
        "implementableFields": {
            "symbols": list(candidate.symbols),
            "timeframe": BACKTEST_PROTOCOL["timeframe"],
            "signalType": candidate.signal_type,
            "signalNode": "decision.coded_signal",
            "parameters": candidate.parameters,
            "nodeTypes": ["input.market_bars", "decision.coded_signal"],
            "backtestProtocol": BACKTEST_PROTOCOL,
        },
        "noLookahead": {
            "statement": "The coded signal iterates bars chronologically and emits signals at completed bar timestamps; Studio backtest fills on next_bar_open.",
            "guards": [
                "Rolling statistics use prior windows or current completed values only; no future bars are referenced.",
                "Opening/session features reset by observed timestamp date and wait until the required range bars exist.",
                "VWAP uses cumulative same-session price-volume through the current completed bar.",
                "Backtest parameters are predeclared and injected as Studio strategyInputs before OOS/paper evaluation.",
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
    items = []
    base = dict(spec["implementableFields"]["parameters"])
    for variant_id, params in enumerate(spec["parameterVariants"], start=1):
        merged = {**base, **params}
        variant_workflow_id = f"research_coded_{spec['candidateId']}_v{variant_id}"
        for window_name in ["inSample", "outOfSample", "paperObservation"]:
            window = BACKTEST_PROTOCOL["windows"][window_name]
            items.append(
                {
                    "candidateId": spec["candidateId"],
                    "variantId": f"{spec['candidateId']}-v{variant_id}",
                    "window": window_name,
                    "workflowId": variant_workflow_id,
                    "symbols": spec["implementableFields"]["symbols"],
                    "timeframe": BACKTEST_PROTOCOL["timeframe"],
                    "startTime": window["startTime"],
                    "endTime": window["endTime"],
                    "parameters": {"strategyInputs": {"parameters": merged}},
                    "execution": BACKTEST_PROTOCOL["execution"],
                    "tags": ["public-source-coded-candidate", spec["candidateId"], window_name],
                }
            )
    return {"candidateId": spec["candidateId"], "workflowId": spec["workflow"]["workflowId"], "items": items}


def research_payload(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": f"{spec['candidateId']} {spec['name']}",
        "description": json.dumps(spec, ensure_ascii=False, indent=2),
        "contentFormat": "markdown",
        "sourceUrl": spec["source"]["url"],
        "author": "Codex coded public-source research run 2026-06-18",
        "symbolsMentioned": spec["implementableFields"]["symbols"],
        "timeframesMentioned": [BACKTEST_PROTOCOL["timeframe"]],
        "tags": ["intraday", "candidate-workflow", "public-source", "coded-signal", "pending-backtest"],
        "rightsStatus": "public_summary",
        "note": "Coded workflow/SPEC draft only. Backtest, simulation, and optimization must be run by Studio services.",
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", default=str(OUT_ROOT))
    args = parser.parse_args()
    out = Path(args.output_dir)
    specs = [spec_for(item) for item in candidates()]
    candidate_by_id = {item.candidate_id: item for item in candidates()}
    for spec in specs:
        write_json(out / "specs" / f"{spec['candidateId']}.json", spec)
        write_json(out / "workflows" / f"{spec['workflow']['workflowId']}.json", spec["workflow"])
        candidate = candidate_by_id[spec["candidateId"]]
        for index, params in enumerate(candidate.variants, start=1):
            merged = {**candidate.parameters, **params}
            variant_workflow = workflow_for(candidate, merged, variant_id=f"v{index}")
            write_json(out / "workflows" / f"{variant_workflow['workflowId']}.json", variant_workflow)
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
        "note": "Coded-signal rebuild of public-source paper/practitioner candidates to avoid unsupported strategyType fallback.",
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
        "# Public Source Coded Strategy Candidate Experiment",
        "",
        f"Generated at: {GENERATED_AT}",
        "",
        "Status: coded workflow/SPEC candidates generated; official Studio backtest/simulation pending.",
        "",
        "## Pending Studio Backtest",
    ]
    md.extend(f"- {spec['candidateId']} {spec['name']} -> {spec['workflow']['workflowId']}" for spec in specs)
    (out / "experiment_log.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
