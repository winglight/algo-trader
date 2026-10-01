from __future__ import annotations

import asyncio
import base64
import gzip
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import ati_shared_sdk.llm.service as llm_service_module
from ati_shared_sdk.llm.service import (
    LlmIncompleteResponseError,
    LlmProviderConfig,
    LlmPromptTemplate,
    LlmProviderUnavailableError,
    LlmService,
    _request_chat_completion,
    extract_json_payload,
)
from src.news_service import dependencies as news_dependencies
from src.news_service.news_llm import NewsLlmPayload
from src.news_service.news_llm_router import router as news_llm_router


class _MockStreamResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _MockStreamResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield b'data: {"choices":[{"delta":{"content":"{\\"signals\\":["}}]}\n'
        yield b'data: {"choices":[{"delta":{"content":"{\\"symbol\\":\\"MNQ\\",\\"action\\":\\"hold\\"}"}}]}'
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


class _CapturePayloadStreamResponse:
    status_code = 200

    async def __aenter__(self) -> _CapturePayloadStreamResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield b'data: {"choices":[{"delta":{"content":"{\\"ok\\":true}"}}]}\n'
        yield b'{"provider":"chatgpt","done":true}\n'


class _CapturePayloadClient:
    payload: dict | None = None

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _CapturePayloadClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _CapturePayloadStreamResponse:
        _CapturePayloadClient.payload = kwargs.get("json")
        return _CapturePayloadStreamResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_rejects_remote_protocol_error_after_partial_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _MockAsyncClient)

    with pytest.raises(LlmIncompleteResponseError, match="before completion"):
        await _request_chat_completion(
            config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
            prompt="hello",
            attachments=None,
        )


@pytest.mark.asyncio
async def test_request_chat_completion_sends_attachments_only_on_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _CapturePayloadClient.payload = None
    monkeypatch.setattr(httpx, "AsyncClient", _CapturePayloadClient)

    await _request_chat_completion(
        config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
        prompt="hello",
        attachments=[{"name": "pinescript.pine", "mime_type": "text/plain", "data": "data:text/plain;base64,abc"}],
    )

    assert _CapturePayloadClient.payload is not None
    assert "attachments" not in _CapturePayloadClient.payload
    assert _CapturePayloadClient.payload["messages"][0]["attachments"] == [
        {"name": "pinescript.pine", "mime_type": "text/plain", "data": "data:text/plain;base64,abc"}
    ]


class _MockJsonOnlyResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _MockJsonOnlyResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield b'{"choices":[{"message":{"content":"{\\"signals\\":[{\\"symbol\\":\\"MNQ\\",\\"action\\":\\"sell\\"}]}"}}]}'
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


class _MockJsonOnlyClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _MockJsonOnlyClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _MockJsonOnlyResponse:
        return _MockJsonOnlyResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_rejects_json_without_terminal_before_protocol_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _MockJsonOnlyClient)

    with pytest.raises(LlmIncompleteResponseError, match="before completion"):
        await _request_chat_completion(
            config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
            prompt="hello",
            attachments=None,
        )


class _MockConcatenatedResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _MockConcatenatedResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield (
            b'{"signals":[{"symbol":"MNQ","action":"buy"}]}'
            b'{"provider":"chatgpt","done":true}'
        )
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


class _MockConcatenatedClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _MockConcatenatedClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _MockConcatenatedResponse:
        return _MockConcatenatedResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_ignores_terminal_done_event_after_partial_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _MockConcatenatedClient)

    result = await _request_chat_completion(
        config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
        prompt="hello",
        attachments=None,
    )

    assert json.loads(result) == {"signals": [{"symbol": "MNQ", "action": "buy"}]}


class _MockHeartbeatResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _MockHeartbeatResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield b'{"timestamp":"2026-05-01T13:03:19.609264Z","type":"heartbeat"}\n'
        yield b'data: {"choices":[{"delta":{"content":"{\\"summary\\":\\"ok\\"}"}}]}\n'
        yield b'{"provider":"chatgpt","done":true}\n'


class _MockHeartbeatClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _MockHeartbeatClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _MockHeartbeatResponse:
        return _MockHeartbeatResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_ignores_heartbeat_events_in_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _MockHeartbeatClient)

    result = await _request_chat_completion(
        config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
        prompt="hello",
        attachments=None,
    )

    assert result == '{"summary":"ok"}'


class _MockChunkedFullContentResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _MockChunkedFullContentResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        content = json.dumps(
            {
                "workflow": {
                    "workflowId": "stock_swing_trend_breakout_research",
                    "name": "Stock Swing Trend Breakout Research",
                    "nodes": [],
                    "edges": [],
                },
                "summary": "ok",
            },
            ensure_ascii=False,
        )
        encoded = base64.b64encode(gzip.compress(content.encode("utf-8"))).decode("ascii")
        midpoint = len(encoded) // 2
        yield b'{"provider":"chatgpt","content":"broken-partial"}\n'
        yield (
            json.dumps(
                {
                    "provider": "chatgpt",
                    "event": "full_content_chunk",
                    "contentEncoding": "gzip+base64",
                    "chunkIndex": 0,
                    "chunkCount": 2,
                    "contentChunk": encoded[:midpoint],
                    "replace": True,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )
        yield (
            json.dumps(
                {
                    "provider": "chatgpt",
                    "event": "full_content_chunk",
                    "contentEncoding": "gzip+base64",
                    "chunkIndex": 1,
                    "chunkCount": 2,
                    "contentChunk": encoded[midpoint:],
                    "replace": True,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )
        yield b'{"provider":"chatgpt","done":true}\n'


class _MockChunkedFullContentClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _MockChunkedFullContentClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _MockChunkedFullContentResponse:
        return _MockChunkedFullContentResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_prefers_gzip_chunked_full_content_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _MockChunkedFullContentClient)

    result = await _request_chat_completion(
        config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
        prompt="hello",
        attachments=None,
    )

    payload = json.loads(result)
    assert payload["workflow"]["workflowId"] == "stock_swing_trend_breakout_research"
    assert payload["summary"] == "ok"


class _MockFinalContentResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _MockFinalContentResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield b'{"provider":"chatgpt","content":"broken partial text"}\n'
        yield (
            json.dumps(
                {
                    "id": "response-1",
                    "provider": "chatgpt",
                    "status": "success",
                    "content": "{\"summary\":\"ok\",\"rules\":{\"entry\":[\"confirmed\"]}}",
                },
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )


class _MockFinalContentClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _MockFinalContentClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _MockFinalContentResponse:
        return _MockFinalContentResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_prefers_success_content_event_over_partial_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _MockFinalContentClient)

    result = await _request_chat_completion(
        config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
        prompt="hello",
        attachments=None,
    )

    assert json.loads(result) == {"summary": "ok", "rules": {"entry": ["confirmed"]}}


class _MockProviderContentJsonResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _MockProviderContentJsonResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield b'{"provider":"chatgpt","content":"ChatGPT said: stale partial"}\n'
        yield (
            json.dumps(
                {
                    "id": "response-1",
                    "provider": "chatgpt",
                    "content": json.dumps(
                        {
                            "workflow": {
                                "workflowId": "agent-draft-test",
                                "name": "Draft",
                                "nodes": [],
                                "edges": [],
                            },
                            "summary": "ok",
                        },
                        ensure_ascii=False,
                    ),
                },
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )
        yield b'{"provider":"chatgpt","done":true}\n'


class _MockProviderContentJsonClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _MockProviderContentJsonClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _MockProviderContentJsonResponse:
        return _MockProviderContentJsonResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_prefers_provider_content_json_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _MockProviderContentJsonClient)

    result = await _request_chat_completion(
        config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
        prompt="hello",
        attachments=None,
    )

    payload = json.loads(result)
    assert payload["workflow"]["workflowId"] == "agent-draft-test"
    assert payload["summary"] == "ok"


def test_extract_json_payload_unwraps_provider_content_json() -> None:
    payload = extract_json_payload(json.dumps({
        "id": "response-1",
        "provider": "chatgpt",
        "content": json.dumps({
            "workflow": {
                "workflowId": "agent-draft-test",
                "name": "Draft",
                "nodes": [],
                "edges": [],
            }
        }),
    }))

    assert payload == {
        "workflow": {
            "workflowId": "agent-draft-test",
            "name": "Draft",
            "nodes": [],
            "edges": [],
        }
    }


class _NoRetryResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _NoRetryResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        if False:
            yield b""
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body (incomplete chunked read)"
        )


class _NoRetryClient:
    attempts = 0

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _NoRetryClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _NoRetryResponse:
        type(self).attempts += 1
        return _NoRetryResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_does_not_retry_remote_protocol_error_without_partial_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _NoRetryClient.attempts = 0
    monkeypatch.setattr(httpx, "AsyncClient", _NoRetryClient)

    with pytest.raises(httpx.RemoteProtocolError):
        await _request_chat_completion(
            config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
            prompt="hello",
            attachments=None,
        )

    assert _NoRetryClient.attempts == 1


class _TerminalErrorResponse:
    def __init__(self) -> None:
        self.status_code = 200

    async def __aenter__(self) -> _TerminalErrorResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield b'{"provider":"chatgpt","error":"No valid response found for provider=chatgpt","done":true}'


class _TerminalErrorClient:
    def __init__(self, *args, **kwargs) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> _TerminalErrorClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _TerminalErrorResponse:
        return _TerminalErrorResponse()


@pytest.mark.asyncio
async def test_request_chat_completion_raises_terminal_error_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _TerminalErrorClient)
    async def _sleep(*_args, **_kwargs) -> None:
        return None
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", _sleep)

    with pytest.raises(RuntimeError, match="No valid response found for provider=chatgpt"):
        await _request_chat_completion(
            config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
            prompt="hello",
            attachments=None,
        )


class _ProviderUnavailableResponse:
    def __init__(self, payload: dict) -> None:
        self.status_code = 503
        self.headers = {"Retry-After": "30"}
        self._payload = payload

    async def __aenter__(self) -> _ProviderUnavailableResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def aread(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")


class _ProviderUnavailableClient:
    payload: dict = {}

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _ProviderUnavailableClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs) -> _ProviderUnavailableResponse:
        return _ProviderUnavailableResponse(type(self).payload)


@pytest.mark.asyncio
async def test_request_chat_completion_exposes_provider_suspension_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ProviderUnavailableClient.payload = {
        "detail": "chatgpt service is suspended. Do not retry until the backend has been restarted.",
        "error_code": "AI_PROVIDER_SUSPENDED",
        "provider": "chatgpt",
        "retryable": False,
    }
    monkeypatch.setattr(httpx, "AsyncClient", _ProviderUnavailableClient)

    with pytest.raises(LlmProviderUnavailableError) as exc_info:
        await _request_chat_completion(
            config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
            prompt="hello",
            attachments=None,
            max_attempts=2,
        )

    assert exc_info.value.error_code == "AI_PROVIDER_SUSPENDED"
    assert exc_info.value.provider == "chatgpt"
    assert exc_info.value.retryable is False


class _RetryThenSuccessResponse:
    def __init__(self, payload: bytes) -> None:
        self.status_code = 200
        self._payload = payload

    async def __aenter__(self) -> _RetryThenSuccessResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield self._payload
        yield b'{"provider":"chatgpt","done":true}\n'


class _RetryThenSuccessClient:
    attempts = 0

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _RetryThenSuccessClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs):
        type(self).attempts += 1
        if type(self).attempts == 1:
            return _RetryThenSuccessResponse(
                b'{"provider":"chatgpt","error":"No valid response found for provider=chatgpt","done":true}'
            )
        return _RetryThenSuccessResponse(
            b'{"choices":[{"message":{"content":"{\\"signals\\":[{\\"symbol\\":\\"MNQ\\",\\"action\\":\\"buy\\"}]}"}}]}'
        )


class _UnavailableThenSuccessClient:
    attempts = 0

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _UnavailableThenSuccessClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, *args, **kwargs):
        type(self).attempts += 1
        if type(self).attempts == 1:
            return _ProviderUnavailableResponse(
                {
                    "detail": "chatgpt is temporarily unavailable. Please wait before retrying.",
                    "error_code": "AI_PROVIDER_TEMPORARILY_UNAVAILABLE",
                    "provider": "chatgpt",
                    "recommended_wait_seconds": 30,
                }
            )
        return _RetryThenSuccessResponse(
            b'{"choices":[{"message":{"content":"{\\"signals\\":[{\\"symbol\\":\\"MNQ\\",\\"action\\":\\"buy\\"}]}"}}]}'
        )


@pytest.mark.asyncio
async def test_request_chat_completion_waits_before_retrying_temporary_provider_unavailability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _UnavailableThenSuccessClient.attempts = 0
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(httpx, "AsyncClient", _UnavailableThenSuccessClient)
    monkeypatch.setattr("ati_shared_sdk.llm.service.asyncio.sleep", _sleep)

    result, _ = await _request_chat_completion(
        config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
        prompt="hello",
        attachments=None,
        max_attempts=2,
    )

    assert json.loads(result) == {"signals": [{"symbol": "MNQ", "action": "buy"}]}
    assert _UnavailableThenSuccessClient.attempts == 2
    assert sleeps == [30.0]


@pytest.mark.asyncio
async def test_request_chat_completion_does_not_retry_terminal_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _RetryThenSuccessClient.attempts = 0
    monkeypatch.setattr(httpx, "AsyncClient", _RetryThenSuccessClient)

    with pytest.raises(RuntimeError, match="No valid response found for provider=chatgpt"):
        await _request_chat_completion(
            config=LlmProviderConfig(url="http://example.test/chat", token="", model="test-model"),
            prompt="hello",
            attachments=None,
        )

    assert _RetryThenSuccessClient.attempts == 1


class _DummyConfigStore:
    async def refresh(self) -> None:
        return None

    def get_config(self) -> LlmProviderConfig:
        return LlmProviderConfig(url="http://example.test/chat", token="", model="test-model")


class _DummyTemplateStore:
    def __init__(self) -> None:
        now = "2026-04-08T00:00:00+00:00"
        self._templates = [
            LlmPromptTemplate(
                id="news-llm-trade-default",
                module="news",
                group="trade",
                name="News Test",
                template="{{symbol}}",
                description=None,
                output_schema_hint=None,
                enabled=True,
                updated_at=now,
            ),
            LlmPromptTemplate(
                id="news-sentiment-default",
                module="news",
                group="sentiment",
                name="News Sentiment Test",
                template="{{symbol}}",
                description=None,
                output_schema_hint=None,
                enabled=True,
                updated_at=now,
            ),
        ]

    async def refresh(self) -> None:
        return None

    def list_templates(self):
        return list(self._templates)

    def find_template(self, module: str, template_id: str):
        for item in self._templates:
            if item.module == module and item.id == template_id and item.enabled:
                return item
        return None

    def _persist_file(self) -> None:
        return None


class _DummyLogStore:
    def __init__(self) -> None:
        self.requests: list[dict[str, object]] = []

    def log_request(self, **kwargs) -> str:
        self.requests.append(kwargs)
        return "mock-log-id"


class _DummyNewsConfigStore:
    def get_config(self):
        return SimpleNamespace(
            active_prompt_id="news-llm-trade-default",
            subscriptions=[SimpleNamespace(enabled=True, symbol="NQ")],
            market_data=None,
            position_data=None,
        )


class _DummyBuilder:
    async def build_payload(self, **kwargs) -> NewsLlmPayload:
        return NewsLlmPayload(prompt="NQ", context={"symbol": "NQ"})


class _DummyRepository:
    def list_news(self, **kwargs):
        return []


class _DummyRunStore:
    def save_run(self, payload):
        return payload


@pytest.mark.asyncio
async def test_llm_service_run_serializes_upstream_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    active = 0
    max_active = 0

    async def fake_request_chat_completion(**_kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return '{"ok": true}', {"promptTokens": 10, "completionTokens": 5, "totalTokens": 15}

    monkeypatch.setattr(llm_service_module, "_request_chat_completion", fake_request_chat_completion)
    service = LlmService(
        config_store=_DummyConfigStore(),
        template_store=_DummyTemplateStore(),
        log_store=_DummyLogStore(),
    )

    first, second = await asyncio.gather(
        service.run(module="news", template_id="news-llm-trade-default", variables={"symbol": "NQ"}),
        service.run(module="news", template_id="news-llm-trade-default", variables={"symbol": "ES"}),
    )

    assert first.ok is True
    assert second.ok is True
    assert max_active == 1


@pytest.mark.asyncio
async def test_llm_service_run_logs_estimated_usage_when_upstream_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_request_chat_completion(**_kwargs):
        raise RuntimeError("upstream unavailable")

    monkeypatch.setattr(llm_service_module, "_request_chat_completion", fake_request_chat_completion)
    log_store = _DummyLogStore()
    service = LlmService(
        config_store=_DummyConfigStore(),
        template_store=_DummyTemplateStore(),
        log_store=log_store,
    )

    result = await service.run(module="news", template_id="news-llm-trade-default", variables={"symbol": "NQ"})

    assert result.ok is False
    assert result.error == "upstream unavailable"
    assert result.token_usage is not None
    assert result.token_usage["totalTokens"] > 0
    assert log_store.requests[0]["token_usage"] == result.token_usage


@pytest.mark.asyncio
async def test_llm_service_run_rejects_empty_json_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_request_chat_completion(**_kwargs):
        return "{}", {"promptTokens": 10, "completionTokens": 1, "totalTokens": 11}

    monkeypatch.setattr(llm_service_module, "_request_chat_completion", fake_request_chat_completion)
    log_store = _DummyLogStore()
    service = LlmService(
        config_store=_DummyConfigStore(),
        template_store=_DummyTemplateStore(),
        log_store=log_store,
    )

    result = await service.run(module="news", template_id="news-llm-trade-default", variables={"symbol": "NQ"})

    assert result.ok is False
    assert result.error == "AI service returned an empty JSON object"
    assert result.json_payload == {}
    assert log_store.requests[0]["error"] == result.error


@pytest.mark.asyncio
async def test_news_llm_prompt_test_endpoint_recovers_partial_chunked_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _MockConcatenatedClient)

    service = LlmService(
        config_store=_DummyConfigStore(),
        template_store=_DummyTemplateStore(),
        log_store=_DummyLogStore(),
    )
    app = FastAPI()
    app.include_router(news_llm_router)
    app.state.redis_manager = None
    app.state.settings = SimpleNamespace(
        publisher=SimpleNamespace(trade_signal_channel=None)
    )
    app.dependency_overrides[news_dependencies.get_news_business_config_store] = (
        lambda: _DummyNewsConfigStore()
    )
    app.dependency_overrides[
        news_dependencies.get_news_llm_payload_builder_from_request
    ] = lambda: _DummyBuilder()
    app.dependency_overrides[news_dependencies.get_llm_service] = lambda: service
    app.dependency_overrides[news_dependencies.get_llm_provider_config_store] = (
        lambda: _DummyConfigStore()
    )
    app.dependency_overrides[news_dependencies.get_llm_prompt_template_store] = (
        lambda: _DummyTemplateStore()
    )
    app.dependency_overrides[news_dependencies.get_repository] = lambda: _DummyRepository()
    app.dependency_overrides[news_dependencies.get_trade_signal_repository] = lambda: None
    app.dependency_overrides[news_dependencies.get_news_llm_run_store] = (
        lambda: _DummyRunStore()
    )

    with TestClient(app) as client:
        response = client.post("/news-llm/prompts/test", json={"symbol": "NQ", "runLlm": True})

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["llmLogId"] == "mock-log-id"
    assert payload["llmResponse"]["signals"][0]["symbol"] == "MNQ"
