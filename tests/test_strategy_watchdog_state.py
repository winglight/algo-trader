from __future__ import annotations

import json

import tools.strategy_watchdog as strategy_watchdog


def test_reset_persisted_failures_on_start(monkeypatch, tmp_path) -> None:
    state_path = tmp_path / "strategy_watchdog.state.json"
    state_path.write_text(
        json.dumps(
            {
                "failures": 3,
                "last_failure_at": "2026-02-05T06:00:00+00:00",
                "next_resync_at": "2026-02-05T06:05:00+00:00",
            }
        )
    )

    monkeypatch.setenv("WATCHDOG_STATE_PATH", str(state_path))
    monkeypatch.delenv("WATCHDOG_CARRY_FAILURES", raising=False)

    strategy_watchdog._reset_persisted_failures_on_start()

    payload = json.loads(state_path.read_text())
    assert payload["failures"] == 0
    assert payload["last_failure_at"] is None
    assert payload["next_resync_at"] is None


def test_reset_persisted_failures_can_be_disabled(monkeypatch, tmp_path) -> None:
    state_path = tmp_path / "strategy_watchdog.state.json"
    state_path.write_text(
        json.dumps(
            {
                "failures": 2,
                "last_failure_at": "2026-02-05T06:00:00+00:00",
                "next_resync_at": "2026-02-05T06:05:00+00:00",
            }
        )
    )

    monkeypatch.setenv("WATCHDOG_STATE_PATH", str(state_path))
    monkeypatch.setenv("WATCHDOG_CARRY_FAILURES", "1")

    strategy_watchdog._reset_persisted_failures_on_start()

    payload = json.loads(state_path.read_text())
    assert payload["failures"] == 2
    assert payload["last_failure_at"] == "2026-02-05T06:00:00+00:00"
    assert payload["next_resync_at"] == "2026-02-05T06:05:00+00:00"
