"""Domain models for the scanner strategy components."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import math
from typing import Any, Iterable, Mapping, Sequence
import logging
from zoneinfo import ZoneInfo

__all__ = [
    "ScannerScheduleConfig",
    "ScannerSelection",
    "ScannerSubscriptionSpec",
]

logger = logging.getLogger(__name__)


def _coerce_time(value: time | str) -> time:
    if isinstance(value, time):
        return value
    if isinstance(value, str):
        parts = value.strip().split(":")
        if not 1 <= len(parts) <= 3:
            raise ValueError(f"Invalid time string: {value!r}")
        try:
            hours = int(parts[0])
            minutes = int(parts[1]) if len(parts) > 1 else 0
            seconds = int(parts[2]) if len(parts) > 2 else 0
        except ValueError as exc:  # pragma: no cover - defensive
            raise ValueError(f"Invalid time component in {value!r}") from exc
        if not (0 <= hours <= 23 and 0 <= minutes <= 59 and 0 <= seconds <= 59):
            raise ValueError(f"Time components out of range in {value!r}")
        return time(hours, minutes, seconds)
    raise TypeError(f"Unsupported time value: {value!r}")


def _coerce_timezone(name: str | ZoneInfo) -> ZoneInfo:
    if isinstance(name, ZoneInfo):
        return name
    if not isinstance(name, str) or not name.strip():
        raise ValueError("timezone must be a non-empty string")
    try:
        return ZoneInfo(name)
    except Exception as exc:  # pragma: no cover - defensive
        raise ValueError(f"Unknown timezone: {name!r}") from exc


def _normalize_weekdays(values: Iterable[int | str] | None) -> tuple[int, ...] | None:
    if values is None:
        return None
    result: list[int] = []
    for value in values:
        if isinstance(value, str):
            text = value.strip().lower()
            if not text:
                continue
            lookup = {
                "mon": 0,
                "monday": 0,
                "tue": 1,
                "tues": 1,
                "tuesday": 1,
                "wed": 2,
                "wednesday": 2,
                "thu": 3,
                "thurs": 3,
                "thursday": 3,
                "fri": 4,
                "friday": 4,
                "sat": 5,
                "saturday": 5,
                "sun": 6,
                "sunday": 6,
            }
            if text not in lookup:
                raise ValueError(f"Unknown weekday identifier: {value!r}")
            result.append(lookup[text])
        elif isinstance(value, int):
            if not 0 <= value <= 6:
                raise ValueError("weekday values must be between 0 (Monday) and 6 (Sunday)")
            result.append(value)
        else:  # pragma: no cover - defensive
            raise TypeError("weekdays must be integers or weekday strings")
    if not result:
        return None
    return tuple(sorted(dict.fromkeys(result)))


@dataclass(slots=True, frozen=True)
class ScannerScheduleConfig:
    """Represents the cadence with which a scanner strategy executes."""

    frequency: str = "daily"
    time_of_day: time = time(13, 30)
    timezone: str | ZoneInfo = "UTC"
    weekdays: Sequence[int | str] | None = None
    day_of_month: int | None = None
    offset_seconds: int = 0

    def __post_init__(self) -> None:
        frequency = self.frequency.lower().strip()
        if frequency not in {"hourly", "daily", "weekly", "monthly"}:
            raise ValueError("frequency must be one of 'hourly', 'daily', 'weekly' or 'monthly'")
        object.__setattr__(self, "frequency", frequency)
        object.__setattr__(self, "time_of_day", _coerce_time(self.time_of_day))
        tzinfo = _coerce_timezone(self.timezone)
        object.__setattr__(self, "timezone", tzinfo.key if hasattr(tzinfo, "key") else str(tzinfo))
        normalized_weekdays = _normalize_weekdays(self.weekdays)
        if frequency == "weekly" and not normalized_weekdays:
            raise ValueError("weekly schedules require at least one weekday")
        if normalized_weekdays is not None:
            object.__setattr__(self, "weekdays", normalized_weekdays)
        if frequency == "monthly":
            day = self.day_of_month if self.day_of_month is not None else 1
            if not 1 <= day <= 31:
                raise ValueError("day_of_month must be between 1 and 31 for monthly schedules")
            object.__setattr__(self, "day_of_month", day)
        elif self.day_of_month is not None:
            raise ValueError("day_of_month is only valid for monthly schedules")
        if not isinstance(self.offset_seconds, int):
            raise TypeError("offset_seconds must be an integer number of seconds")

    @property
    def tzinfo(self) -> ZoneInfo:
        """Return the :class:`~zoneinfo.ZoneInfo` instance for the configured timezone."""

        return _coerce_timezone(self.timezone)

    def describe(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation of the schedule."""

        payload: dict[str, Any] = {
            "frequency": self.frequency,
            "time_of_day": self.time_of_day.strftime("%H:%M:%S"),
            "timezone": self.timezone,
            "offset_seconds": self.offset_seconds,
        }
        if self.weekdays:
            payload["weekdays"] = list(self.weekdays)
        if self.day_of_month is not None:
            payload["day_of_month"] = self.day_of_month
        return payload

    def next_run(self, *, after: datetime | None = None) -> datetime:
        """Return the next scheduled run after ``after`` (defaults to ``now``)."""

        tz = self.tzinfo
        after = after.astimezone(tz) if after is not None else datetime.now(tz)
        candidate = datetime.combine(after.date(), self.time_of_day, tzinfo=tz)
        if self.offset_seconds:
            candidate += timedelta(seconds=self.offset_seconds)

        if self.frequency == "hourly":
            if candidate <= after:
                delta_seconds = (after - candidate).total_seconds()
                hours_to_add = math.floor(delta_seconds / 3600) + 1
                candidate += timedelta(hours=hours_to_add)
            return candidate

        if self.frequency == "daily":
            if candidate <= after:
                candidate += timedelta(days=1)
            return candidate

        if self.frequency == "weekly":
            weekdays = self.weekdays or tuple(range(5))
            if candidate.weekday() not in weekdays or candidate <= after:
                candidate = self._next_weekday_datetime(after, weekdays)
            return candidate

        # monthly schedule
        target_day = self.day_of_month or 1
        candidate = self._monthly_candidate(after, target_day)
        if candidate <= after:
            candidate = self._monthly_candidate(after + timedelta(days=1), target_day)
        return candidate

    def _next_weekday_datetime(self, after: datetime, weekdays: Sequence[int]) -> datetime:
        tz = after.tzinfo
        assert tz is not None
        weekday_set = tuple(sorted(dict.fromkeys(int(day) for day in weekdays)))
        for offset in range(0, 8):
            candidate_date = (after + timedelta(days=offset)).date()
            if candidate_date.weekday() not in weekday_set:
                continue
            candidate = datetime.combine(candidate_date, self.time_of_day, tzinfo=tz)
            if self.offset_seconds:
                candidate += timedelta(seconds=self.offset_seconds)
            if candidate > after:
                return candidate
        # fallback a week later
        candidate_date = after.date() + timedelta(days=7)
        candidate = datetime.combine(candidate_date, self.time_of_day, tzinfo=tz)
        if self.offset_seconds:
            candidate += timedelta(seconds=self.offset_seconds)
        return candidate

    def _monthly_candidate(self, after: datetime, target_day: int) -> datetime:
        tz = after.tzinfo
        assert tz is not None
        current_date = after.date()
        year = current_date.year
        month = current_date.month
        day = target_day
        if current_date.day > target_day:
            month += 1
            if month > 12:
                month = 1
                year += 1
        last_day = self._month_length(year, month)
        day = min(day, last_day)
        candidate = datetime.combine(date(year, month, day), self.time_of_day, tzinfo=tz)
        if self.offset_seconds:
            candidate += timedelta(seconds=self.offset_seconds)
        return candidate

    @staticmethod
    def _month_length(year: int, month: int) -> int:
        if month == 2:
            if (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0):
                return 29
            return 28
        if month in {1, 3, 5, 7, 8, 10, 12}:
            return 31
        return 30

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "ScannerScheduleConfig":
        data = dict(payload)
        time_value = data.get("time_of_day", data.get("time"))
        if time_value is None:
            time_value = time(13, 30)
        offset_value = data.get("offset_seconds", 0)
        try:
            offset_value = int(offset_value)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            offset_value = 0
        return cls(
            frequency=data.get("frequency", "daily"),
            time_of_day=time_value,
            timezone=data.get("timezone", "UTC"),
            weekdays=data.get("weekdays"),
            day_of_month=data.get("day_of_month"),
            offset_seconds=offset_value,
        )


@dataclass(slots=True, frozen=True)
class ScannerSubscriptionSpec:
    """Specification used when requesting IB scanner data."""

    instrument: str
    location_code: str
    scan_code: str
    number_of_rows: int = 50
    filters: Mapping[str, Any] = field(default_factory=dict)
    options: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.instrument:
            raise ValueError("instrument must be provided")
        if not self.location_code:
            raise ValueError("location_code must be provided")
        if not self.scan_code:
            raise ValueError("scan_code must be provided")
        if self.number_of_rows <= 0:
            raise ValueError("number_of_rows must be positive")
        if not isinstance(self.filters, Mapping):
            raise TypeError("filters must be a mapping of scanner filter options")
        if not isinstance(self.options, Mapping):
            raise TypeError("options must be a mapping of scanner subscription options")
        object.__setattr__(self, "instrument", self.instrument.upper())
        object.__setattr__(self, "location_code", self.location_code)
        object.__setattr__(self, "scan_code", self.scan_code)

    def to_ib_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "instrument": self.instrument,
            "locationCode": self.location_code,
            "scanCode": self.scan_code,
            "numberOfRows": self.number_of_rows,
        }
        for key, value in self.filters.items():
            payload[key] = value
        if self.filters:
            payload["filters"] = dict(self.filters)
        if self.options:
            payload["options"] = dict(self.options)
        return payload

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "ScannerSubscriptionSpec":
        data = dict(payload)
        filters = dict(data.get("filters", {}))
        options = dict(data.get("options", {}))
        for key in list(data.keys()):
            if key in {
                "instrument",
                "location_code",
                "scan_code",
                "number_of_rows",
                "filters",
                "options",
            }:
                continue
            filters.setdefault(key, data[key])
        return cls(
            instrument=data.get("instrument") or data.get("sec_type") or "STK",
            location_code=data.get("location_code") or data.get("locationCode") or "STK.US.MAJOR",
            scan_code=data.get("scan_code") or data.get("scanCode") or "TOP_PERC_GAIN",
            number_of_rows=int(data.get("number_of_rows") or data.get("numberOfRows") or 50),
            filters=filters,
            options=options,
        )


@dataclass(slots=True, frozen=True)
class ScannerSelection:
    """Represents a single row returned by IB scanner queries."""

    symbol: str
    rank: int
    score: float | None = None
    contract_id: int | None = None
    details: Mapping[str, Any] = field(default_factory=dict)

    def serialize(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "symbol": self.symbol,
            "rank": self.rank,
        }
        if isinstance(self.score, (int, float)):
            numeric_score = float(self.score)
            if not math.isnan(numeric_score):
                payload["score"] = numeric_score
        elif self.score is not None:
            payload["score"] = self.score
        if self.contract_id is not None:
            payload["contract_id"] = self.contract_id
        if self.details:
            payload["details"] = dict(self.details)
        return payload

    @classmethod
    def from_row(cls, row: Mapping[str, Any] | Any, *, fallback_rank: int = 0) -> "ScannerSelection":
        # Robustly extract symbol from various possible IB payload shapes.
        # IB scanner rows may provide: row.symbol, row.contract.symbol/localSymbol,
        # or nested contract details (contractDetails/contractDescription).
        if isinstance(row, Mapping):
            contract = row.get("contract")
            if isinstance(contract, Mapping):
                contract_map: Mapping[str, Any] | None = contract
            else:
                contract_map = getattr(contract, "__dict__", None)

            # Try direct symbol fields
            symbol = row.get("symbol") or row.get("localSymbol")

            # Fallback to contract object
            if not symbol and contract_map is not None:
                symbol = contract_map.get("symbol") or contract_map.get("localSymbol")

            # Check common nested shapes from IB
            if not symbol:
                details_obj = row.get("contract_details") or row.get("contractDetails")
                if details_obj is not None:
                    if isinstance(details_obj, Mapping):
                        nested_contract = details_obj.get("contract")
                    else:
                        nested_contract = getattr(details_obj, "contract", None)
                    nested_map = (
                        nested_contract if isinstance(nested_contract, Mapping) else getattr(nested_contract, "__dict__", None)
                    )
                    if nested_map is not None:
                        symbol = nested_map.get("symbol") or nested_map.get("localSymbol")

            symbol = str(symbol or "")
            rank = int(row.get("rank", fallback_rank))
            score = row.get("score")
            contract_id = row.get("contract_id") or row.get("contractId")
            if contract_id is None and contract_map is not None:
                contract_id = contract_map.get("conId")
            details = dict(row)
            if contract is not None and "contract" not in details:
                details["contract"] = contract
        else:
            contract = getattr(row, "contract", None)
            symbol = getattr(row, "symbol", None) or getattr(row, "localSymbol", None)
            if contract is not None and not symbol:
                symbol = getattr(contract, "symbol", None) or getattr(contract, "localSymbol", "")

            # Check nested contract details on object rows
            if not symbol:
                details_obj = getattr(row, "contract_details", None) or getattr(row, "contractDetails", None)
                if details_obj is not None:
                    nested_contract = getattr(details_obj, "contract", None)
                    if nested_contract is not None:
                        symbol = getattr(nested_contract, "symbol", None) or getattr(nested_contract, "localSymbol", "")

            symbol = str(symbol or "")
            rank = int(getattr(row, "rank", fallback_rank))
            score = getattr(row, "score", None)
            contract_id = getattr(row, "contractId", None)
            if contract_id is None and contract is not None:
                contract_id = getattr(contract, "conId", None)
            details = getattr(row, "__dict__", {})
            if contract is not None:
                details = dict(details)
                details["contract"] = getattr(contract, "__dict__", contract)

        if not symbol:
            # Emit diagnostic log to help trace unexpected payload shapes
            try:
                if isinstance(row, Mapping):
                    row_keys = list(row.keys())
                    has_contract = "contract" in row
                    has_details = ("contract_details" in row) or ("contractDetails" in row)
                    logger.warning(
                        "ScannerSelection symbol missing; fallback to UNKNOWN_%s (keys=%s, contract=%s, details=%s)",
                        fallback_rank,
                        row_keys,
                        has_contract,
                        has_details,
                    )
                else:
                    attrs = list(getattr(row, "__dict__", {}).keys())
                    logger.warning(
                        "ScannerSelection symbol missing; fallback to UNKNOWN_%s (attrs=%s)",
                        fallback_rank,
                        attrs,
                    )
            except Exception:
                # Logging must never break flow
                pass
            symbol = f"UNKNOWN_{fallback_rank}"
        return cls(symbol=symbol, rank=rank, score=score, contract_id=contract_id, details=details)
