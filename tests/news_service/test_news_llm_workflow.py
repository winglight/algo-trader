from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from ati_shared_sdk.llm import LlmRunResult
from src.news_service.news_llm_workflow import (
    generate_news_llm_signals,
    parse_news_llm_signals_from_result,
    publish_news_llm_failure_notification,
    run_news_llm_request,
)
from src.news_service.news_llm import NewsLlmPayloadBuilder
from src.news_service.schemas import NewsItem


def test_parse_news_llm_signals_handles_wrapped_json_payload() -> None:
    result = SimpleNamespace(
        json_payload={
            "text": "{\"signals\":[{\"symbol\":\"MNQ\",\"action\":\"hold\",\"confidence\":0.68,\"strategy\":\"wait\"}]}",
            "json": {
                "signals": [
                    {
                        "symbol": "MNQ",
                        "action": "hold",
                        "confidence": 0.68,
                        "strategy": "wait",
                    }
                ]
            },
        },
        text=None,
    )

    _, signals, invalid_count = parse_news_llm_signals_from_result(result, "MNQ")

    assert invalid_count == 0
    assert len(signals) == 1
    assert signals[0].symbol == "MNQ"
    assert signals[0].action == "hold"


def test_parse_news_llm_signals_recovers_from_unbalanced_trailing_bracket() -> None:
    result = SimpleNamespace(
        json_payload=None,
        text='{"signals":{"symbol":"MNQ","action":"hold","confidence":0.68,"strategy":"wait"}}]}',
    )

    _, signals, invalid_count = parse_news_llm_signals_from_result(result, "MNQ")

    assert invalid_count == 0
    assert len(signals) == 1
    assert signals[0].symbol == "MNQ"
    assert signals[0].action == "hold"


def test_parse_news_llm_signals_recovers_from_nested_text_wrapper_payload() -> None:
    result = SimpleNamespace(
        json_payload={
            "text": "{\"signals\":{\"symbol\":\"MNQ\",\"action\":\"hold\",\"confidence\":0.64,\"strategy\":\"wait\"}]}",
            "json": None,
        },
        text=None,
    )

    _, signals, invalid_count = parse_news_llm_signals_from_result(result, "MNQ")

    assert invalid_count == 0
    assert len(signals) == 1
    assert signals[0].symbol == "MNQ"
    assert signals[0].action == "hold"


class _NotificationResponse:
    is_success = True
    status_code = 201


class _NotificationClient:
    calls: list[tuple[str, dict[str, object]]] = []

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _NotificationClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def post(self, url: str, json: dict[str, object]) -> _NotificationResponse:
        type(self).calls.append((url, json))
        return _NotificationResponse()


@pytest.mark.asyncio
async def test_publish_news_llm_failure_notification_posts_to_main_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _NotificationClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", _NotificationClient)
    app = SimpleNamespace(state=SimpleNamespace(service_discovery=None))

    await publish_news_llm_failure_notification(
        app,
        source="news_llm.prompt_test",
        error="peer closed connection",
        symbol="NQ",
        prompt_id="news-llm-trade-default",
        llm_log_id="log-1",
    )

    assert len(_NotificationClient.calls) == 1
    url, payload = _NotificationClient.calls[0]
    assert url.endswith("/notifications")
    assert payload["title"] == "新闻服务 AI 告警"
    assert "新闻服务 AI 请求失败（NQ）" in str(payload["message"])
    assert payload["metadata"]["source"] == "news_llm.prompt_test"
    assert payload["metadata"]["llm_log_id"] == "log-1"


class _FailedLlmService:
    async def run(self, **kwargs) -> LlmRunResult:
        return LlmRunResult(
            ok=False,
            text=None,
            json_payload=None,
            error="incomplete chunked read",
            duration_ms=12.0,
            model="test-model",
            log_id="log-2",
            request_payload={"hello": "world"},
            response_payload=None,
        )


@pytest.mark.asyncio
async def test_run_news_llm_request_publishes_notification_when_llm_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[dict[str, object]] = []

    async def _fake_publish(app, **kwargs):  # type: ignore[no-untyped-def]
        recorded.append(dict(kwargs))

    monkeypatch.setattr(
        "src.news_service.news_llm_workflow.publish_news_llm_failure_notification",
        _fake_publish,
    )

    result = await run_news_llm_request(
        app=SimpleNamespace(state=SimpleNamespace()),
        llm_service=_FailedLlmService(),
        template_id="news-llm-trade-default",
        variables={"symbol": "NQ"},
        source="news_llm.prompt_test",
        symbol="NQ",
    )

    assert result.ok is False
    assert len(recorded) == 1
    assert recorded[0]["source"] == "news_llm.prompt_test"
    assert recorded[0]["error"] == "incomplete chunked read"
    assert recorded[0]["llm_log_id"] == "log-2"


class _BuilderRecordsLatestMarketData:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def build_payload(self, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(dict(kwargs))
        return SimpleNamespace(context={"symbol": "MNQ"})


class _SuccessfulLlmService:
    async def run(self, **kwargs) -> LlmRunResult:
        return LlmRunResult(
            ok=True,
            text='{"signals":[{"symbol":"MNQ","action":"hold","confidence":0.7,"strategy":"wait"}]}',
            json_payload={"signals": [{"symbol": "MNQ", "action": "hold", "confidence": 0.7, "strategy": "wait"}]},
            error=None,
            duration_ms=8.0,
            model="test-model",
            log_id="log-3",
            request_payload={"hello": "world"},
            response_payload={"text": "ok"},
        )


class _RepositoryWithNews:
    def list_news(self, **kwargs):  # type: ignore[no-untyped-def]
        return []


@pytest.mark.asyncio
async def test_generate_news_llm_signals_prefers_latest_market_data_for_runtime_runs() -> None:
    builder = _BuilderRecordsLatestMarketData()

    await generate_news_llm_signals(
        app=None,
        config=SimpleNamespace(market_data={"bars": [{"timestamp": "2026-03-11T00:00:00Z"}]}, position_data=None),
        prompt=SimpleNamespace(),
        prompt_id="news-llm-trade-default",
        symbol="MNQ",
        builder=builder,
        repository=_RepositoryWithNews(),
        llm_service=_SuccessfulLlmService(),
        trade_signal_repository=None,
        redis_manager=None,
        redis_channel=None,
        max_news_items=10,
    )

    assert len(builder.calls) == 1
    assert builder.calls[0]["market_data_override"] == {"bars": [{"timestamp": "2026-03-11T00:00:00Z"}]}
    assert builder.calls[0]["prefer_latest_market_data"] is True


def test_news_payload_builder_truncates_large_news_content() -> None:
    payload = NewsLlmPayloadBuilder._build_news_block(
        [
            NewsItem(
                id="news-1",
                source="test",
                title="Long article",
                summary="summary",
                content="x" * 5000,
                symbols=["MNQ"],
                sentiment=0.0,
                published_at=datetime(2026, 4, 22, tzinfo=UTC),
            )
        ]
    )

    assert len(payload) == 1
    assert payload[0]["content"].endswith("...[truncated]")
    assert len(str(payload[0]["content"])) < 4100
