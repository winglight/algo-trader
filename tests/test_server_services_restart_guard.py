import asyncio

import pytest

from src.server.services import (
    RestartError,
    RestartResult,
    ServiceController,
    ServiceDefinition,
    ServiceRegistry,
)


def test_restart_guard_rejects_local_backend_command_for_remote_service() -> None:
    service = ServiceDefinition(
        name="strategy",
        health_url="http://strategy-service:8104/healthz",
        restart_command=("./scripts/run/backend.sh", "restart", "strategy"),
    )
    registry = ServiceRegistry((service,))
    controller = ServiceController(registry)

    with pytest.raises(RestartError, match="restart_mode=docker"):
        asyncio.run(controller.restart_service("strategy"))


def test_restart_guard_allows_local_backend_command_for_local_service() -> None:
    service = ServiceDefinition(
        name="strategy",
        health_url="http://127.0.0.1:8104/healthz",
        restart_command=("./scripts/run/backend.sh", "restart", "strategy"),
    )
    registry = ServiceRegistry((service,))

    async def _runner(service_definition, context):  # noqa: ANN001
        return RestartResult(
            service=service_definition,
            command=context.command or tuple(),
            return_code=0,
            stdout="",
            stderr="",
            duration_ms=1.0,
            mode="command",
            detail="ok",
        )

    controller = ServiceController(registry, runner=_runner)
    result = asyncio.run(controller.restart_service("strategy"))

    assert result.return_code == 0
