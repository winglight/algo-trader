from __future__ import annotations

import pytest

from src.strategy_spec_service.repository import StrategySpecRepository


class _RecordingRepository(StrategySpecRepository):
    def __init__(self) -> None:
        super().__init__(lambda: None)  # type: ignore[arg-type]
        self.calls: list[tuple[str, tuple[object, ...], bool]] = []

    async def execute(
        self,
        statement: str,
        parameters: tuple[object, ...] | list[object] | None = None,
        *,
        commit: bool = True,
    ):
        self.calls.append((statement, tuple(parameters or ()), commit))
        return None


@pytest.mark.asyncio
async def test_record_event_defaults_occurred_at_when_missing() -> None:
    repository = _RecordingRepository()

    await repository.record_event(
        package_id=1,
        version_id=2,
        deployment_id=3,
        event_scope="runtime",
        event_type="deployment",
        event_name="deployment.started",
        severity="info",
        payload={"ok": True},
    )

    _, params, _ = repository.calls[-1]
    assert isinstance(params[-1], str)
    assert params[-1]
    assert params[-1] != "None"


@pytest.mark.asyncio
async def test_record_event_normalizes_iso_occurred_at_to_utc_sql_timestamp() -> None:
    repository = _RecordingRepository()

    await repository.record_event(
        package_id=1,
        version_id=2,
        deployment_id=3,
        event_scope="runtime",
        event_type="deployment",
        event_name="deployment.started",
        severity="info",
        payload={"ok": True},
        occurred_at="2026-05-21T13:28:38.651498+00:00",
    )

    _, params, _ = repository.calls[-1]
    assert params[-1] == "2026-05-21 13:28:38"


@pytest.mark.asyncio
async def test_record_event_skips_heartbeat_events() -> None:
    repository = _RecordingRepository()

    await repository.record_event(
        package_id=1,
        version_id=2,
        deployment_id=3,
        event_scope="runtime",
        event_type="deployment",
        event_name="deployment.heartbeat",
        severity="info",
        payload={"ok": True},
    )

    assert repository.calls == []
