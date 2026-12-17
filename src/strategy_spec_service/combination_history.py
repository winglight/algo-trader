"""Historical input preparation for isolated combination instances.

MarketData's historical API exposes authoritative interval boundaries and may use
end-labelled timestamps. Normalize to interval starts once, hash original rows,
and validate the entire scored RTH interval before handing data to the CPU runner.
Missing cache ranges are queued through Market Data; strategy execution stays isolated.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Any, Mapping

from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner, HistoryRequirement
from ati_shared_sdk.common.market_data.api import MarketDataServiceError, MarketDataServiceResponseError
from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_timeframe_token, require_fixed_bar_timeframe_seconds
from .combination_calendar import CashEquityCalendar
from .combination_jobs import input_digest
from .combination_refresh import ReportInputsUnavailable


@dataclass(frozen=True)
class PreparedHistory:
    bars: tuple[dict[str, Any], ...]
    warmup_bars: tuple[dict[str, Any], ...]
    manifest: Mapping[str, Any]


def _utc(value):
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ReportInputsUnavailable('REPORT_BAR_TIMEZONE_MISSING')
    return value.astimezone(timezone.utc)


def _validate_rows(payload, *, symbol, timeframe, interval, selected_at, session, requirement, request_start, sessions, require_contiguous_context=False, rth_context_only=False, schedule_backfill=True, query_symbol=None):
    query_symbol = query_symbol or symbol
    if (payload.symbol != query_symbol or normalize_workflow_timeframe_token(payload.timeframe) != timeframe
            or payload.count != len(payload.items)):
        raise ReportInputsUnavailable('REPORT_HISTORY_IDENTITY_MISMATCH')
    proof = getattr(payload, 'source_coverage', None)
    source_proven = bool(isinstance(proof, dict) and proof.get('complete') is True
        and proof.get('basis') == 'ib-successful-all-chunks.v1' and proof.get('symbol') == query_symbol
        and normalize_workflow_timeframe_token(proof.get('timeframe', '')) == timeframe
        and _utc(proof['start']) <= request_start and _utc(proof['end']) >= _utc(session['sessionClose']))
    raw = []
    normalized = []
    opening, close = _utc(session['sessionOpen']), _utc(session['sessionClose'])
    previous = None
    closures = set()
    for bar in payload.items:
        # Never infer which side of a bucket an ambiguous raw timestamp names.
        if bar.start is None or bar.end is None:
            raise ReportInputsUnavailable('REPORT_BAR_BOUNDARY_MISSING')
        start, end, stamp = _utc(bar.start), _utc(bar.end), _utc(bar.timestamp)
        if end - start != interval or stamp not in {start, end} or (previous is not None and start < previous):
            raise ReportInputsUnavailable('REPORT_BAR_BOUNDARY_INVALID')
        # Both query endpoints are inclusive and timestamp labels can name the
        # interval end. Exclude complete buckets outside the requested window.
        if start >= close or end <= request_start:
            continue
        if bar.is_closed is False:
            raise ReportInputsUnavailable('REPORT_BAR_NOT_CLOSED')
        if start < request_start or end > close:
            raise ReportInputsUnavailable('REPORT_BAR_OUTSIDE_REQUEST')
        raw.append(bar.model_dump(mode='json'))
        values = {key: getattr(bar, key) for key in ('open', 'high', 'low', 'close', 'volume')}
        if any(value is None or isinstance(value, bool) or not math.isfinite(value) for value in values.values()):
            raise ReportInputsUnavailable('REPORT_BAR_VALUES_INVALID')
        if (min(values[key] for key in ('open', 'high', 'low', 'close')) <= 0 or values['volume'] < 0
                or values['low'] > min(values['open'], values['close'])
                or values['high'] < max(values['open'], values['close']) or values['low'] > values['high']):
            raise ReportInputsUnavailable('REPORT_BAR_VALUES_INVALID')
        closures.add('provider-closed' if bar.is_closed is True else 'elapsed-explicit-interval')
        normalized_bar = {**values, 'symbol': symbol, 'timeframe': timeframe,
                          'timestamp': start.isoformat(), 'start': start.isoformat(),
                          'end': end.isoformat(), 'is_closed': True}
        if previous == start:
            # The shared cache may hold the same interval under start and end
            # labels. Collapse identical economics; conflicting prices stay an error.
            if normalized[-1] != normalized_bar:
                raise ReportInputsUnavailable('REPORT_BAR_BOUNDARY_INVALID')
            continue
        previous = start
        normalized.append(normalized_bar)
    scored = tuple(bar for bar in normalized if selected_at <= _utc(bar['start']) < close)
    warmup = tuple(bar for bar in normalized if _utc(bar['end']) <= selected_at)
    if rth_context_only:
        warmup = tuple(bar for bar in warmup if any(not day.closed
            and day.session_open <= _utc(bar['start']) and _utc(bar['end']) <= day.session_close for day in sessions))
    expected = []
    stamp = selected_at
    if not opening <= stamp < close or (stamp - opening) % interval:
        raise ReportInputsUnavailable('REPORT_SELECTED_BAR_ALIGNMENT_INVALID')
    while stamp < close:
        expected.append(stamp)
        stamp += interval
    if source_proven:
        if not scored or _utc(scored[-1]['end']) != close:
            raise ReportInputsUnavailable('REPORT_SCORED_BARS_INCOMPLETE')
    elif stamp != close or [_utc(bar['timestamp']) for bar in scored] != expected:
        raise ReportInputsUnavailable('REPORT_SCORED_BARS_INCOMPLETE')
    # Check the actual preceding RTH bar slots, not just a row count (which could
    # be inflated by extended-hours observations or duplicate rows).
    required_warmup = []
    for day in sessions:
        if day.closed:
            continue
        stamp = day.session_open
        while stamp + interval <= min(day.session_close, selected_at):
            if stamp >= request_start:
                required_warmup.append(stamp)
            stamp += interval
    if not require_contiguous_context:
        required_warmup = required_warmup[-requirement.bar_warmup:] if requirement.bar_warmup else []
    observed_warmup = {_utc(bar['timestamp']) for bar in warmup}
    if not source_proven and (len(required_warmup) < requirement.bar_warmup or any(stamp not in observed_warmup for stamp in required_warmup)):
        raise ReportInputsUnavailable('REPORT_WARMUP_BARS_INCOMPLETE')
    coverage = HistoryCoveragePlanner().first_evaluation(warmup + scored, requirement, selected_at)
    if not coverage.ready:
        raise ReportInputsUnavailable('REPORT_WARMUP_COVERAGE_INCOMPLETE')
    manifest = {'schemaVersion': 'report-history-content.v1',
                'source': 'market-data/verified-provider' if source_proven else 'market-data/shared-cache',
                'sourceIdentity': {'symbol': query_symbol, 'timeframe': timeframe},
                'request': {'start': request_start.isoformat(), 'end': close.isoformat(), 'scheduleBackfill': schedule_backfill and not source_proven, 'verifiedProviderRange': source_proven},
                'normalizationVersion': 'explicit-interval-start.v1', 'closureEvidence': sorted(closures),
                'sourceSessionPolicy': 'cash-RTH-context-only' if rth_context_only else 'preserve-returned-causal-context',
                'sourceCoverage': proof if source_proven else None,
                'missingScoredSlots': len(expected)-len(scored),
                'initialStatePolicy': 'canonical-initial-state-at-fixed-source-start' if require_contiguous_context else 'canonical-initial-state-at-source-start',
                'stateSourceStart': request_start.isoformat(),
                'scoredSessionPolicy': 'XNYS-cash-RTH',
                'adjustmentView': 'provider-unspecified',
                'rawContentHash': input_digest({'rows': raw}),
                'normalizedContentHash': input_digest({'warmup': warmup, 'scored': scored}),
                'requiredHistory': requirement.as_dict(), 'coverage': coverage.as_dict(),
                'calendarHashes': [day.calendar_hash for day in sessions],
                'warmupCount': len(warmup), 'scoredCount': len(scored)}
    return PreparedHistory(scored, warmup, manifest)


class CachedReportHistoryProvider:
    def __init__(self, market_data_client, *, calendar=None, clock=None):
        self.client = market_data_client
        self.calendar = calendar or CashEquityCalendar()
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def prepare(self, *, symbol, timeframe, selected_at, session, requirement, history_anchor=None, require_contiguous_context=False, rth_context_only=False, history_alias=None):
        selected_at = _utc(selected_at)
        timeframe = normalize_workflow_timeframe_token(timeframe)
        seconds = require_fixed_bar_timeframe_seconds(timeframe)
        if seconds <= 0 or 1200 % seconds or 23400 % seconds or 12600 % seconds:
            raise ReportInputsUnavailable('REPORT_BAR_ALIGNMENT_UNSUPPORTED')
        close = _utc(session['sessionClose'])
        if _utc(self.clock()) < close + timedelta(minutes=5):
            raise ReportInputsUnavailable('REPORT_SESSION_NOT_FINAL')
        requirement = HistoryRequirement.coerce(requirement)
        anchor = _utc(history_anchor) if history_anchor is not None else selected_at
        if anchor > selected_at:
            raise ReportInputsUnavailable('REPORT_HISTORY_ANCHOR_AFTER_SELECTION')
        if require_contiguous_context and history_anchor is None:
            raise ReportInputsUnavailable('REPORT_STATE_SOURCE_ANCHOR_REQUIRED')
        start = min(HistoryCoveragePlanner.conservative_start(anchor, requirement, bar_interval_seconds=seconds),
                    anchor - timedelta(days=14))
        # This is an acquisition bound, never a substitute for exact readiness.
        if anchor - start > timedelta(days=366):
            raise ReportInputsUnavailable('REPORT_HISTORY_REQUIREMENT_TOO_LARGE')
        start -= timedelta(seconds=start.timestamp() % seconds)
        sessions = []
        day = start.date()
        while day <= selected_at.date():
            sessions.append(await self.calendar.session(day))
            day += timedelta(days=1)

        async def validate(payload, *, schedule_backfill=False, query_symbol=None):
            return await asyncio.to_thread(_validate_rows, payload, symbol=symbol, timeframe=timeframe,
                interval=timedelta(seconds=seconds), selected_at=selected_at, session=session,
                requirement=requirement, request_start=start, sessions=tuple(sessions),
                require_contiguous_context=require_contiguous_context, rth_context_only=rth_context_only,
                schedule_backfill=schedule_backfill, query_symbol=query_symbol)

        verified = getattr(self.client, "fetch_verified_historical", None)
        query = dict(symbol=symbol, timeframe=timeframe, start=start, end=close)
        use_verified = callable(verified)
        try:
            payload = await (verified(**query) if use_verified else
                             self.client.fetch_historical(**query, schedule_backfill=True))
        except MarketDataServiceError as exc:
            if not use_verified or isinstance(exc, MarketDataServiceResponseError) and exc.status_code < 500:
                raise ReportInputsUnavailable('REPORT_HISTORY_UNAVAILABLE') from exc
            # A retired symbol may still have a completely cached range.
            try:
                return await validate(await self.client.fetch_historical(**query, schedule_backfill=False))
            except Exception as cache_error:
                if history_alias is None:
                    raise ReportInputsUnavailable('REPORT_HISTORY_UNAVAILABLE') from cache_error
            try:
                query_symbol = history_alias["querySymbol"]
                recovered = await validate(await verified(**{**query, "symbol": query_symbol}), query_symbol=query_symbol)
            except Exception as alias_error:
                raise ReportInputsUnavailable('REPORT_HISTORY_UNAVAILABLE') from alias_error
            if (not recovered.manifest["request"]["verifiedProviderRange"]
                    or recovered.manifest["normalizedContentHash"] != history_alias["normalizedContentHash"]):
                raise ReportInputsUnavailable('REPORT_HISTORY_UNAVAILABLE') from ValueError(
                    'REPORT_HISTORY_ALIAS_CONTENT_MISMATCH')
            return PreparedHistory(recovered.bars, recovered.warmup_bars, {
                **recovered.manifest, "historyAlias": {"replaySymbol": symbol, **history_alias},
            })
        except Exception as exc:
            raise ReportInputsUnavailable('REPORT_HISTORY_UNAVAILABLE') from exc
        return await validate(payload, schedule_backfill=not use_verified)
