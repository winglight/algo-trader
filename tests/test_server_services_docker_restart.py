import asyncio

from src.server import services as services_module
from src.server.services import ServiceController, ServiceDefinition, ServiceRegistry


class _DummyResponse:
    def __init__(self, *, status_code: int, text: str = "", reason_phrase: str = "OK") -> None:
        self.status_code = status_code
        self.text = text
        self.reason_phrase = reason_phrase


def test_restart_docker_container_uses_unix_socket_transport(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class _FakeTransport:
        def __init__(self, *, uds: str) -> None:
            captured["uds"] = uds

    class _FakeClient:
        def __init__(self, **kwargs) -> None:  # noqa: ANN003
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):  # noqa: ANN001, ANN002, ANN003
            return None

        async def post(self, url: str) -> _DummyResponse:
            captured["post_url"] = url
            return _DummyResponse(status_code=204)

    monkeypatch.setattr(services_module.httpx, "AsyncHTTPTransport", _FakeTransport)
    monkeypatch.setattr(services_module.httpx, "AsyncClient", _FakeClient)

    service = ServiceDefinition(
        name="strategy",
        restart_mode="docker",
        docker_container="algo-trader-strategy",
        docker_host="unix:///var/run/docker.sock",
    )
    controller = ServiceController(ServiceRegistry((service,)))

    result = asyncio.run(controller.restart_service("strategy"))

    assert captured["uds"] == "/var/run/docker.sock"
    assert captured["post_url"] == "/containers/algo-trader-strategy/restart"
    client_kwargs = captured["client_kwargs"]
    assert isinstance(client_kwargs, dict)
    assert client_kwargs["base_url"] == "http://docker"
    assert client_kwargs["timeout"] == 120.0
    assert "transport" in client_kwargs
    assert result.return_code == 0
    assert result.status_code == 204
    assert result.command == (
        "docker-api",
        "POST",
        "unix:///var/run/docker.sock/containers/algo-trader-strategy/restart",
    )


def test_restart_docker_container_adds_http_scheme_for_plain_host(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def _unexpected_transport(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("should not use unix transport for non-unix docker host")

    class _FakeClient:
        def __init__(self, **kwargs) -> None:  # noqa: ANN003
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):  # noqa: ANN001, ANN002, ANN003
            return None

        async def post(self, url: str) -> _DummyResponse:
            captured["post_url"] = url
            return _DummyResponse(status_code=200)

    monkeypatch.setattr(services_module.httpx, "AsyncHTTPTransport", _unexpected_transport)
    monkeypatch.setattr(services_module.httpx, "AsyncClient", _FakeClient)

    service = ServiceDefinition(
        name="strategy",
        restart_mode="docker",
        docker_container="algo-trader-strategy",
        docker_host="127.0.0.1:2375",
    )
    controller = ServiceController(ServiceRegistry((service,)))

    result = asyncio.run(controller.restart_service("strategy"))

    assert captured["client_kwargs"] == {"timeout": 120.0}
    assert captured["post_url"] == "http://127.0.0.1:2375/containers/algo-trader-strategy/restart"
    assert result.return_code == 0
    assert result.status_code == 200
    assert result.command == (
        "docker-api",
        "POST",
        "http://127.0.0.1:2375/containers/algo-trader-strategy/restart",
    )
