from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.news_service.background.news_fetch_scheduler import NewsFetchScheduler


class _FakeSourceRegistry:
    def __init__(self, events: list[tuple[str, str]]) -> None:
        self._events = events

    async def test_source(self, *, source_id: str, **kwargs) -> None:
        self._events.append(("fetch", source_id))


class _RecordingScheduler(NewsFetchScheduler):
    def __init__(self, events: list[tuple[str, str]]) -> None:
        super().__init__(
            app=None,
            redis_manager=None,
            trade_signal_repository=None,
            trade_signal_channel=None,
        )
        self._events = events

    async def _run_symbol_llm(self, symbol: str) -> None:
        self._events.append(("llm", symbol))


@pytest.mark.asyncio
async def test_run_symbol_cycle_triggers_llm_after_all_fetches_complete() -> None:
    events: list[tuple[str, str]] = []
    scheduler = _RecordingScheduler(events)
    source_registry = _FakeSourceRegistry(events)
    due_sources = [
        ("ib--nq", SimpleNamespace(params={"symbols": ["NQ"], "limit_per_symbol": 20})),
        ("google-news--nq", SimpleNamespace(params={"symbols": ["NQ"], "limit_per_symbol": 20})),
    ]

    await scheduler._run_symbol_cycle(source_registry, "NQ", due_sources)

    assert events == [
        ("fetch", "ib--nq"),
        ("fetch", "google-news--nq"),
        ("llm", "NQ"),
    ]
