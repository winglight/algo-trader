from __future__ import annotations

import asyncio
import json
import tempfile
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from src.strategy_spec_service.local_llm import (
    LocalLlmProviderConfig,
    LocalLlmProviderWrite,
    LocalLlmService,
    INSTALLED_AGENT,
    _chat_payload,
    _chat_url,
)
from src.strategy_spec_service.service import StrategySpecService


class _MemoryStore:
    def __init__(self) -> None:
        self.config = LocalLlmProviderConfig(
            provider_type="web_ai",
            name="Web-to-AI",
            base_url="http://127.0.0.1:9000",
            model="local-model",
            api_key="secret-value",
            enabled=True,
            timeout_seconds=30,
        )

    async def get(self) -> LocalLlmProviderConfig:
        return self.config

    async def resolve(self, value: LocalLlmProviderWrite) -> LocalLlmProviderConfig:
        return LocalLlmProviderConfig(
            value.provider_type,
            value.name,
            value.base_url,
            value.model,
            self.config.api_key if value.api_key is None else value.api_key,
            value.enabled,
            value.timeout_seconds,
        )

    async def save(self, value: LocalLlmProviderWrite) -> LocalLlmProviderConfig:
        self.config = await self.resolve(value)
        return self.config

    async def clear(self) -> None:
        self.config = LocalLlmProviderConfig(
            "web_ai", "Web-to-AI", "", "gpt-4o-mini", "", True, 120
        )


@pytest.mark.asyncio
async def test_installed_agent_uses_only_the_private_socket_and_reports_missing_device(monkeypatch):
    store = _MemoryStore()
    store.config = LocalLlmProviderConfig("local_agent", "Local Agent", INSTALLED_AGENT, "codex", "", True, 3)
    service = LocalLlmService(store)
    received = []

    async def respond(reader, writer):
        received.append(json.loads(await reader.readline()))
        writer.write(b'{"text":"{\\"status\\":\\"ok\\"}"}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    with tempfile.TemporaryDirectory(prefix="ati-test-", dir="/tmp") as work:
        socket = f"{work}/agent.sock"
        monkeypatch.setenv("ATI_LOCAL_AGENT_SOCKET", socket)
        assert not (await service.provider())["configured"]
        assert (await service.provider())["configState"] == "configured"
        assert (await service.provider())["healthState"] == "unavailable"
        assert (await service.test_provider())["error"] == "LOCAL_AGENT_SOCKET_UNAVAILABLE"
        async with await asyncio.start_unix_server(respond, socket):
            assert (await service.provider())["configured"]
            assert (await service.test_provider())["ok"]
    assert len(received) == 1
    assert set(received[0]) == {"model", "messages", "timeout"}
    assert received[0]["model"] == "codex"


@pytest.mark.asyncio
async def test_provider_projection_never_returns_secret() -> None:
    service = LocalLlmService(_MemoryStore())  # type: ignore[arg-type]

    provider = await service.provider()

    assert provider["apiKeyConfigured"] is True
    assert "apiKey" not in provider
    assert "secret-value" not in str(provider)


@pytest.mark.asyncio
async def test_provider_test_returns_friendly_connection_failure(monkeypatch) -> None:
    service = LocalLlmService(_MemoryStore())  # type: ignore[arg-type]

    async def chat(*_: Any, **__: Any) -> tuple[str, str]:
        raise httpx.ConnectError("All connection attempts failed")

    monkeypatch.setattr(service, "_chat", chat)
    result = await service.test_provider()

    assert result["ok"] is False
    assert "Could not connect to the AI provider" in result["error"]
    assert "All connection attempts failed" not in result["error"]


@pytest.mark.asyncio
async def test_basic_run_returns_content_without_log_or_payload_history(monkeypatch) -> None:
    service = LocalLlmService(_MemoryStore())  # type: ignore[arg-type]

    async def chat(*_: Any, **__: Any) -> tuple[str, str]:
        return '{"recommendation":"CONTINUE"}', "local-model"

    monkeypatch.setattr(service, "_chat", chat)
    result = await service.run(module="audit", variables={"sample": 1})

    assert result.ok is True
    assert result.json_payload == {"recommendation": "CONTINUE"}
    assert result.log_id is None
    assert result.request_payload is None
    assert result.response_payload is None
    assert result.token_usage is None


@pytest.mark.asyncio
async def test_agent_decision_uses_the_same_single_provider(monkeypatch) -> None:
    service = LocalLlmService(_MemoryStore())  # type: ignore[arg-type]

    async def chat(*_: Any, **__: Any) -> tuple[str, str]:
        return (
            '{"action":"HOLD","confidence":0.7,"reasonCodes":["wait"],'
            '"evidenceRefs":[],"asOf":"2026-09-08T13:30:00+00:00",'
            '"validUntil":"2026-09-08T13:35:00+00:00"}',
            "local-model",
        )

    monkeypatch.setattr(service, "_chat", chat)
    decision = await service.run_agent_decision(
        config={"prompt": "Wait without sufficient evidence."},
        runtime={"asOf": "2026-09-08T13:30:00+00:00", "bars": []},
    )

    assert decision["action"] == "HOLD"


def test_provider_urls_are_minimal_and_predictable() -> None:
    assert _chat_url("http://127.0.0.1:9000", "web_ai") == "http://127.0.0.1:9000/chat"
    assert (
        _chat_url("https://api.openai.com", "openai")
        == "https://api.openai.com/v1/chat/completions"
    )


def test_web_ai_requests_are_stateless_while_openai_payload_stays_standard() -> None:
    messages = [{"role": "user", "content": "Return one signal."}]
    web_ai = _MemoryStore().config
    openai = LocalLlmProviderConfig(
        "openai", "OpenAI", "https://api.openai.com", "gpt-4o-mini", "key", True, 30
    )

    assert _chat_payload(web_ai, messages)["is_new_session"] is True
    assert "is_new_session" not in _chat_payload(openai, messages)
    assert (
        _chat_url("http://llm.local/v1", "openai_compatible")
        == "http://llm.local/v1/chat/completions"
    )


@pytest.mark.asyncio
async def test_agent_deployment_preflight_requires_configured_single_provider() -> None:
    async def provider() -> dict[str, Any]:
        return {"configured": False, "enabled": True}

    service = StrategySpecService(agent_provider_status_provider=provider)
    service._build_workflow_definition = lambda *_: SimpleNamespace(  # type: ignore[method-assign]
        nodes=[SimpleNamespace(type="decision.agent_signal")]
    )

    with pytest.raises(ValueError, match="agent_llm_provider_not_configured"):
        await service._require_agent_provider_ready(object())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_agent_deployment_preflight_returns_secret_free_provider_identity() -> None:
    async def provider() -> dict[str, Any]:
        return {
            "configured": True,
            "enabled": True,
            "providerType": "openai_compatible",
            "name": "Desk AI",
            "model": "trade-model",
            "apiKey": "must-not-escape",
        }

    service = StrategySpecService(agent_provider_status_provider=provider)
    service._build_workflow_definition = lambda *_: SimpleNamespace(  # type: ignore[method-assign]
        nodes=[SimpleNamespace(type="decision.agent_signal")]
    )

    status = await service._require_agent_provider_ready(object())  # type: ignore[arg-type]

    assert status == {
        "configured": True,
        "providerType": "openai_compatible",
        "name": "Desk AI",
        "model": "trade-model",
        "agentNodeCount": 1,
    }
    assert "apiKey" not in status
