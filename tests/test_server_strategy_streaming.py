import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from src.server.routes import strategy as strategy_routes
from src.server.strategy import StrategyServiceClient


@pytest.mark.asyncio
async def test_stream_screener_ai_generate_uses_no_read_timeout() -> None:
    client = StrategyServiceClient(
        "http://strategy-service:8104",
        timeout=5.0,
        long_request_timeout=30.0,
    )
    captured: dict[str, Any] = {}

    async def _fake_stream_request(method: str, path: str, **kwargs: Any):
        captured["method"] = method
        captured["path"] = path
        captured["timeout"] = kwargs.get("timeout")

        async def _iterator():
            if False:  # pragma: no cover - keep this an async generator
                yield b""

        return _iterator()

    client._stream_request = _fake_stream_request  # type: ignore[method-assign]
    await client.stream_screener_ai_generate({"user_input": "ping", "images": []})

    timeout = captured["timeout"]
    assert captured["method"] == "POST"
    assert captured["path"] == "/strategies/screener/ai/generate"
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.read is None
    assert timeout.connect == 5.0


@pytest.mark.asyncio
async def test_generate_screener_ai_wraps_stream_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeClient:
        async def stream_screener_ai_generate(self, body: dict[str, Any]):
            async def _iterator():
                yield b'{"type":"delta","content":"hello"}\n'
                raise RuntimeError("upstream stream broken")

            return _iterator()

    monkeypatch.setattr(strategy_routes, "_get_strategy_client", lambda request: _FakeClient())

    payload = strategy_routes.ScreenerAiGenerateRequest(
        user_input="ping",
        images=[],
        current_profile=None,
    )
    user = SimpleNamespace()
    response = await strategy_routes.generate_screener_ai(
        payload=payload,
        request=SimpleNamespace(),
        user=user,
    )

    chunks: list[bytes] = []
    async for chunk in response.body_iterator:
        chunks.append(chunk)

    assert chunks
    assert chunks[0] == b'{"type":"delta","content":"hello"}\n'
    tail_event = json.loads(chunks[-1].decode("utf-8"))
    assert tail_event["type"] == "error"
    assert "stream interrupted" in tail_event["message"].lower()


@pytest.mark.asyncio
async def test_strategy_client_normalizes_api_suffix_for_watchlist() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/strategies/watchlist"
        return httpx.Response(200, json={"groups": [], "items": []})

    client = StrategyServiceClient(
        "http://strategy-service:8104/api",
        transport=httpx.MockTransport(_handler),
    )
    payload = await client.list_watchlist()
    assert payload == {"groups": [], "items": []}
    await client.aclose()
