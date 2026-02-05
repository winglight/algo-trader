from __future__ import annotations

import time

from tools.service_watchdog import ServiceTarget, _restart_service


def test_restart_service_handles_background_children_without_timeout() -> None:
    target = ServiceTarget(
        name="market_data",
        health_url="http://127.0.0.1:8102/healthz",
        restart_command="sleep 1 &",
    )

    started = time.monotonic()
    ok, reason = _restart_service(target, timeout=0.2)
    elapsed = time.monotonic() - started

    assert ok is True
    assert reason is None
    assert elapsed < 0.5


def test_restart_service_reports_nonzero_exit_code() -> None:
    target = ServiceTarget(
        name="market_data",
        health_url="http://127.0.0.1:8102/healthz",
        restart_command="exit 23",
    )

    ok, reason = _restart_service(target, timeout=1.0)

    assert ok is False
    assert reason == "exit=23"

