from __future__ import annotations

import httpx
import pytest

from ati_shared_sdk.llm.service import LlmProviderConfig, LlmService, _resolve_upstream_health_url


class _DummyConfigStore:
    def __init__(self) -> None:
        self._config = LlmProviderConfig(url="http://example.test/chat", token="", model="test")

    async def refresh(self) -> None:
        return None

    def get_config(self) -> LlmProviderConfig:
        return self._config


class _DummyTemplateStore:
    async def refresh(self) -> None:
        return None


class _DummyLogStore:
    pass


class _HealthResponse:
    def __init__(self) -> None:
        self.is_success = True
        self.status_code = 200
        self.text = '{"status":"ok"}'


class _TextHealthResponse:
    def __init__(self) -> None:
        self.is_success = True
        self.status_code = 200
        self.text = "Health: ok | Connected: ['chatgpt']"


class _DisconnectedTextHealthResponse:
    def __init__(self) -> None:
        self.is_success = True
        self.status_code = 200
        self.text = "Health: ok | Connected: []"


class _ErrorHealthResponse:
    def __init__(self) -> None:
        self.is_success = True
        self.status_code = 200
        self.text = '{"status":"error","message":"Plugin not connected"}'


class _HealthClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _HealthClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _HealthResponse:
        assert url == "http://example.test/healthz"
        return _HealthResponse()


class _TextHealthClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _TextHealthClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _TextHealthResponse:
        assert url == "http://example.test/healthz"
        return _TextHealthResponse()


class _DisconnectedTextHealthClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _DisconnectedTextHealthClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _DisconnectedTextHealthResponse:
        assert url == "http://example.test/healthz"
        return _DisconnectedTextHealthResponse()


class _ErrorHealthClient:
    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> _ErrorHealthClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _ErrorHealthResponse:
        assert url == "http://example.test/healthz"
        return _ErrorHealthResponse()


def test_resolve_upstream_health_url_replaces_chat_path() -> None:
    assert _resolve_upstream_health_url("http://example.test/chat") == "http://example.test/healthz"
    assert _resolve_upstream_health_url("http://example.test/api") == "http://example.test/api/healthz"


@pytest.mark.asyncio
async def test_llm_service_health_check_calls_healthz(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _HealthClient)
    service = LlmService(
        config_store=_DummyConfigStore(),
        template_store=_DummyTemplateStore(),
        log_store=_DummyLogStore(),
    )

    result = await service.check_health()

    assert result["ok"] is True
    assert result["status_code"] == 200
    assert result["url"] == "http://example.test/healthz"
    assert result["message"] == "ok"


@pytest.mark.asyncio
async def test_llm_service_health_check_accepts_connected_text_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _TextHealthClient)
    service = LlmService(
        config_store=_DummyConfigStore(),
        template_store=_DummyTemplateStore(),
        log_store=_DummyLogStore(),
    )

    result = await service.check_health()

    assert result["ok"] is True
    assert result["status_code"] == 200
    assert result["url"] == "http://example.test/healthz"
    assert result["message"] == "Health: ok | Connected: ['chatgpt']"


@pytest.mark.asyncio
async def test_llm_service_health_check_rejects_text_health_without_connected_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _DisconnectedTextHealthClient)
    service = LlmService(
        config_store=_DummyConfigStore(),
        template_store=_DummyTemplateStore(),
        log_store=_DummyLogStore(),
    )

    result = await service.check_health()

    assert result["ok"] is False
    assert result["status_code"] == 200
    assert result["message"] == "Health: ok | Connected: []"


@pytest.mark.asyncio
async def test_llm_service_health_check_treats_payload_error_status_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", _ErrorHealthClient)
    service = LlmService(
        config_store=_DummyConfigStore(),
        template_store=_DummyTemplateStore(),
        log_store=_DummyLogStore(),
    )

    result = await service.check_health()

    assert result["ok"] is False
    assert result["status_code"] == 200
    assert result["message"] == "Plugin not connected"
