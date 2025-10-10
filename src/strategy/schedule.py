"""Strategy scheduling utilities."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Iterable, List, Sequence

__all__ = ["TimeWindow", "StrategySchedule", "StrategyRuntimeConfig"]


def _coerce_time(value: time | str) -> time:
    if isinstance(value, time):
        return value
    if isinstance(value, str):
        parts = value.strip().split(":")
        if not 1 <= len(parts) <= 3:
            raise ValueError(f"Invalid time string: {value!r}")
        try:
            hour = int(parts[0])
            minute = int(parts[1]) if len(parts) > 1 else 0
            second = int(parts[2]) if len(parts) > 2 else 0
        except ValueError as exc:  # pragma: no cover - defensive
            raise ValueError(f"Invalid time component in {value!r}") from exc
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            raise ValueError(f"Time components out of range in {value!r}")
        return time(hour, minute, second)
    raise TypeError(f"Unsupported time value: {value!r}")


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """Represents a daily time window for strategy activation."""

    start: time
    end: time

    def __post_init__(self) -> None:
        start = _coerce_time(self.start)
        end = _coerce_time(self.end)
        if start >= end:
            raise ValueError("start must be earlier than end")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)

    @classmethod
    def full_day(cls) -> "TimeWindow":
        """Return a window that spans the entire day."""

        return cls(time(0, 0, 0), time(23, 59, 59))

    def contains(self, target: time) -> bool:
        """Return True if *target* is inside this window."""

        return self.start <= target < self.end


@dataclass(slots=True)
class StrategySchedule:
    """Collection of windows describing when a strategy may run."""

    windows: List[TimeWindow] = field(default_factory=lambda: [TimeWindow.full_day()])
    skip_weekends: bool = True

    def __post_init__(self) -> None:
        coerced = [self._coerce_window(window) for window in self.windows]
        if not coerced:
            coerced = [TimeWindow.full_day()]
        coerced.sort(key=lambda window: window.start)
        self.windows = coerced

    @staticmethod
    def _coerce_window(window: TimeWindow | Sequence[time | str]) -> TimeWindow:
        if isinstance(window, TimeWindow):
            return window
        if isinstance(window, Sequence) and len(window) == 2:
            start, end = window
            return TimeWindow(_coerce_time(start), _coerce_time(end))
        raise TypeError("windows entries must be TimeWindow or (start, end) sequences")

    def add_window(self, window: TimeWindow | Sequence[time | str]) -> None:
        """Append an additional active window."""

        coerced = self._coerce_window(window)
        self.windows.append(coerced)
        self.windows.sort(key=lambda item: item.start)

    def is_active_at(self, moment: datetime) -> bool:
        """Return True if the strategy is allowed to run at *moment*."""

        if self.skip_weekends and moment.weekday() >= 5:
            return False
        current_time = moment.time()
        return any(window.contains(current_time) for window in self.windows)

    def describe(self) -> List[dict]:
        """Return a serializable description of the schedule."""

        description: List[dict] = []
        for window in self.windows:
            description.append(
                {
                    "start": window.start.strftime("%H:%M:%S"),
                    "end": window.end.strftime("%H:%M:%S"),
                }
            )
        return description


@dataclass(slots=True)
class StrategyRuntimeConfig:
    """Represents configurable runtime options for a strategy."""

    name: str
    schedule: StrategySchedule = field(default_factory=StrategySchedule)

    def is_available(self, moment: datetime | None = None) -> bool:
        """Return True if the strategy may start at *moment* (default now)."""

        moment = moment or datetime.now()
        return self.schedule.is_active_at(moment)

    def update_schedule(
        self,
        *,
        windows: Iterable[TimeWindow | Sequence[time | str]] | None = None,
        skip_weekends: bool | None = None,
    ) -> None:
        """Update the configured schedule in-place."""

        if windows is not None:
            coerced = [StrategySchedule._coerce_window(window) for window in windows]
            coerced.sort(key=lambda window: window.start)
            self.schedule.windows = coerced or [TimeWindow.full_day()]
        if skip_weekends is not None:
            self.schedule.skip_weekends = bool(skip_weekends)
