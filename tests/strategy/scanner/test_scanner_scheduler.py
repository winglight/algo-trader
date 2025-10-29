import asyncio
from collections import deque
from datetime import datetime

from zoneinfo import ZoneInfo

import pytest

from src.strategy.scanner.models import ScannerScheduleConfig
from src.strategy.scanner.scheduler import ScannerScheduler


class FakeDispatcher:
    def __init__(self) -> None:
        self.calls: deque[tuple[str, str, dict[str, object]]] = deque()

    async def send(self, event_type: str, *, strategy_id: str, payload: dict[str, object]) -> None:
        self.calls.append((event_type, strategy_id, payload))


@pytest.mark.asyncio
async def test_scheduler_register_and_trigger_event() -> None:
    dispatcher = FakeDispatcher()
    scheduler = ScannerScheduler(event_dispatcher=dispatcher, defaults={"region": "test"})
    schedule = ScannerScheduleConfig(frequency="daily", time_of_day="00:00", timezone="UTC")

    await scheduler.register("scanner-parent", schedule, metadata={"custom": 1}, run_immediately=False)
    await scheduler.run_now("scanner-parent", reason="unit-test")
    await asyncio.sleep(0)

    assert len(dispatcher.calls) == 1
    event_type, strategy_id, payload = dispatcher.calls[0]
    assert event_type == "scanner.tick"
    assert strategy_id == "scanner-parent"
    assert payload["reason"] == "unit-test"
    assert payload["schedule"]["frequency"] == "daily"
    assert payload["metadata"] == {"custom": 1}

    await scheduler.stop_all()


@pytest.mark.asyncio
async def test_scheduler_uses_defaults_when_no_metadata_provided() -> None:
    dispatcher = FakeDispatcher()
    scheduler = ScannerScheduler(event_dispatcher=dispatcher, defaults={"source": "defaults"})
    schedule = ScannerScheduleConfig(frequency="daily", time_of_day="00:00", timezone="UTC")

    await scheduler.register("scanner-alt", schedule)
    await scheduler.run_now("scanner-alt")
    await asyncio.sleep(0)

    assert len(dispatcher.calls) == 1
    _, _, payload = dispatcher.calls[0]
    assert payload["metadata"] == {"source": "defaults"}

    await scheduler.stop_all()


@pytest.mark.asyncio
async def test_scheduler_run_now_requires_registration() -> None:
    scheduler = ScannerScheduler()
    with pytest.raises(KeyError):
        await scheduler.run_now("missing")


def test_hourly_schedule_next_run_rolls_forward() -> None:
    tz = ZoneInfo("UTC")
    schedule = ScannerScheduleConfig(frequency="hourly", time_of_day="00:15", timezone="UTC")

    first = datetime(2024, 1, 1, 0, 10, tzinfo=tz)
    assert schedule.next_run(after=first) == datetime(2024, 1, 1, 0, 15, tzinfo=tz)

    later_same_day = datetime(2024, 1, 1, 0, 16, tzinfo=tz)
    assert schedule.next_run(after=later_same_day) == datetime(2024, 1, 1, 1, 15, tzinfo=tz)

    near_midnight = datetime(2024, 1, 1, 23, 50, tzinfo=tz)
    assert schedule.next_run(after=near_midnight) == datetime(2024, 1, 2, 0, 15, tzinfo=tz)
