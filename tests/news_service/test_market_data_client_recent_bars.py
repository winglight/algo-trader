from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from src.news_service.market_data import MarketDataClient


class _FakeResponse:
    def __init__(self, payload: dict[str, object], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def json(self) -> dict[str, object]:
        return self._payload


class _FakeAsyncClient:
    def __init__(self, *, recorder: dict[str, object], payload: dict[str, object], **_: object) -> None:
        self._recorder = recorder
        self._payload = payload

    async def __aenter__(self) -> _FakeAsyncClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def get(self, path: str, params: dict[str, str]) -> _FakeResponse:
        self._recorder["path"] = path
        self._recorder["params"] = params
        return _FakeResponse(self._payload, status_code=200)


@pytest.mark.asyncio
async def test_fetch_recent_bars_uses_latest_open_window(monkeypatch: pytest.MonkeyPatch) -> None:
    base = datetime(2026, 3, 13, 10, 0, 0)
    items = []
    for index in range(100):
        timestamp = base + timedelta(minutes=5 * index)
        items.append(
            {
                "timestamp": timestamp.isoformat() + "Z",
                "open": 100 + index,
                "high": 101 + index,
                "low": 99 + index,
                "close": 100.5 + index,
                "volume": 1000 + index,
            }
        )
    payload = {"symbol": "NQ", "timeframe": "5m", "items": items}
    recorder: dict[str, object] = {}

    def _factory(*args: object, **kwargs: object) -> _FakeAsyncClient:
        return _FakeAsyncClient(recorder=recorder, payload=payload, **kwargs)

    monkeypatch.setattr("src.news_service.market_data.httpx.AsyncClient", _factory)
    monkeypatch.setattr("src.news_service.market_data.is_market_open", lambda *args, **kwargs: True)

    client = MarketDataClient("http://market-data:8102")
    result = await client.fetch_recent_bars("NQ", timeframe="5m", duration_hours=4)

    assert recorder["path"] == "/market/historical"
    params = recorder["params"]
    assert isinstance(params, dict)
    assert params["source"] == "ib"
    assert params["timeframe"] == "5m"
    assert len(result["bars"]) == 48
    assert result["start"] == result["bars"][0]["timestamp"]
    assert result["end"] == result["bars"][-1]["timestamp"]


@pytest.mark.asyncio
async def test_fetch_recent_bars_uses_previous_open_time_when_market_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    base = datetime(2026, 3, 13, 10, 0, 0)
    items = []
    for index in range(48):
        timestamp = base + timedelta(minutes=5 * index)
        items.append(
            {
                "timestamp": timestamp.isoformat() + "Z",
                "open": 200 + index,
                "high": 201 + index,
                "low": 199 + index,
                "close": 200.5 + index,
                "volume": 500 + index,
            }
        )
    payload = {"symbol": "NQ", "timeframe": "5m", "items": items}
    recorder: dict[str, object] = {}

    def _factory(*args: object, **kwargs: object) -> _FakeAsyncClient:
        return _FakeAsyncClient(recorder=recorder, payload=payload, **kwargs)

    monkeypatch.setattr("src.news_service.market_data.httpx.AsyncClient", _factory)

    state = {"calls": 0}

    def _is_open(*_args: object, **_kwargs: object) -> bool:
        state["calls"] += 1
        return state["calls"] >= 2

    monkeypatch.setattr("src.news_service.market_data.is_market_open", _is_open)

    client = MarketDataClient("http://market-data:8102")
    result = await client.fetch_recent_bars("NQ", timeframe="5m", duration_hours=4)

    assert isinstance(result, dict)
    assert state["calls"] >= 2
    params = recorder["params"]
    assert isinstance(params, dict)
    assert params["source"] == "ib"
    assert params["end"].endswith("Z")
