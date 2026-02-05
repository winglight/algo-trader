from __future__ import annotations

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
