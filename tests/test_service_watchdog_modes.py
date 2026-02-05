from __future__ import annotations

import asyncio

import tools.service_watchdog as service_watchdog


def test_parse_services_supports_docker_metadata() -> None:
    raw = (
        "api|http://backend:8000/healthz||"
        "restart_mode=docker,docker_container=algo-trader-backend,"
        "docker_host=unix:///var/run/docker.sock"
    )

    targets = service_watchdog._parse_services(raw)

    assert len(targets) == 1
    target = targets[0]
    assert target.name == "api"
    assert target.restart_mode == "docker"
    assert target.docker_container == "algo-trader-backend"
    assert target.docker_host == "unix:///var/run/docker.sock"
    assert target.restart_command is None


def test_restart_service_auto_prefers_docker(monkeypatch) -> None:
    calls: dict[str, int] = {"docker": 0, "command": 0}

    def _fake_docker(target, *, timeout: float):  # type: ignore[no-untyped-def]
        calls["docker"] += 1
        return True, None

    def _fake_command(command: str, *, timeout: float):  # type: ignore[no-untyped-def]
        calls["command"] += 1
        return False, "unexpected"

    monkeypatch.setattr(service_watchdog, "_restart_service_via_docker", _fake_docker)
    monkeypatch.setattr(service_watchdog, "_restart_service_via_command", _fake_command)

    target = service_watchdog.ServiceTarget(
        name="api",
        health_url="http://backend:8000/healthz",
        restart_command="echo local",
        restart_mode="auto",
        docker_container="algo-trader-backend",
    )

    ok, reason = service_watchdog._restart_service(target, timeout=1.0)

    assert ok is True
    assert reason is None
    assert calls["docker"] == 1
    assert calls["command"] == 0


def test_restart_service_docker_requires_container() -> None:
    target = service_watchdog.ServiceTarget(
        name="api",
        health_url="http://backend:8000/healthz",
        restart_mode="docker",
    )

    ok, reason = service_watchdog._restart_service(target, timeout=1.0)

    assert ok is False
    assert reason == "missing docker container"


def test_restore_states_resets_persisted_failures_by_default() -> None:
    states, reset_count = service_watchdog._restore_states(
        {
            "api": {
                "failures": 2,
                "last_checked_at": "2026-02-05T06:03:50+00:00",
                "last_error": "connection refused",
                "last_status_code": 503,
                "last_restart_at": "2026-02-05T06:03:30+00:00",
            },
            "orders": {
                "failures": 0,
            },
        },
        reset_failures=True,
    )

    assert reset_count == 1
    assert states["api"].failures == 0
    assert states["api"].last_error is None
    assert states["api"].last_status_code is None
    assert states["api"].last_checked_at is None
    assert states["api"].last_restart_at is None
    assert states["orders"].failures == 0


def test_restore_states_can_keep_failures_when_requested() -> None:
    states, reset_count = service_watchdog._restore_states(
        {
            "account": {
                "failures": 2,
                "last_error": "timeout",
                "last_status_code": 504,
            },
        },
        reset_failures=False,
    )

    assert reset_count == 0
    assert states["account"].failures == 2
    assert states["account"].last_error == "timeout"
    assert states["account"].last_status_code == 504


def test_startup_readiness_waits_until_all_targets_seen_healthy(monkeypatch) -> None:
    targets = [
        service_watchdog.ServiceTarget(
            name="api",
            health_url="http://127.0.0.1:8000/healthz",
        ),
        service_watchdog.ServiceTarget(
            name="market_data",
            health_url="http://127.0.0.1:8102/healthz",
        ),
    ]
    calls: dict[str, int] = {"api": 0, "market_data": 0}

    async def _fake_check(
        target: service_watchdog.ServiceTarget, timeout: float
    ) -> service_watchdog.HealthResult:
        calls[target.name] += 1
        if target.name == "api":
            return service_watchdog.HealthResult(
                healthy=True,
                status_code=200,
                error=None,
                latency_ms=1.0,
            )
        return service_watchdog.HealthResult(
            healthy=calls[target.name] >= 2,
            status_code=200 if calls[target.name] >= 2 else 503,
            error=None if calls[target.name] >= 2 else "status=503",
            latency_ms=1.0,
        )

    async def _fast_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(service_watchdog, "_check_health", _fake_check)
    monkeypatch.setattr(service_watchdog.asyncio, "sleep", _fast_sleep)

    asyncio.run(
        service_watchdog._await_startup_readiness(
            targets=targets,
            timeout=1.0,
            interval=1.0,
            max_wait=5.0,
        )
    )

    assert calls["api"] >= 1
    assert calls["market_data"] >= 2
