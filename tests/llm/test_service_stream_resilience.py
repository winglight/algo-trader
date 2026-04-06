from __future__ import annotations

import httpx
import pytest

from src.llm.service import LlmProviderConfig, _request_chat_completion


class _MockStreamResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _MockStreamResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_lines(self):
        yield 'data: {"choices":[{"delta":{"content":"{\\"signals\\":["}}]}'
        yield 'data: {"choices":[{"delta":{"content":"{\\"symbol\\":\\"MNQ\\",\\"action\\":\\"hold\\"}"}}]}'
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


class _MockAsyncClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _MockAsyncClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _MockStreamResponse:
        return _MockStreamResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_tolerates_remote_protocol_error_after_partial_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _MockAsyncClient)

    result = await _request_chat_completion(
        config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
        prompt="hello",
        attachments=None,
    )

    assert '"signals"' in result
    assert '"symbol":"MNQ"' in result
