"""Unit tests for the ``ServiceController`` restart flows."""

from __future__ import annotations

import httpx
import pytest

from server.services import (
    ManagedServiceConfig,
    RestartResult,
    ServiceController,
    ServiceDefinition,
    ServiceRegistry,
)


class _DummyResponse:
    def __init__(self, status_code: int = 204, text: str = "", reason_phrase: str = "") -> None:
        self.status_code = status_code
        self.text = text
        self.reason_phrase = reason_phrase


class _DummyAsyncClient:
    def __init__(self, response: _DummyResponse) -> None:
        self._response = response
        self.calls: list[str] = []

    async def __aenter__(self) -> "_DummyAsyncClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        return None

    async def post(self, url: str) -> _DummyResponse:
        self.calls.append(url)
        return self._response


def test_service_definition_uses_restart_metadata() -> None:
    config = ManagedServiceConfig(
        name="market-data",
        metadata={
            "restart_mode": "docker",
            "docker_container": "market-data-service",
            "docker_host": "tcp://docker.internal:2375",
        },
    )

    definition = ServiceDefinition.from_config(config)

    assert definition.restart_mode == "docker"
    assert definition.docker_container == "market-data-service"
    assert definition.docker_host == "tcp://docker.internal:2375"


@pytest.mark.asyncio
async def test_restart_docker_container_success(monkeypatch) -> None:  # noqa: ANN001
    """Successful Docker restart requests should propagate response metadata."""

    service = ServiceDefinition(
        name="risk-service",
        restart_mode="docker",
        docker_container="risk-container",
        docker_host="docker-daemon.local:2375",
    )
    registry = ServiceRegistry([service])
    controller = ServiceController(registry, restart_timeout=1.0)

    dummy_client = _DummyAsyncClient(_DummyResponse(status_code=204, text="OK"))

    monkeypatch.setattr("server.services.httpx.AsyncClient", lambda **_: dummy_client)

    result = await controller.restart_service("risk-service")

    assert isinstance(result, RestartResult)
    assert result.mode == "docker"
    assert result.status_code == 204
    assert result.stdout == "OK"
    assert result.stderr == ""
    assert result.return_code == 0
    assert result.command == (
        "docker-api",
        "POST",
        "http://docker-daemon.local:2375/containers/risk-container/restart",
    )
    assert dummy_client.calls == [
        "http://docker-daemon.local:2375/containers/risk-container/restart"
    ]


@pytest.mark.asyncio
async def test_restart_docker_container_handles_request_error(monkeypatch) -> None:  # noqa: ANN001
    """Transport failures should be converted into synthetic error results."""

    service = ServiceDefinition(
        name="market-service",
        restart_mode="docker",
        docker_container="market-container",
        docker_host="http://docker-api.internal:2375",
    )
    registry = ServiceRegistry([service])
    controller = ServiceController(registry, restart_timeout=1.0)

    request_error = httpx.RequestError(
        "connection refused",
        request=httpx.Request(
            "POST",
            "http://docker-api.internal:2375/containers/market-container/restart",
        ),
    )

    class _FailingAsyncClient:
        async def __aenter__(self) -> "_FailingAsyncClient":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
            return None

        async def post(self, url: str) -> _DummyResponse:
            raise request_error

    monkeypatch.setattr(
        "server.services.httpx.AsyncClient", lambda **_: _FailingAsyncClient()
    )

    result = await controller.restart_service("market-service")

    assert isinstance(result, RestartResult)
    assert result.mode == "docker"
    assert result.status_code is None
    assert result.return_code == 1
    assert "Docker API 请求失败" in (result.detail or "")
    assert "connection refused" in result.stderr
    assert result.command == (
        "docker-api",
        "POST",
        "http://docker-api.internal:2375/containers/market-container/restart",
    )
