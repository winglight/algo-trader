from __future__ import annotations

import asyncio
from datetime import timedelta

import tools.strategy_watchdog as strategy_watchdog


def test_collect_strategy_states_only_fetches_active_strategies(monkeypatch) -> None:
    requested_urls: list[str] = []

    async def _fake_fetch_json(url: str, *, timeout: float = 5.0):  # type: ignore[no-untyped-def]
        requested_urls.append(url)
        if url.endswith("/strategies"):
            return {
                "strategies": [
                    {"id": 1, "name": "Stopped", "active": False},
                    {"id": 2, "name": "MissingState"},
                    {"id": 3, "name": "Running", "active": True, "interval": "5m"},
                ]
            }
        if url.endswith("/strategies/3/runtime"):
            return {"runtime": {"telemetry": {}}}
        raise AssertionError(f"Unexpected request: {url}")

    monkeypatch.setattr(strategy_watchdog, "_fetch_json", _fake_fetch_json)
    monkeypatch.setattr(strategy_watchdog, "_strategy_api_base", lambda: "http://strategy")

    states = asyncio.run(strategy_watchdog._collect_strategy_states())

    assert [state.identifier for state in states] == ["3"]
    assert requested_urls == [
        "http://strategy/strategies",
        "http://strategy/strategies/3/runtime",
    ]


def test_collect_strategy_states_makes_no_runtime_requests_without_active_strategies(
    monkeypatch,
) -> None:
    requested_urls: list[str] = []

    async def _fake_fetch_json(url: str, *, timeout: float = 5.0):  # type: ignore[no-untyped-def]
        requested_urls.append(url)
        return {
            "strategies": [
                {"id": 1, "name": "Stopped", "active": False},
                {"id": 2, "name": "Unknown"},
            ]
        }

    monkeypatch.setattr(strategy_watchdog, "_fetch_json", _fake_fetch_json)
    monkeypatch.setattr(strategy_watchdog, "_strategy_api_base", lambda: "http://strategy")

    assert asyncio.run(strategy_watchdog._collect_strategy_states()) == []
    assert requested_urls == ["http://strategy/strategies"]


def test_collect_strategy_states_waits_for_each_strategy_timeframe(monkeypatch) -> None:
    requested_urls: list[str] = []
    clock = {"now": 0.0}

    async def _fake_fetch_json(url: str, *, timeout: float = 5.0):  # type: ignore[no-untyped-def]
        requested_urls.append(url)
        if url.endswith("/strategies"):
            return {"strategies": [{"id": 3, "name": "Running", "active": True, "interval": "5m"}]}
        return {"runtime": {"telemetry": {}}}

    monkeypatch.setattr(strategy_watchdog, "_fetch_json", _fake_fetch_json)
    monkeypatch.setattr(strategy_watchdog, "_strategy_api_base", lambda: "http://strategy")
    monkeypatch.setattr(strategy_watchdog.time, "monotonic", lambda: clock["now"])
    strategy_watchdog._NEXT_RUNTIME_PROBE_AT.clear()

    assert len(asyncio.run(strategy_watchdog._collect_strategy_states())) == 1
    clock["now"] = 299.0
    assert asyncio.run(strategy_watchdog._collect_strategy_states()) == []
    clock["now"] = 300.0
    assert len(asyncio.run(strategy_watchdog._collect_strategy_states())) == 1
    assert requested_urls == [
        "http://strategy/strategies",
        "http://strategy/strategies/3/runtime",
        "http://strategy/strategies",
        "http://strategy/strategies",
        "http://strategy/strategies/3/runtime",
    ]


def test_run_once_uses_dynamic_bar_threshold(monkeypatch) -> None:
    now = strategy_watchdog._utc_now()
    strategy_state = strategy_watchdog.StrategyStreamState(
        identifier="1",
        name="Momentum5m",
        last_bar_at=now - timedelta(seconds=180),
        bar_interval_seconds=300,
    )
    persisted_state: dict[str, object] = {}
    refresh_calls = {"count": 0}

    async def _fake_collect() -> list[strategy_watchdog.StrategyStreamState]:
        return [strategy_state]

    async def _fake_refresh(*, strategies, kinds):  # type: ignore[no-untyped-def]
        refresh_calls["count"] += 1
        return {state.name: True for state in strategies}

    monkeypatch.setattr(strategy_watchdog, "_collect_strategy_states", _fake_collect)
    monkeypatch.setattr(strategy_watchdog, "_refresh_strategy_streams", _fake_refresh)
    monkeypatch.setattr(strategy_watchdog, "_load_state", lambda: dict(persisted_state))
    monkeypatch.setattr(
        strategy_watchdog,
        "_save_state",
        lambda payload: persisted_state.update(payload),
    )

    result = asyncio.run(
        strategy_watchdog.run_once(
            dom_threshold=120.0,
            bar_threshold=120.0,
            restart_mode="disabled",
            restart_command=None,
            max_failures=3,
            restart_cooldown=600.0,
            post_restart_grace=180.0,
        )
    )

    assert result == 0
    assert refresh_calls["count"] == 0


def test_run_once_skips_restart_during_cooldown(monkeypatch) -> None:
    now = strategy_watchdog._utc_now()
    strategy_state = strategy_watchdog.StrategyStreamState(
        identifier="1",
        name="Orb",
        last_bar_at=now - timedelta(seconds=500),
        bar_interval_seconds=60,
    )
    persisted_state: dict[str, object] = {
        "failures": 2,
        "last_restart_at": (now - timedelta(seconds=30)).isoformat(),
    }
    restart_calls = {"count": 0}

    async def _fake_collect() -> list[strategy_watchdog.StrategyStreamState]:
        return [strategy_state]

    async def _fake_refresh(*, strategies, kinds):  # type: ignore[no-untyped-def]
        return {state.name: False for state in strategies}

    async def _fake_restart(*, mode: str, restart_command: str | None) -> bool:
        restart_calls["count"] += 1
        return True

    monkeypatch.setattr(strategy_watchdog, "_collect_strategy_states", _fake_collect)
    monkeypatch.setattr(strategy_watchdog, "_refresh_strategy_streams", _fake_refresh)
    monkeypatch.setattr(strategy_watchdog, "_restart_strategy_service", _fake_restart)
    monkeypatch.setattr(strategy_watchdog, "_load_state", lambda: dict(persisted_state))
    monkeypatch.setattr(
        strategy_watchdog,
        "_save_state",
        lambda payload: persisted_state.update(payload),
    )

    result = asyncio.run(
        strategy_watchdog.run_once(
            dom_threshold=120.0,
            bar_threshold=120.0,
            restart_mode="auto",
            restart_command=None,
            max_failures=3,
            restart_cooldown=300.0,
            post_restart_grace=180.0,
        )
    )

    assert result == 1
    assert restart_calls["count"] == 0
    assert persisted_state["failures"] == 3


def test_run_once_clears_failures_after_successful_resync(monkeypatch) -> None:
    now = strategy_watchdog._utc_now()
    strategy_state = strategy_watchdog.StrategyStreamState(
        identifier="1",
        name="Orb",
        last_bar_at=now - timedelta(seconds=500),
        bar_interval_seconds=60,
    )
    persisted_state: dict[str, object] = {
        "failures": 2,
    }
    restart_calls = {"count": 0}

    async def _fake_collect() -> list[strategy_watchdog.StrategyStreamState]:
        return [strategy_state]

    async def _fake_refresh(*, strategies, kinds):  # type: ignore[no-untyped-def]
        return {state.name: True for state in strategies}

    async def _fake_restart(*, mode: str, restart_command: str | None) -> bool:
        restart_calls["count"] += 1
        return True

    monkeypatch.setattr(strategy_watchdog, "_collect_strategy_states", _fake_collect)
    monkeypatch.setattr(strategy_watchdog, "_refresh_strategy_streams", _fake_refresh)
    monkeypatch.setattr(strategy_watchdog, "_restart_strategy_service", _fake_restart)
    monkeypatch.setattr(strategy_watchdog, "_load_state", lambda: dict(persisted_state))
    monkeypatch.setattr(
        strategy_watchdog,
        "_save_state",
        lambda payload: persisted_state.update(payload),
    )

    result = asyncio.run(
        strategy_watchdog.run_once(
            dom_threshold=120.0,
            bar_threshold=120.0,
            restart_mode="auto",
            restart_command=None,
            max_failures=3,
            restart_cooldown=300.0,
            post_restart_grace=180.0,
        )
    )

    assert result == 1
    assert restart_calls["count"] == 0
    assert persisted_state["failures"] == 0
    assert persisted_state["last_failure_at"] is None


def test_restart_via_api_sends_auto_recovery_metadata(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def _fake_post_json(url: str, payload=None, *, timeout: float = 5.0) -> bool:  # type: ignore[no-untyped-def]
        captured["url"] = url
        captured["payload"] = payload
        captured["timeout"] = timeout
        return True

    monkeypatch.setattr(strategy_watchdog, "_post_json", _fake_post_json)
    monkeypatch.setattr(strategy_watchdog, "_strategy_api_base", lambda: "http://localhost:8000")

    result = asyncio.run(strategy_watchdog._restart_via_api())

    assert result is True
    assert captured["url"] == "http://localhost:8000/services/strategy/restart"
    assert captured["payload"] == {
        "reason": strategy_watchdog.RESTART_REQUEST_REASON,
        "source": strategy_watchdog.RESTART_REQUEST_SOURCE,
    }


def test_run_once_skips_checks_during_restart_grace(monkeypatch) -> None:
    persisted_state: dict[str, object] = {
        "failures": 2,
        "restart_grace_until": (
            strategy_watchdog._utc_now() + timedelta(seconds=120)
        ).isoformat(),
    }

    async def _unexpected_collect() -> list[strategy_watchdog.StrategyStreamState]:
        raise AssertionError("collect should not run while restart grace is active")

    monkeypatch.setattr(strategy_watchdog, "_collect_strategy_states", _unexpected_collect)
    monkeypatch.setattr(strategy_watchdog, "_load_state", lambda: dict(persisted_state))

    result = asyncio.run(
        strategy_watchdog.run_once(
            dom_threshold=120.0,
            bar_threshold=120.0,
            restart_mode="auto",
            restart_command=None,
            max_failures=3,
            restart_cooldown=300.0,
            post_restart_grace=180.0,
        )
    )

    assert result == 0


def test_run_once_resets_failures_when_no_runtime_states(monkeypatch) -> None:
    persisted_state: dict[str, object] = {
        "failures": 4,
        "last_failure_at": "2026-02-10T07:00:00+00:00",
        "next_resync_at": "2026-02-10T07:05:00+00:00",
    }

    async def _fake_collect() -> list[strategy_watchdog.StrategyStreamState]:
        return []

    monkeypatch.setattr(strategy_watchdog, "_collect_strategy_states", _fake_collect)
    monkeypatch.setattr(strategy_watchdog, "_load_state", lambda: dict(persisted_state))
    monkeypatch.setattr(
        strategy_watchdog,
        "_save_state",
        lambda payload: persisted_state.update(payload),
    )

    result = asyncio.run(
        strategy_watchdog.run_once(
            dom_threshold=120.0,
            bar_threshold=120.0,
            restart_mode="auto",
            restart_command=None,
            max_failures=3,
            restart_cooldown=300.0,
            post_restart_grace=180.0,
        )
    )

    assert result == 0
    assert persisted_state["failures"] == 0
    assert persisted_state["last_failure_at"] is None
    assert persisted_state["next_resync_at"] is None
