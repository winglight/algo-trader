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


class _FillRepository(StrategySpecRepository):
    def __init__(self) -> None:
        super().__init__(lambda: None)  # type: ignore[arg-type]
        self.queries: list[tuple[str, tuple[object, ...]]] = []

    async def _table_exists(self, table_name: str) -> bool:
        return table_name == "order_fills"

    async def fetch_all(self, statement, parameters=None):
        params = tuple(parameters or ())
        self.queries.append((str(statement), params))
        return [
            {
                "id": order_id,
                "order_id": order_id,
                "adapter_execution_id": f"fill:{order_id}",
                "fill_time": f"2026-08-02 00:00:{order_id % 60:02d}",
            }
            for order_id in reversed(params)
        ]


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


@pytest.mark.asyncio
async def test_fill_query_is_limited_to_normalized_scoped_order_ids() -> None:
    repository = _FillRepository()

    rows = await repository.list_fills_for_order_ids([3, 1, 3, 0, -1])

    assert repository.queries[0][1] == (1, 3)
    assert [row["order_id"] for row in rows] == [1, 3]
    assert "WHERE order_id IN (?, ?)" in repository.queries[0][0]
