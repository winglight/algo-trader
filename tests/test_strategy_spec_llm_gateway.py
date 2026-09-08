from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from ati_shared_sdk.llm import LlmPromptTemplate
from src.strategy_spec_llm_gateway import StrategySpecLlmGateway


class _Templates:
    async def refresh(self) -> None:
        return None

    def find_template(self, module: str, template_id: str | None):
        if module != "news" or template_id == "missing":
            return None
        return LlmPromptTemplate(
            id="news-v1",
            module="news",
            name="News",
            template="Assess {{symbol}}",
        )


@pytest.mark.asyncio
async def test_gateway_renders_template_and_keeps_no_history(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "text": '{"signal":"HOLD"}',
                "json": {"signal": "HOLD"},
                "duration_ms": 12.0,
                "model": "local-model",
                "log_id": None,
            },
        )

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    gateway = StrategySpecLlmGateway(
        template_store=_Templates(),  # type: ignore[arg-type]
        base_url="http://strategy-spec.test",
    )

    result = await gateway.run(
        module="news",
        template_id="news-v1",
        variables={"symbol": "MNQ"},
    )

    assert result.ok is True
    assert result.json_payload == {"signal": "HOLD"}
    assert result.log_id is None
    assert result.request_payload is None
    assert result.response_payload is None
    assert captured["variables"] == {"_renderedPrompt": "Assess MNQ"}


@pytest.mark.asyncio
async def test_gateway_rejects_missing_template_without_calling_provider() -> None:
    gateway = StrategySpecLlmGateway(
        template_store=_Templates(),  # type: ignore[arg-type]
        base_url="http://strategy-spec.test",
    )

    result = await gateway.run(module="news", template_id="missing", variables={})

    assert result.ok is False
    assert "No enabled template" in str(result.error)
