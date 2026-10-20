from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

import tools.service_watchdog as service_watchdog
import tools as tools_pkg


def _desired_fixture(collector, count, concurrency, *, pool_enabled=True):
    collector._worker_desired.accept({"schemaVersion": "studio-worker-pool-desired.v1", "revision": 1,
        "initializationId": "1" * 32, "initializationSeedHash": "2" * 64,
        "config": {"enabled": True, "poolEnabled": pool_enabled, "containerCount": count,
                   "containerConcurrency": concurrency}})
    collector._worker_desired.record_applied = lambda _: True


def test_license_service_name_normalizes_broker_runner() -> None:
    assert service_watchdog._normalize_license_service_name("broker-runner") == "broker_runner"
    assert service_watchdog._normalize_license_service_name("broker-runner-service") == "broker_runner"


def test_market_data_vps_sync_job_is_disabled() -> None:
    assert "sync_market_data_to_vps" in service_watchdog.DISABLED_SCHEDULED_JOB_NAMES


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


def test_parse_services_supports_per_target_failure_limit() -> None:
    targets = service_watchdog._parse_services(
        "market-data|http://market-data:8102/healthz||"
        "restart_mode=docker,docker_container=algo-trader-market-data,max_failures=3"
    )

    assert len(targets) == 1
    assert targets[0].max_failures == 3


def test_market_data_uses_three_consecutive_failures_by_default(monkeypatch) -> None:
    monkeypatch.delenv("SERVICE_WATCHDOG_MARKET_DATA_MAX_FAILURES", raising=False)

    targets = service_watchdog._parse_services(
        "market-data|http://market-data:8102/healthz||"
        "restart_mode=docker,docker_container=algo-trader-market-data"
    )

    assert targets[0].max_failures == 3


def test_run_once_uses_per_target_failure_limit(monkeypatch) -> None:
    target = service_watchdog.ServiceTarget(
        name="market-data",
        health_url="http://market-data:8102/healthz",
        restart_command="true",
        max_failures=2,
    )
    states = {
        "market-data": service_watchdog.ServiceState(
            seen_healthy=True,
            first_healthy_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
    }
    restart_calls = {"count": 0}

    async def _unhealthy(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return service_watchdog.HealthResult(False, 503, "status=503", 1.0)

    def _restart(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        restart_calls["count"] += 1
        return True, None

    monkeypatch.setattr(service_watchdog, "_check_health", _unhealthy)
    monkeypatch.setattr(service_watchdog, "_restart_service", _restart)
    monkeypatch.setattr(service_watchdog, "_license_allows_target_restart", lambda _: True)

    for _ in range(2):
        asyncio.run(
            service_watchdog._run_once(
                targets=[target],
                states=states,
                timeout=1.0,
                check_interval=5.0,
                max_failures=6,
                restart_timeout=1.0,
                restart_cooldown=0.0,
                post_restart_grace=0.0,
                min_uptime_before_restart=0.0,
            )
        )

    assert restart_calls["count"] == 1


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


def test_studio_worker_pool_reconcile_runs_configured_script(tmp_path: Path) -> None:
    marker = tmp_path / "marker.json"
    script = tmp_path / "run_studio_worker_pool.sh"
    marker_path = str(marker).replace("'", "'\\''")
    script.write_text(
        "#!/usr/bin/env bash\n"
        "printf '{\"args\":[\"%s\",\"%s\"],\"count\":\"%s\",\"concurrency\":\"%s\",\"contract\":\"%s\"}' "
        "\"$1\" \"${2:-}\" \"$STRATEGY_STUDIO_WORKER_POOL_CONTAINER_COUNT\" "
        f"\"$STRATEGY_STUDIO_WORKER_POOL_CONTAINER_CONCURRENCY\" \"$STRATEGY_STUDIO_WORKFLOW_CONTRACT_VERSION\" > '{marker_path}'\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    collector = service_watchdog.EventCollector(
        service_watchdog.CollectorConfig(
            enabled=True,
            host="127.0.0.1",
            port=0,
            max_buffer=100,
            flush_batch_size=10,
            forward_timeout=1.0,
            audit_service_url="",
            queue_path=str(tmp_path / "queue.jsonl"),
        ),
        studio_worker_pool=service_watchdog.StudioWorkerPoolConfig(
            enabled=True,
            script_path=str(script),
            cwd=str(tmp_path),
            timeout=5.0,
            max_count=10,
        ),
    )

    _desired_fixture(collector, 3, 7)
    result = collector._reconcile_studio_worker_pool(
        collector._studio_worker_pool,
        {
            "enabled": True,
            "poolEnabled": True,
            "containerCount": 3,
            "containerConcurrency": 7,
            "reason": "test",
            "source": "unit",
            "workflowContractVersion": "strategy-studio.workflow-contract.v2",
        },
    )

    assert result["succeeded"] is True
    assert result["desired_count"] == 3
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload == {
        "args": ["reconcile", "3"],
        "count": "3",
        "concurrency": "7",
        "contract": "strategy-studio.workflow-contract.v2",
    }


def _diagnostic_pool_collector(tmp_path, script):
    collector = service_watchdog.EventCollector(
        service_watchdog.CollectorConfig(enabled=True, host="127.0.0.1", port=0, max_buffer=100,
            flush_batch_size=10, forward_timeout=1.0, audit_service_url="", queue_path=str(tmp_path / "queue.jsonl")),
        studio_worker_pool=service_watchdog.StudioWorkerPoolConfig(enabled=True, script_path=str(script),
            cwd=str(tmp_path), timeout=5.0, max_count=10))
    _desired_fixture(collector, 3, 7)
    return collector


def test_real_failed_manager_process_logs_safe_traceback(tmp_path, monkeypatch, capsys):
    script = tmp_path / "failing_manager.py"
    script.write_text("#!/usr/bin/env python3\n"
                     'raise RuntimeError("GET /containers/private-body failed: HTTP 503 token=private-secret")\n')
    script.chmod(0o755)
    monkeypatch.setenv("SERVICE_WATCHDOG_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(service_watchdog, "_LOG_RECENT", {})
    collector = _diagnostic_pool_collector(tmp_path, script)
    result = collector.reconcile_studio_worker_pool_from_config()
    assert result["succeeded"] is False and result["return_code"] == 1
    service_watchdog._log_worker_reconcile_result(result)
    record = json.loads(capsys.readouterr().out)
    assert record["message"] == "worker pool reconcile failed"
    context = record["context"]
    assert context["managerReturnCode"] == 1 and context["desiredRevision"] == 1
    assert context["desiredCount"] == 3 and context["phase"] == "FAILED"
    assert 'File "failing_manager.py", line 2, in <module>' in context["stderr"]
    assert "HTTP request failed (status=503)" in context["stderr"]
    assert "private-" not in json.dumps(record)


def test_manager_timeout_captures_exception_without_command(tmp_path, monkeypatch, capsys):
    script = tmp_path / "unused.sh"
    script.write_text("#!/bin/sh\n")
    monkeypatch.setenv("SERVICE_WATCHDOG_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(service_watchdog, "_LOG_RECENT", {})
    collector = _diagnostic_pool_collector(tmp_path, script)

    def expire(*args, **kwargs):
        raise subprocess.TimeoutExpired(["private-command", "private-token"], 5,
            output=b"private-stdout", stderr=b"ConnectionError: connection refused token=private-stderr")

    monkeypatch.setattr(service_watchdog, "run_pinned_action", expire)
    result = collector.reconcile_studio_worker_pool_from_config()
    assert result["timed_out"] is True
    service_watchdog._log_worker_reconcile_result(result)
    record = json.loads(capsys.readouterr().out)
    context = record["context"]
    assert context["managerReturnCode"] is None and context["timedOut"] is True
    assert context["exception"]["type"] == "TimeoutExpired"
    assert any(frame["function"] == "expire" for frame in context["exception"]["stack"])
    assert "connection refused" in context["stderr"]
    assert "private-" not in json.dumps(record)


def test_studio_worker_pool_source_reconcile_uses_event_maintained_desired_config(tmp_path: Path) -> None:
    marker = tmp_path / "marker.txt"
    script = tmp_path / "run_studio_worker_pool.sh"
    marker_path = str(marker).replace("'", "'\\''")
    script.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s %s %s' \"$1\" \"${{2:-}}\" \"$STRATEGY_STUDIO_WORKER_POOL_CONTAINER_CONCURRENCY\" > '{marker_path}'\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    config = service_watchdog.StudioWorkerPoolConfig(
        enabled=True,
        script_path=str(script),
        cwd=str(tmp_path),
        timeout=5.0,
        container_count=3,
        container_concurrency=7,
        reconcile_interval_seconds=17.0,
    )
    collector = service_watchdog.EventCollector(
        service_watchdog.CollectorConfig(
            enabled=False,
            host="127.0.0.1",
            port=0,
            max_buffer=100,
            flush_batch_size=10,
            forward_timeout=1.0,
            audit_service_url="",
            queue_path=str(tmp_path / "queue.jsonl"),
        ),
        studio_worker_pool=config,
    )

    _desired_fixture(collector, 2, 4)
    result = collector.reconcile_studio_worker_pool_from_config()
    repeated = collector.reconcile_studio_worker_pool_from_config()
    assert repeated["desired_count"] == 2

    assert result["succeeded"] is True
    assert result["reason"] == "watchdog_source_changed"
    assert result["source"] == "service-watchdog"
    assert marker.read_text(encoding="utf-8") == "reconcile 2 4"


def test_studio_worker_pool_config_reads_reconcile_interval() -> None:
    config = service_watchdog._build_studio_worker_pool_config_from_env(
        {
            "SERVICE_WATCHDOG_STUDIO_WORKER_POOL_ENABLED": "1",
            "SERVICE_WATCHDOG_STUDIO_WORKER_POOL_RECONCILE_INTERVAL_SECONDS": "17",
        }
    )

    assert config.enabled is True
    assert config.reconcile_interval_seconds == 17.0


def test_studio_worker_pool_actions_are_serialized(tmp_path: Path) -> None:
    collector = service_watchdog.EventCollector(
        service_watchdog.CollectorConfig(
            enabled=True,
            host="127.0.0.1",
            port=0,
            max_buffer=100,
            flush_batch_size=10,
            forward_timeout=1.0,
            audit_service_url="",
            queue_path=str(tmp_path / "queue.jsonl"),
        ),
    )
    config = service_watchdog.StudioWorkerPoolConfig(
        enabled=True,
        script_path=str(tmp_path / "unused.sh"),
        cwd=str(tmp_path),
        timeout=5.0,
    )
    state_lock = threading.Lock()
    active_calls = 0
    max_active_calls = 0

    def _run_locked(_config, _payload, *, action: str):
        nonlocal active_calls, max_active_calls
        with state_lock:
            active_calls += 1
            max_active_calls = max(max_active_calls, active_calls)
        time.sleep(0.05)
        with state_lock:
            active_calls -= 1
        return {"succeeded": True, "action": action}

    collector._run_studio_worker_pool_action_locked = _run_locked  # type: ignore[method-assign]
    results: list[dict[str, object]] = []

    def _invoke(action: str) -> None:
        results.append(collector._run_studio_worker_pool_action(config, {}, action=action))

    threads = [
        threading.Thread(target=_invoke, args=("reconcile",)),
        threading.Thread(target=_invoke, args=("restart",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert max_active_calls == 1
    assert {str(result["action"]) for result in results} == {"reconcile", "restart"}


def test_studio_worker_pool_reconcile_stops_when_pool_disabled(tmp_path: Path) -> None:
    marker = tmp_path / "marker.txt"
    script = tmp_path / "run_studio_worker_pool.sh"
    marker_path = str(marker).replace("'", "'\\''")
    script.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s %s' \"$1\" \"${{2:-}}\" > '{marker_path}'\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    collector = service_watchdog.EventCollector(
        service_watchdog.CollectorConfig(
            enabled=True,
            host="127.0.0.1",
            port=0,
            max_buffer=100,
            flush_batch_size=10,
            forward_timeout=1.0,
            audit_service_url="",
            queue_path=str(tmp_path / "queue.jsonl"),
        ),
        studio_worker_pool=service_watchdog.StudioWorkerPoolConfig(
            enabled=True,
            script_path=str(script),
            cwd=str(tmp_path),
            timeout=5.0,
            max_count=10,
        ),
    )

    _desired_fixture(collector, 5, 8, pool_enabled=False)
    result = collector._reconcile_studio_worker_pool(
        collector._studio_worker_pool,
        {"enabled": True, "poolEnabled": False, "containerCount": 5},
    )

    assert result["succeeded"] is True
    assert result["desired_count"] == 0
    assert marker.read_text(encoding="utf-8") == "reconcile 0"


def test_studio_worker_pool_restart_uses_configured_pool_size(tmp_path: Path) -> None:
    marker = tmp_path / "marker.json"
    script = tmp_path / "run_studio_worker_pool.sh"
    marker_path = str(marker).replace("'", "'\\''")
    script.write_text(
        "#!/usr/bin/env bash\n"
        "printf '{\"args\":[\"%s\",\"%s\"],\"count\":\"%s\",\"concurrency\":\"%s\"}' "
        "\"$1\" \"${2:-}\" \"$STRATEGY_STUDIO_WORKER_POOL_CONTAINER_COUNT\" "
        f"\"$STRATEGY_STUDIO_WORKER_POOL_CONTAINER_CONCURRENCY\" > '{marker_path}'\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    collector = service_watchdog.EventCollector(
        service_watchdog.CollectorConfig(
            enabled=True,
            host="127.0.0.1",
            port=0,
            max_buffer=100,
            flush_batch_size=10,
            forward_timeout=1.0,
            audit_service_url="",
            queue_path=str(tmp_path / "queue.jsonl"),
        ),
        studio_worker_pool=service_watchdog.StudioWorkerPoolConfig(
            enabled=True,
            script_path=str(script),
            cwd=str(tmp_path),
            timeout=5.0,
            max_count=10,
            container_count=3,
            container_concurrency=7,
        ),
    )

    _desired_fixture(collector, 3, 7)
    result = collector._restart_studio_worker_pool(collector._studio_worker_pool, {})

    assert result["succeeded"] is True
    assert result["desired_count"] == 3
    assert json.loads(marker.read_text(encoding="utf-8")) == {
        "args": ["restart", "3"],
        "count": "3",
        "concurrency": "7",
    }


def test_notification_endpoint_uses_api_service_url() -> None:
    endpoint = service_watchdog._notification_endpoint_from_env(
        {"API_SERVICE_URL": "http://backend:8000"}
    )

    assert endpoint == "http://backend:8000/notifications"


def test_publish_watchdog_notification_posts_to_backend(monkeypatch) -> None:
    requests: list[object] = []

    class _FakeResponse:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return b"{}"

        def getcode(self):
            return self.status

    def _fake_urlopen(request, timeout):  # type: ignore[no-untyped-def]
        requests.append(request)
        assert timeout == 3.0
        return _FakeResponse()

    monkeypatch.setenv("API_SERVICE_URL", "http://backend:8000")
    monkeypatch.setattr(service_watchdog.urllib_request, "urlopen", _fake_urlopen)

    service_watchdog._publish_watchdog_notification(
        title="服务重启通知",
        message="market-data 服务触发重启，结果：成功。",
        level="info",
        metadata={"service": "market-data", "action": "restart"},
    )

    assert requests
    request = requests[0]
    assert request.full_url == "http://backend:8000/notifications"
    payload = json.loads(request.data.decode("utf-8"))
    assert payload["category"] == "system"
    assert payload["metadata"]["service"] == "market-data"


def test_unlicensed_broker_runner_stop_publishes_binding_notification(monkeypatch) -> None:
    notifications: list[dict[str, object]] = []

    class _FakeManager:
        def snapshot(self):
            return {
                "license_state": "expired_hard",
                "activation_required": True,
                "allowed_services": [],
            }

        def should_force_shutdown(self):
            return True

        def is_service_allowed(self, service_name: str, *, purpose: str):
            assert purpose == "runtime"
            return service_name in {"api", "frontend", "service_watchdog"}

    class _FakeController:
        def __init__(self, *, host: str, timeout: float) -> None:
            assert host == "unix:///var/run/docker.sock"
            assert timeout == 5.0

        async def fetch_container_status(self, container: str):
            assert container == "algo-trader-broker-runner"
            return {"exists": True, "running": True}

        async def container_action(self, container: str, action: str):
            assert container == "algo-trader-broker-runner"
            assert action == "stop"
            return {"succeeded": True}

    async def _fake_notify(**kwargs):  # type: ignore[no-untyped-def]
        notifications.append(kwargs)

    monkeypatch.setattr(service_watchdog.LocalLicenseManager, "default", lambda: _FakeManager())
    monkeypatch.setattr(service_watchdog, "DockerRuntimeController", _FakeController)
    monkeypatch.setattr(service_watchdog, "_publish_watchdog_notification_async", _fake_notify)

    asyncio.run(
        service_watchdog._enforce_license_targets(
            [
                service_watchdog.ServiceTarget(
                    name="broker-runner",
                    health_url="http://127.0.0.1:8110/healthz",
                    docker_container="algo-trader-broker-runner",
                    docker_host="unix:///var/run/docker.sock",
                )
            ]
        )
    )

    assert notifications
    notification = notifications[0]
    assert notification["title"] == "需要绑定云端用户"
    assert notification["level"] == "warning"
    metadata = notification["metadata"]
    assert metadata["normalized_service"] == "broker_runner"
    assert metadata["reason"] == "license_binding_required"
    assert metadata["activation_required"] is True


def test_expired_license_keeps_login_shell_running(monkeypatch) -> None:
    stopped: list[str] = []

    class _FakeManager:
        def snapshot(self):
            return {
                "license_state": "expired_hard",
                "activation_required": True,
                "allowed_services": [],
            }

        def is_service_allowed(self, service_name: str, *, purpose: str):
            assert purpose == "runtime"
            return service_name in {"api", "frontend", "service_watchdog"}

    class _FakeController:
        def __init__(self, *, host: str, timeout: float) -> None:
            assert host == "unix:///var/run/docker.sock"
            assert timeout == 5.0

        async def fetch_container_status(self, container: str):
            return {"exists": True, "running": True}

        async def container_action(self, container: str, action: str):
            assert action == "stop"
            stopped.append(container)
            return {"succeeded": True}

    monkeypatch.setattr(service_watchdog.LocalLicenseManager, "default", lambda: _FakeManager())
    monkeypatch.setattr(service_watchdog, "DockerRuntimeController", _FakeController)
    monkeypatch.setattr(
        service_watchdog,
        "_publish_watchdog_notification_async",
        lambda **_kwargs: asyncio.sleep(0),
    )

    asyncio.run(
        service_watchdog._enforce_license_targets(
            [
                service_watchdog.ServiceTarget(
                    name="api",
                    health_url="http://backend:8000/healthz",
                    docker_container="algo-trader-backend",
                    docker_host="unix:///var/run/docker.sock",
                ),
                service_watchdog.ServiceTarget(
                    name="frontend",
                    health_url="http://frontend/",
                    docker_container="algo-trader-frontend",
                    docker_host="unix:///var/run/docker.sock",
                ),
                service_watchdog.ServiceTarget(
                    name="orders",
                    health_url="http://orders:8101/healthz",
                    docker_container="algo-trader-orders",
                    docker_host="unix:///var/run/docker.sock",
                ),
            ]
        )
    )

    assert stopped == ["algo-trader-orders"]


def test_watchdog_restart_action_is_blocked_when_binding_is_inactive(monkeypatch) -> None:
    class _FakeManager:
        def is_service_allowed(self, service_name: str, *, purpose: str) -> bool:
            assert service_name == "risk"
            assert purpose == "runtime"
            return False

    restart_calls = {"count": 0}

    def _fake_restart(*args, **kwargs):  # type: ignore[no-untyped-def]
        restart_calls["count"] += 1
        return True, None

    monkeypatch.setattr(service_watchdog.LocalLicenseManager, "default", lambda: _FakeManager())
    monkeypatch.setattr(service_watchdog, "_restart_service", _fake_restart)
    collector = service_watchdog.EventCollector(
        service_watchdog.CollectorConfig(
            enabled=True,
            host="127.0.0.1",
            port=0,
            max_buffer=100,
            flush_batch_size=10,
            forward_timeout=1.0,
            audit_service_url="",
            queue_path="/tmp/watchdog-license-block.jsonl",
        )
    )

    result = collector._restart_service_target(
        service_watchdog.ServiceTarget(name="risk", health_url="http://risk/healthz"),
        reason="test",
        source="unit",
    )

    assert result["succeeded"] is False
    assert result["blocked"] is True
    assert "license binding" in result["detail"]
    assert restart_calls["count"] == 0


def test_watchdog_remains_active_during_offline_license_grace(monkeypatch) -> None:
    class _FakeManager:
        def snapshot(self):
            return {
                "license_state": "grace_offline",
                "activation_required": False,
            }

    monkeypatch.setattr(service_watchdog.LocalLicenseManager, "default", lambda: _FakeManager())

    suspended, snapshot = service_watchdog._license_suspends_service_watchdog()

    assert suspended is False
    assert snapshot["license_state"] == "grace_offline"


def test_redis_failure_suspends_business_watchdog_but_keeps_bootstrap_restarts(
    monkeypatch,
) -> None:
    class _UnavailableManager:
        def snapshot(self):
            raise ConnectionError("redis unavailable")

        def is_service_allowed(self, *_args, **_kwargs):
            raise ConnectionError("redis unavailable")

    monkeypatch.setattr(
        service_watchdog.LocalLicenseManager,
        "default",
        lambda: _UnavailableManager(),
    )

    suspended, snapshot = service_watchdog._license_suspends_service_watchdog()
    assert suspended is True
    assert snapshot["license_state"] == "unavailable"

    api_target = service_watchdog.ServiceTarget(
        name="api",
        health_url="http://backend:8000/healthz",
    )
    orders_target = service_watchdog.ServiceTarget(
        name="orders",
        health_url="http://orders:8101/healthz",
    )
    assert service_watchdog._license_allows_target_restart(api_target) is True
    assert service_watchdog._license_allows_target_restart(orders_target) is False


def test_cloud_watchdog_targets_skip_local_license_enforcement(monkeypatch) -> None:
    class _UnexpectedManager:
        def snapshot(self):
            raise AssertionError("cloud watchdog profile must not read local license state")

    monkeypatch.setattr(service_watchdog.LocalLicenseManager, "default", lambda: _UnexpectedManager())

    asyncio.run(
        service_watchdog._enforce_license_targets(
            [
                service_watchdog.ServiceTarget(
                    name="cloud-platform",
                    health_url="http://cloud-platform:8201/healthz",
                    docker_container="cloud-platform",
                    docker_host="unix:///var/run/docker.sock",
                ),
                service_watchdog.ServiceTarget(
                    name="cloud-strategy-studio",
                    health_url="http://cloud-strategy-studio-service:8112/healthz",
                    docker_container="cloud-strategy-studio-service",
                    docker_host="unix:///var/run/docker.sock",
                ),
            ]
        )
    )


def test_ib_gateway_restart_notification_preserves_reason(monkeypatch) -> None:
    notifications: list[dict[str, object]] = []

    class _FakeController:
        def __init__(self, *, host: str, timeout: float) -> None:
            assert host == "unix:///var/run/docker.sock"
            assert timeout == 5.0

        async def container_action(self, container: str, action: str):
            assert container == "ib-gateway"
            assert action == "restart"
            return {"succeeded": True, "status_code": 200, "detail": "restarted"}

    async def _fake_notify(**kwargs):  # type: ignore[no-untyped-def]
        notifications.append(kwargs)

    async def _ready(_config, _controller):  # type: ignore[no-untyped-def]
        return {
            "ready": True,
            "attempts": 3,
            "stable_successes": 3,
            "detail": "container, VNC and IB API are ready",
        }

    monkeypatch.setattr(service_watchdog, "DockerRuntimeController", _FakeController)
    monkeypatch.setattr(service_watchdog, "_wait_for_ib_gateway_ready", _ready)
    monkeypatch.setattr(service_watchdog, "_publish_watchdog_notification_async", _fake_notify)

    result = asyncio.run(
        service_watchdog._restart_ib_gateway(
            service_watchdog.IBGatewayWatchdogConfig(
                enabled=True,
                container="ib-gateway",
                docker_host="unix:///var/run/docker.sock",
                restart_timeout=5.0,
                max_uptime_seconds=0.0,
                restart_cooldown_seconds=0.0,
                post_restart_grace_seconds=0.0,
                skip_us_equity_market_hours=False,
            ),
            reason="ib_competing_live_session",
            source="market-data:auto-recovery",
        )
    )

    assert result["succeeded"] is True
    assert result["reason"] == "ib_competing_live_session"
    assert notifications
    metadata = notifications[0]["metadata"]
    assert metadata["service"] == "ib_gateway"
    assert metadata["reason"] == "ib_competing_live_session"
    assert metadata["source"] == "market-data:auto-recovery"
    assert metadata["detail"] is None


def test_ib_gateway_restart_waits_for_source_when_readiness_is_pending(monkeypatch) -> None:
    restart_calls: list[str] = []
    readiness_results = iter(
        [
            {"ready": False, "attempts": 10, "detail": "VNC unavailable"},
            {
                "ready": True,
                "attempts": 4,
                "stable_successes": 3,
                "detail": "container, VNC and IB API are ready",
            },
        ]
    )

    class _FakeController:
        def __init__(self, *, host: str, timeout: float) -> None:
            pass

        async def container_action(self, container: str, action: str):
            restart_calls.append(f"{container}:{action}")
            return {"succeeded": True, "status_code": 204, "detail": "restarted"}

    async def _ready(_config, _controller):  # type: ignore[no-untyped-def]
        return next(readiness_results)

    async def _fake_notify(**_kwargs):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(service_watchdog, "DockerRuntimeController", _FakeController)
    monkeypatch.setattr(service_watchdog, "_wait_for_ib_gateway_ready", _ready)
    monkeypatch.setattr(service_watchdog, "_publish_watchdog_notification_async", _fake_notify)

    result = asyncio.run(
        service_watchdog._restart_ib_gateway(
            service_watchdog.IBGatewayWatchdogConfig(
                enabled=True,
                container="ib-gateway",
                docker_host="unix:///var/run/docker.sock",
                restart_timeout=5.0,
                max_uptime_seconds=0.0,
                restart_cooldown_seconds=0.0,
                post_restart_grace_seconds=0.0,
                skip_us_equity_market_hours=False,
                restart_attempts=2,
            ),
            reason="manual restart",
        )
    )

    assert result["succeeded"] is False
    assert result["restart_attempts"] == 1
    assert result["readiness"]["ready"] is False
    assert restart_calls == ["ib-gateway:restart"]


def test_gateway_readiness_observes_own_runner_only_after_real_changes(monkeypatch) -> None:
    from unittest.mock import AsyncMock, Mock
    import httpx
    from types import SimpleNamespace
    observed = []
    native_probe = AsyncMock(side_effect=AssertionError("native data belongs to Runner adapter"))
    monkeypatch.setattr(service_watchdog, "_probe_vnc_endpoint", native_probe, raising=False)
    monkeypatch.setattr(service_watchdog, "_probe_ib_api_endpoint", native_probe, raising=False)
    async def wait(read, ready, **kwargs):
        # The shared dependency event waiter is separately covered. A real source
        # change, not elapsed time, permits this second observation.
        first = await read()
        assert not ready(first)
        observed.append(('service.registry','broker-runner'))
        second = await read()
        assert ready(second)
    monkeypatch.setattr('src.server.dependency_events.wait_for_dependency', wait)
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*a): pass
        async def get(self,url):
            assert url.endswith('/readyz')
            ready = bool(observed)
            return httpx.Response(200,json={'status':'ready' if ready else 'starting',
                'connection':{'connected':ready}},request=httpx.Request('GET',url))
    monkeypatch.setattr(httpx,'AsyncClient',Client)
    monkeypatch.delenv('REDIS_URL',raising=False)
    config = service_watchdog.IBGatewayWatchdogConfig(enabled=True,container='ib-gateway',docker_host='',
        restart_timeout=5,max_uptime_seconds=0,restart_cooldown_seconds=0,post_restart_grace_seconds=0)
    result = asyncio.run(service_watchdog._wait_for_ib_gateway_ready(config,object()))
    assert result['ready'] and result['attempts'] == 2
    native_probe.assert_not_called()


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
    assert states["api"].seen_healthy is False
    assert states["api"].prehealthy_failures == 0
    assert states["api"].prehealthy_next_check_at is None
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
            name="market-data",
            health_url="http://127.0.0.1:8102/healthz",
        ),
    ]
    calls: dict[str, int] = {"api": 0, "market-data": 0}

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

    from tools.watchdog_events import WatchdogEvents
    class Sources(WatchdogEvents):
        def start(self,*args,**kwargs):
            self.notify('startup')
        async def next(self):
            if calls['market-data'] == 1:
                self.notify('services','market-data')
            return await super().next()
    monkeypatch.setattr('tools.watchdog_events.WatchdogEvents',Sources)
    monkeypatch.setattr(service_watchdog, "_check_health", _fake_check)

    seen = asyncio.run(
        service_watchdog._await_startup_readiness(
            targets=targets,
            timeout=1.0,
            interval=1.0,
            max_wait=5.0,
        )
    )

    assert seen == {"api", "market-data"}
    assert calls["api"] == 1
    assert calls["market-data"] == 2


def test_run_once_skips_restart_until_service_seen_healthy(monkeypatch) -> None:
    target = service_watchdog.ServiceTarget(
        name="api",
        health_url="http://127.0.0.1:8000/healthz",
        restart_command="echo restart",
    )
    states: dict[str, service_watchdog.ServiceState] = {}
    restart_calls = {"count": 0}

    async def _fake_check(
        _: service_watchdog.ServiceTarget, timeout: float
    ) -> service_watchdog.HealthResult:
        return service_watchdog.HealthResult(
            healthy=False,
            status_code=503,
            error="status=503",
            latency_ms=1.0,
        )

    def _fake_restart(
        _: service_watchdog.ServiceTarget, *, timeout: float
    ) -> tuple[bool, str | None]:
        restart_calls["count"] += 1
        return True, None

    monkeypatch.setattr(service_watchdog, "_check_health", _fake_check)
    monkeypatch.setattr(service_watchdog, "_restart_service", _fake_restart)

    asyncio.run(
            service_watchdog._run_once(
                targets=[target],
                states=states,
                timeout=1.0,
                check_interval=5.0,
                max_failures=3,
                restart_timeout=1.0,
                restart_cooldown=30.0,
                post_restart_grace=0.0,
                min_uptime_before_restart=0.0,
            )
        )

    state = states["api"]
    assert state.seen_healthy is False
    assert state.failures == 0
    assert state.prehealthy_failures == 1
    assert restart_calls["count"] == 0


def test_run_once_can_restart_selected_docker_service_before_first_healthy(monkeypatch) -> None:
    target = service_watchdog.ServiceTarget(
        name="cloud-strategy-studio",
        health_url="http://cloud-strategy-studio-service:8112/healthz",
        restart_mode="docker",
        docker_container="cloud-strategy-studio-service",
        restart_before_first_healthy=True,
    )
    states: dict[str, service_watchdog.ServiceState] = {}
    restart_calls = {"count": 0}

    async def _fake_check(
        _: service_watchdog.ServiceTarget, timeout: float
    ) -> service_watchdog.HealthResult:
        return service_watchdog.HealthResult(False, None, "connection refused", 1.0)

    def _fake_restart(
        _: service_watchdog.ServiceTarget, *, timeout: float
    ) -> tuple[bool, str | None]:
        restart_calls["count"] += 1
        return True, None

    monkeypatch.setattr(service_watchdog, "_check_health", _fake_check)
    monkeypatch.setattr(service_watchdog, "_restart_service", _fake_restart)
    monkeypatch.setattr(service_watchdog, "_license_allows_target_restart", lambda _: True)

    asyncio.run(
        service_watchdog._run_once(
            targets=[target],
            states=states,
            timeout=1.0,
            check_interval=5.0,
            max_failures=1,
            restart_timeout=1.0,
            restart_cooldown=0.0,
            post_restart_grace=0.0,
            min_uptime_before_restart=0.0,
        )
    )

    assert restart_calls["count"] == 1


def test_run_once_restarts_after_service_seen_healthy(monkeypatch) -> None:
    target = service_watchdog.ServiceTarget(
        name="api",
        health_url="http://127.0.0.1:8000/healthz",
        restart_command="echo restart",
    )
    states: dict[str, service_watchdog.ServiceState] = {}
    restart_calls = {"count": 0}
    responses = [
        service_watchdog.HealthResult(True, 200, None, 1.0),
        service_watchdog.HealthResult(False, 503, "status=503", 1.0),
        service_watchdog.HealthResult(False, 503, "status=503", 1.0),
        service_watchdog.HealthResult(False, 503, "status=503", 1.0),
        service_watchdog.HealthResult(True, 200, None, 1.0),
    ]

    async def _fake_check(
        _: service_watchdog.ServiceTarget, timeout: float
    ) -> service_watchdog.HealthResult:
        return responses.pop(0)

    def _fake_restart(
        _: service_watchdog.ServiceTarget, *, timeout: float
    ) -> tuple[bool, str | None]:
        restart_calls["count"] += 1
        return True, None

    monkeypatch.setattr(service_watchdog, "_check_health", _fake_check)
    monkeypatch.setattr(service_watchdog, "_restart_service", _fake_restart)
    monkeypatch.setattr(service_watchdog, "_license_allows_target_restart", lambda _target: True)

    for _ in range(4):
        asyncio.run(
            service_watchdog._run_once(
                targets=[target],
                states=states,
                timeout=1.0,
                check_interval=5.0,
                max_failures=3,
                restart_timeout=1.0,
                restart_cooldown=0.0,
                post_restart_grace=0.0,
                min_uptime_before_restart=0.0,
            )
        )

    state = states["api"]
    assert state.seen_healthy is True
    assert state.last_restart_ok is True
    assert restart_calls["count"] == 1


def test_run_once_defers_restart_during_min_uptime(monkeypatch) -> None:
    target = service_watchdog.ServiceTarget(
        name="strategy",
        health_url="http://127.0.0.1:8104/healthz",
        restart_command="echo restart",
    )
    state = service_watchdog.ServiceState(
        seen_healthy=True,
        first_healthy_at=service_watchdog._utc_now(),
        failures=2,
    )
    states = {"strategy": state}
    restart_calls = {"count": 0}

    async def _fake_check(
        _: service_watchdog.ServiceTarget, timeout: float
    ) -> service_watchdog.HealthResult:
        return service_watchdog.HealthResult(
            healthy=False,
            status_code=503,
            error="status=503",
            latency_ms=1.0,
        )

    def _fake_restart(
        _: service_watchdog.ServiceTarget, *, timeout: float
    ) -> tuple[bool, str | None]:
        restart_calls["count"] += 1
        return True, None

    monkeypatch.setattr(service_watchdog, "_check_health", _fake_check)
    monkeypatch.setattr(service_watchdog, "_restart_service", _fake_restart)

    asyncio.run(
        service_watchdog._run_once(
            targets=[target],
            states=states,
            timeout=1.0,
            check_interval=5.0,
            max_failures=3,
            restart_timeout=1.0,
            restart_cooldown=0.0,
            post_restart_grace=0.0,
            min_uptime_before_restart=600.0,
        )
    )

    assert restart_calls["count"] == 0
    assert states["strategy"].failures == 3


def test_run_once_restarts_only_one_service_per_cycle(monkeypatch) -> None:
    targets = [
        service_watchdog.ServiceTarget(
            name="api",
            health_url="http://127.0.0.1:8000/healthz",
            restart_command="echo restart-api",
        ),
        service_watchdog.ServiceTarget(
            name="strategy",
            health_url="http://127.0.0.1:8104/healthz",
            restart_command="echo restart-strategy",
        ),
    ]
    now = service_watchdog._utc_now()
    states = {
        "api": service_watchdog.ServiceState(
            seen_healthy=True,
            first_healthy_at=now,
            failures=2,
        ),
        "strategy": service_watchdog.ServiceState(
            seen_healthy=True,
            first_healthy_at=now,
            failures=2,
        ),
    }
    restart_calls = {"count": 0}

    async def _fake_check(
        _: service_watchdog.ServiceTarget, timeout: float
    ) -> service_watchdog.HealthResult:
        return service_watchdog.HealthResult(
            healthy=False,
            status_code=503,
            error="status=503",
            latency_ms=1.0,
        )

    def _fake_restart(
        _: service_watchdog.ServiceTarget, *, timeout: float
    ) -> tuple[bool, str | None]:
        restart_calls["count"] += 1
        return True, None

    monkeypatch.setattr(service_watchdog, "_check_health", _fake_check)
    monkeypatch.setattr(service_watchdog, "_restart_service", _fake_restart)
    monkeypatch.setattr(service_watchdog, "_license_allows_target_restart", lambda _target: True)

    asyncio.run(
        service_watchdog._run_once(
            targets=targets,
            states=states,
            timeout=1.0,
            check_interval=5.0,
            max_failures=3,
            restart_timeout=1.0,
            restart_cooldown=0.0,
            post_restart_grace=0.0,
            min_uptime_before_restart=0.0,
        )
    )

    assert restart_calls["count"] == 1


def test_ib_gateway_restart_allowed_blocks_during_us_equity_market_hours(
    monkeypatch,
) -> None:
    retry_at = datetime(2026, 4, 29, 20, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(service_watchdog, "_us_equity_market_open", lambda now=None: True)
    monkeypatch.setattr(
        service_watchdog,
        "_next_us_equity_market_closed_at",
        lambda now=None: retry_at,
    )
    config = service_watchdog.IBGatewayWatchdogConfig(
        enabled=True,
        container="ib-gateway",
        docker_host="unix:///var/run/docker.sock",
        restart_timeout=30.0,
        max_uptime_seconds=12 * 3600.0,
        restart_cooldown_seconds=3600.0,
        post_restart_grace_seconds=60.0,
        skip_us_equity_market_hours=True,
    )

    allowed, reason, next_retry_at = service_watchdog._ib_gateway_restart_allowed(
        config,
        reason="uptime_exceeded:50401",
        source="service-watchdog",
    )

    assert allowed is False
    assert reason == "us_equity_market_open"
    assert next_retry_at == retry_at


def test_ib_gateway_restart_allowed_permits_explicit_recovery_during_us_equity_market_hours(
    monkeypatch,
) -> None:
    monkeypatch.setattr(service_watchdog, "_us_equity_market_open", lambda now=None: True)
    config = service_watchdog.IBGatewayWatchdogConfig(
        enabled=True,
        container="ib-gateway",
        docker_host="unix:///var/run/docker.sock",
        restart_timeout=30.0,
        max_uptime_seconds=12 * 3600.0,
        restart_cooldown_seconds=3600.0,
        post_restart_grace_seconds=60.0,
        skip_us_equity_market_hours=True,
    )

    allowed, reason, next_retry_at = service_watchdog._ib_gateway_restart_allowed(
        config,
        reason="ib_market_data_recovery",
        source="market-data:auto-recovery",
    )

    assert allowed is True
    assert reason is None
    assert next_retry_at is None


def test_ib_gateway_blocked_restart_notification_includes_retry_after(monkeypatch) -> None:
    now = datetime(2026, 4, 29, 15, 0, tzinfo=timezone.utc)
    market_close = datetime(2026, 4, 29, 20, 0, tzinfo=timezone.utc)
    notifications: list[dict[str, object]] = []

    async def _fake_notify(**kwargs):  # type: ignore[no-untyped-def]
        notifications.append(kwargs)

    monkeypatch.setattr(service_watchdog, "_utc_now", lambda: now)
    monkeypatch.setattr(service_watchdog, "_us_equity_market_open", lambda now=None: True)
    monkeypatch.setattr(
        service_watchdog,
        "_next_us_equity_market_closed_at",
        lambda now=None: market_close,
    )
    monkeypatch.setattr(service_watchdog, "_publish_watchdog_notification_async", _fake_notify)

    result = asyncio.run(
        service_watchdog._restart_ib_gateway(
            service_watchdog.IBGatewayWatchdogConfig(
                enabled=True,
                container="ib-gateway",
                docker_host="unix:///var/run/docker.sock",
                restart_timeout=30.0,
                max_uptime_seconds=14 * 3600.0,
                restart_cooldown_seconds=3600.0,
                post_restart_grace_seconds=60.0,
                skip_us_equity_market_hours=True,
            ),
            reason="uptime_exceeded:50401",
            source="service-watchdog",
        )
    )

    assert result["blocked"] is True
    assert result["reason"] == "us_equity_market_open"
    assert result["retry_after_seconds"] == 18060.0
    assert result["retry_at"] == "2026-04-29T20:01:00+00:00"
    assert notifications
    assert "预计 5h 1m 0s 后重试" in str(notifications[0]["message"])
    metadata = notifications[0]["metadata"]
    assert metadata["retry_after_seconds"] == 18060.0
    assert metadata["retry_at"] == "2026-04-29T20:01:00+00:00"


def test_ib_gateway_watchdog_restarts_when_uptime_exceeded(monkeypatch) -> None:
    now = datetime(2026, 4, 29, 1, 0, tzinfo=timezone.utc)
    started_at = now - timedelta(hours=15)

    class _FakeController:
        def __init__(self, host: str, timeout: float) -> None:
            self.host = host
            self.timeout = timeout

        async def fetch_container_status(self, container_id: str) -> dict[str, object]:
            return {"exists": True, "running": True, "container": container_id}

        async def fetch_container_started_at(self, container_id: str) -> datetime:
            return started_at

        async def container_action(self, container_id: str, action: str) -> dict[str, object]:
            return {
                "container": container_id,
                "action": action,
                "succeeded": True,
                "status_code": 204,
                "detail": "ok",
            }

    monkeypatch.setattr(service_watchdog, "DockerRuntimeController", _FakeController)
    monkeypatch.setattr(service_watchdog, "_utc_now", lambda: now)
    monkeypatch.setattr(service_watchdog, "_us_equity_market_open", lambda now=None: False)

    async def _ready(_config, _controller):  # type: ignore[no-untyped-def]
        return {"ready": True, "attempts": 3, "stable_successes": 3, "detail": "ready"}

    monkeypatch.setattr(service_watchdog, "_wait_for_ib_gateway_ready", _ready)

    config = service_watchdog.IBGatewayWatchdogConfig(
        enabled=True,
        container="ib-gateway",
        docker_host="unix:///var/run/docker.sock",
        restart_timeout=30.0,
        max_uptime_seconds=14 * 3600.0,
        restart_cooldown_seconds=3600.0,
        post_restart_grace_seconds=60.0,
        skip_us_equity_market_hours=True,
    )

    result = asyncio.run(
        service_watchdog._run_ib_gateway_watchdog_once(
            config,
            last_restart_at=None,
        )
    )

    assert result is not None
    assert result["succeeded"] is True
    assert str(result["reason"]).startswith("uptime_exceeded:")
    assert float(result["uptime_seconds"]) >= 15 * 3600.0


def test_ib_gateway_watchdog_skips_until_next_attempt(monkeypatch) -> None:
    now = datetime(2026, 4, 29, 15, 0, tzinfo=timezone.utc)

    class _UnexpectedController:
        def __init__(self, host: str, timeout: float) -> None:
            raise AssertionError("IB Gateway watchdog should not inspect during retry backoff")

    monkeypatch.setattr(service_watchdog, "DockerRuntimeController", _UnexpectedController)
    monkeypatch.setattr(service_watchdog, "_utc_now", lambda: now)

    config = service_watchdog.IBGatewayWatchdogConfig(
        enabled=True,
        container="ib-gateway",
        docker_host="unix:///var/run/docker.sock",
        restart_timeout=30.0,
        max_uptime_seconds=14 * 3600.0,
        restart_cooldown_seconds=3600.0,
        post_restart_grace_seconds=60.0,
        skip_us_equity_market_hours=True,
    )

    result = asyncio.run(
        service_watchdog._run_ib_gateway_watchdog_once(
            config,
            last_restart_at=None,
            next_attempt_at=now + timedelta(minutes=30),
        )
    )

    assert result is None


def test_missing_license_evidence_never_issues_docker_stop(monkeypatch) -> None:
    from unittest.mock import Mock
    class UnavailableManager:
        def snapshot(self):
            raise TimeoutError('synthetic Redis timeout')
    controller = Mock(side_effect=AssertionError('unknown grant must not operate Docker'))
    monkeypatch.setattr(service_watchdog.LocalLicenseManager, 'default', lambda: UnavailableManager())
    monkeypatch.setattr(service_watchdog, 'DockerRuntimeController', controller)
    asyncio.run(service_watchdog._enforce_license_targets([
        service_watchdog.ServiceTarget(name='broker-runner', health_url='http://isolated.invalid',
                                      docker_container='synthetic-runner')]))
    controller.assert_not_called()


def test_failed_license_decision_after_snapshot_does_not_stop_running_service(monkeypatch) -> None:
    from unittest.mock import Mock
    class UnavailableManager:
        def snapshot(self): return {'license_state': 'active', 'activation_required': False}
        def is_service_allowed(self, *args, **kwargs): raise ConnectionError('synthetic Redis lost')
    controller = Mock(side_effect=AssertionError('unknown decision must not operate Docker'))
    monkeypatch.setattr(service_watchdog.LocalLicenseManager, 'default', lambda: UnavailableManager())
    monkeypatch.setattr(service_watchdog, 'DockerRuntimeController', controller)
    asyncio.run(service_watchdog._enforce_license_targets([
        service_watchdog.ServiceTarget(name='risk', health_url='http://isolated.invalid',
                                      docker_container='synthetic-risk')]))
    controller.assert_not_called()


def test_worker_desired_revision_wakes_native_event_loop_without_periodic_read(tmp_path):
    collector = service_watchdog.EventCollector(
        service_watchdog.CollectorConfig(enabled=False, host="127.0.0.1", port=0, max_buffer=100,
            flush_batch_size=10, forward_timeout=1, audit_service_url="", queue_path=str(tmp_path / "queue.jsonl")))
    notifications = []
    collector.on_change = notifications.append
    _desired_fixture(collector, 2, 4)
    assert notifications == ["worker-pool"]
    # A same-revision repeat is not a new business event. Recovery is.
    same = collector._worker_desired.snapshot()
    collector._worker_desired.accept(same)
    assert notifications == ["worker-pool"]
    collector._worker_desired.unavailable("SubscriptionGap")
    assert collector._worker_desired.snapshot() is None
    collector._worker_desired.accept(same, snapshot=True)
    assert notifications == ["worker-pool", "worker-pool"]
    next_revision = {**same, "revision": 2, "config": {**same["config"], "containerCount": 3}}
    collector._worker_desired.accept(next_revision)
    assert notifications == ["worker-pool"] * 3
    collector.on_change = None
    collector._worker_desired.accept({**next_revision, "revision": 3})
    assert notifications == ["worker-pool"] * 3
