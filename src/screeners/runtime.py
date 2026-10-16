"""Deterministic state machines used by the live Screener runtime."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ati_shared_sdk.common.market_hours import is_us_equity_trading_day


class ScreenerRuntimeState(StrEnum):
    STOPPED = "STOPPED"
    PREPARING = "PREPARING"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    DEGRADED = "DEGRADED"
    RECOVERING = "RECOVERING"
    ERROR = "ERROR"
    ADAPTER_UNAVAILABLE = "ADAPTER_UNAVAILABLE"


class EvaluationStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    PENDING = "PENDING"
    ERROR = "ERROR"


@dataclass(slots=True, frozen=True)
class SessionWindow:
    timezone_name: str
    start: time
    end: time
    active_weekdays: frozenset[int] = frozenset({0, 1, 2, 3, 4})

    @classmethod
    def from_definition(
        cls,
        *,
        timezone_name: str,
        session_start: str,
        session_end: str,
        active_weekdays: Sequence[int] = (0, 1, 2, 3, 4),
    ) -> "SessionWindow":
        try:
            ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("screener_runtime_timezone_invalid") from exc
        weekdays = frozenset(int(day) for day in active_weekdays)
        if not weekdays or any(day < 0 or day > 6 for day in weekdays):
            raise ValueError("screener_runtime_weekdays_invalid")
        start = _parse_clock(session_start)
        end = _parse_clock(session_end)
        if start >= end:
            raise ValueError("screener_runtime_session_window_invalid")
        return cls(
            timezone_name=timezone_name,
            start=start,
            end=end,
            active_weekdays=weekdays,
        )

    def localize(self, moment: datetime) -> datetime:
        normalized = (
            moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
        )
        return normalized.astimezone(ZoneInfo(self.timezone_name))

    def session_date(self, moment: datetime) -> date | None:
        local = self.localize(moment)
        if local.weekday() not in self.active_weekdays:
            return None
        if not is_us_equity_trading_day(local.date()):
            return None
        if not self.start <= local.time().replace(tzinfo=None) < self.end:
            return None
        return local.date()

    def is_active(self, moment: datetime) -> bool:
        return self.session_date(moment) is not None

    def next_open(self, moment: datetime) -> datetime:
        local = self.localize(moment)
        for offset in range(370):
            day = local.date() + timedelta(days=offset)
            opening = datetime.combine(day, self.start, tzinfo=ZoneInfo(self.timezone_name))
            if (day.weekday() in self.active_weekdays and is_us_equity_trading_day(day)
                    and opening > local):
                return opening.astimezone(timezone.utc)
        raise ValueError("screener_runtime_no_next_session")

    def close_at(self, moment: datetime) -> datetime:
        local = self.localize(moment)
        return datetime.combine(local.date(), self.end, tzinfo=ZoneInfo(self.timezone_name)).astimezone(timezone.utc)


@dataclass(slots=True)
class RuntimeCandidate:
    symbol_key: str
    symbol: str
    contract: dict[str, Any]
    source_ranks: dict[str, int]
    entered_at: datetime
    last_seen_at: datetime
    expires_at: datetime | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    result_status: str = "PENDING_FIELDS"


@dataclass(slots=True, frozen=True)
class CandidateDelta:
    entered: tuple[str, ...] = ()
    retained: tuple[str, ...] = ()
    pending_exit: tuple[str, ...] = ()
    reentered: tuple[str, ...] = ()


class CandidateMembership:
    """Full-replace source membership with ALL intersection and exit TTL."""

    def __init__(self, source_ids: Sequence[str], *, ttl_seconds: int) -> None:
        normalized = tuple(str(item).strip() for item in source_ids if str(item).strip())
        if not normalized or len(normalized) != len(set(normalized)):
            raise ValueError("screener_runtime_discovery_sources_invalid")
        if ttl_seconds < 1:
            raise ValueError("screener_runtime_candidate_ttl_invalid")
        self.source_ids = normalized
        self.ttl = timedelta(seconds=ttl_seconds)
        self.source_memberships: dict[str, dict[str, dict[str, Any]]] = {}
        self.candidates: dict[str, RuntimeCandidate] = {}

    def replace_source(
        self,
        source_id: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        received_at: datetime,
    ) -> CandidateDelta:
        if source_id not in self.source_ids:
            raise ValueError("screener_runtime_discovery_source_unknown")
        now = _as_utc(received_at)
        replacement: dict[str, dict[str, Any]] = {}
        for row in rows:
            symbol_key = str(row.get("symbolKey") or "").strip()
            symbol = str(row.get("symbol") or "").strip()
            if not symbol_key or not symbol:
                raise ValueError("screener_runtime_symbol_identity_invalid")
            if symbol_key in replacement:
                raise ValueError("screener_runtime_symbol_duplicate")
            replacement[symbol_key] = {
                "symbol": symbol,
                "contract": dict(row.get("contract") or {}),
                "rank": int(row.get("rank") or 0),
            }
        self.source_memberships[source_id] = replacement
        if any(source not in self.source_memberships for source in self.source_ids):
            return CandidateDelta()

        intersection = set(self.source_memberships[self.source_ids[0]])
        for source in self.source_ids[1:]:
            intersection.intersection_update(self.source_memberships[source])

        entered: list[str] = []
        retained: list[str] = []
        reentered: list[str] = []
        pending_exit: list[str] = []
        for symbol_key in sorted(intersection):
            rows_by_source = {
                source: self.source_memberships[source][symbol_key]
                for source in self.source_ids
            }
            existing = self.candidates.get(symbol_key)
            source_ranks = {
                source: int(payload["rank"])
                for source, payload in rows_by_source.items()
            }
            representative = rows_by_source[self.source_ids[0]]
            if existing is None:
                self.candidates[symbol_key] = RuntimeCandidate(
                    symbol_key=symbol_key,
                    symbol=str(representative["symbol"]),
                    contract=dict(representative["contract"]),
                    source_ranks=source_ranks,
                    entered_at=now,
                    last_seen_at=now,
                )
                entered.append(symbol_key)
                continue
            if existing.expires_at is not None:
                reentered.append(symbol_key)
            else:
                retained.append(symbol_key)
            existing.source_ranks = source_ranks
            existing.last_seen_at = now
            existing.expires_at = None

        for symbol_key, candidate in sorted(self.candidates.items()):
            if symbol_key in intersection or candidate.expires_at is not None:
                continue
            candidate.expires_at = now + self.ttl
            pending_exit.append(symbol_key)
        return CandidateDelta(
            entered=tuple(entered),
            retained=tuple(retained),
            pending_exit=tuple(pending_exit),
            reentered=tuple(reentered),
        )

    def expire(self, moment: datetime) -> tuple[RuntimeCandidate, ...]:
        now = _as_utc(moment)
        expired = tuple(
            candidate
            for candidate in self.candidates.values()
            if candidate.expires_at is not None and candidate.expires_at <= now
        )
        for candidate in expired:
            self.candidates.pop(candidate.symbol_key, None)
        return tuple(sorted(expired, key=lambda item: item.symbol_key))

    def active(self) -> tuple[RuntimeCandidate, ...]:
        return tuple(
            sorted(
                (
                    candidate
                    for candidate in self.candidates.values()
                    if candidate.expires_at is None
                ),
                key=lambda item: (
                    sum(item.source_ranks.values()),
                    item.symbol_key,
                ),
            )
        )


@dataclass(slots=True, frozen=True)
class FilterEvaluation:
    status: EvaluationStatus
    conditions: tuple[dict[str, Any], ...]
    code: str | None = None


def evaluate_filters(
    fields: Mapping[str, Any], conditions: Sequence[Mapping[str, Any]]
) -> FilterEvaluation:
    results: list[dict[str, Any]] = []
    has_pending = False
    has_error = False
    has_failure = False
    for condition in conditions:
        field_key = str(condition.get("fieldKey") or "")
        operator = str(condition.get("operator") or "")
        expected = condition.get("value")
        actual = fields.get(field_key)
        if actual is None:
            matched: bool | None = None
            status = EvaluationStatus.PENDING
            has_pending = True
        else:
            try:
                matched = evaluate_condition(actual, operator, expected)
                status = EvaluationStatus.PASS if matched else EvaluationStatus.FAIL
                has_failure = has_failure or not matched
            except (TypeError, ValueError):
                matched = None
                status = EvaluationStatus.ERROR
                has_error = True
        results.append(
            {
                "fieldKey": field_key,
                "operator": operator,
                "expected": expected,
                "actual": actual,
                "matched": matched,
                "status": status.value,
            }
        )
    if has_error:
        return FilterEvaluation(
            EvaluationStatus.ERROR,
            tuple(results),
            "screener_filter_evaluation_error",
        )
    if has_failure:
        return FilterEvaluation(EvaluationStatus.FAIL, tuple(results))
    if has_pending:
        return FilterEvaluation(
            EvaluationStatus.PENDING,
            tuple(results),
            "screener_filter_field_pending",
        )
    return FilterEvaluation(EvaluationStatus.PASS, tuple(results))


def evaluate_condition(actual: Any, operator: str, expected: Any) -> bool:
    if operator == "EQ":
        return actual == expected
    if operator == "NE":
        return actual != expected
    if operator == "GT":
        return actual > expected
    if operator == "GTE":
        return actual >= expected
    if operator == "LT":
        return actual < expected
    if operator == "LTE":
        return actual <= expected
    if operator == "BETWEEN":
        if (
            not isinstance(expected, Sequence)
            or isinstance(expected, (str, bytes))
            or len(expected) != 2
        ):
            raise ValueError("screener_filter_between_value_invalid")
        return expected[0] <= actual <= expected[1]
    if operator == "IN":
        if not isinstance(expected, Sequence) or isinstance(expected, (str, bytes)):
            raise ValueError("screener_filter_in_value_invalid")
        return actual in expected
    raise ValueError("screener_filter_operator_invalid")


@dataclass(slots=True, frozen=True)
class HodEvent:
    event_id: str
    symbol_key: str
    previous_high: float
    current_high: float
    price: float
    occurred_at: datetime
    source_sequence: int
    detector_version: str


@dataclass(slots=True, frozen=True)
class HodUpdate:
    status: EvaluationStatus
    event: HodEvent | None = None
    code: str | None = None


@dataclass(slots=True)
class _HodState:
    high: float
    last_event_at: datetime | None = None


class HighOfDayDetector:
    def __init__(
        self,
        *,
        definition_id: str,
        session_id: str,
        min_break_pct: float,
        cooldown_seconds: int,
        detector_version: str = "new-high-of-day.v1",
    ) -> None:
        if min_break_pct < 0 or cooldown_seconds < 0:
            raise ValueError("screener_hod_config_invalid")
        self.definition_id = definition_id
        self.session_id = session_id
        self.min_break_pct = float(min_break_pct)
        self.cooldown = timedelta(seconds=cooldown_seconds)
        self.detector_version = detector_version
        self._states: dict[str, _HodState] = {}

    def seed(self, symbol_key: str, historical_high: float) -> None:
        if historical_high <= 0:
            raise ValueError("screener_hod_seed_invalid")
        self._states[symbol_key] = _HodState(high=float(historical_high))

    def remove(self, symbol_key: str) -> None:
        self._states.pop(symbol_key, None)

    def update(
        self,
        symbol_key: str,
        *,
        price: float | None,
        occurred_at: datetime,
        source_sequence: int,
    ) -> HodUpdate:
        state = self._states.get(symbol_key)
        if state is None:
            return HodUpdate(
                EvaluationStatus.PENDING, code="screener_hod_history_seed_pending"
            )
        if price is None or price <= 0:
            return HodUpdate(
                EvaluationStatus.PENDING, code="screener_hod_price_pending"
            )
        now = _as_utc(occurred_at)
        threshold = state.high * (1 + self.min_break_pct / 100.0)
        if float(price) <= threshold:
            return HodUpdate(EvaluationStatus.FAIL)
        previous = state.high
        state.high = float(price)
        if state.last_event_at is not None and now - state.last_event_at < self.cooldown:
            return HodUpdate(
                EvaluationStatus.PASS, code="screener_hod_cooldown_active"
            )
        state.last_event_at = now
        event_payload = {
            "definitionId": self.definition_id,
            "sessionId": self.session_id,
            "symbolKey": symbol_key,
            "currentHigh": state.high,
            "occurredAt": now.isoformat(),
            "sourceSequence": int(source_sequence),
            "detectorVersion": self.detector_version,
        }
        event_id = "hod-" + hashlib.sha256(
            json.dumps(event_payload, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()[:32]
        return HodUpdate(
            EvaluationStatus.PASS,
            event=HodEvent(
                event_id=event_id,
                symbol_key=symbol_key,
                previous_high=previous,
                current_high=state.high,
                price=float(price),
                occurred_at=now,
                source_sequence=int(source_sequence),
                detector_version=self.detector_version,
            ),
        )


def _parse_clock(value: str) -> time:
    try:
        parsed = time.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("screener_runtime_session_time_invalid") from exc
    if parsed.tzinfo is not None:
        raise ValueError("screener_runtime_session_time_invalid")
    return parsed


def _as_utc(value: datetime) -> datetime:
    return (
        value.astimezone(timezone.utc)
        if value.tzinfo is not None
        else value.replace(tzinfo=timezone.utc)
    )


__all__ = [
    "CandidateDelta",
    "CandidateMembership",
    "EvaluationStatus",
    "FilterEvaluation",
    "HighOfDayDetector",
    "HodEvent",
    "HodUpdate",
    "RuntimeCandidate",
    "ScreenerRuntimeState",
    "SessionWindow",
    "evaluate_condition",
    "evaluate_filters",
]
