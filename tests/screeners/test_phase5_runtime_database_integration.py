from __future__ import annotations

import os
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from ati_shared_sdk.common.env_shared import parse_env_file
from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from src.screeners.capabilities import project_screener_capability
from src.screeners.presets import SmallCapHodPresetRequest, build_small_cap_hod_preset
from src.screeners.repository import ScreenersRepository


ROOT = Path(__file__).resolve().parents[2]


def _integration_env() -> dict[str, str]:
    values: dict[str, str] = {}
    for path in (ROOT / ".env", ROOT / "config/screeners_service.env"):
        if path.exists():
            values.update(parse_env_file(path))
    values.update(os.environ)
    return values


@pytest.mark.asyncio
async def test_phase5_runtime_state_candidate_and_event_persistence() -> None:
    if os.environ.get("RUN_SCREENERS_DB_INTEGRATION") != "1":
        pytest.skip("RUN_SCREENERS_DB_INTEGRATION=1 is required")
    env = _integration_env()
    if not env.get("MARIADB_URL"):
        pytest.skip("MARIADB_URL is required")
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    repository = ScreenersRepository(engine.session_factory())
    screener_id = f"phase5-integration-{uuid4().hex}"
    try:
        active_version, _catalog = await repository.active_catalog_items("ib")
        capability = project_screener_capability(
            {
                "adapter_id": "ibkr_paper",
                "display_name": "IBKR Paper Adapter",
                "adapter_version": "0.2.0",
                "environment": "PAPER",
                "capabilities": {
                    "supports_screener": True,
                    "supports_scanner": True,
                    "native": {
                        "screener": {"provider": "ib"},
                        "scanner": {
                            "supported": True,
                            "streaming": True,
                            "maxConcurrentSubscriptions": 10,
                            "maxRowsPerSnapshot": 50,
                        },
                    },
                },
            }
        )
        definition = build_small_cap_hod_preset(
            SmallCapHodPresetRequest(screenerId=screener_id),
            capability=capability,
            catalog_version=active_version,
        )
        await repository.create_definition(definition, actor="phase5-integration")

        prepared = await repository.prepare_runtime(
            screener_id,
            revision=1,
            summary={"armed": True, "candidateCount": 0},
            max_active_definitions=100,
        )
        assert prepared["state"] == "PREPARING"
        running = await repository.transition_runtime(
            screener_id,
            expected_states=frozenset({"PREPARING"}),
            state="RUNNING",
            session_date=date(2026, 8, 11),
            stream_handles={"discovery": ["stream-1", "stream-2"]},
            summary={"armed": True, "candidateCount": 1},
        )
        assert running["state"] == "RUNNING"
        run = await repository.create_session_run(
            screener_id, revision=1, session_date=date(2026, 8, 11)
        )
        run_id = str(run["run_id"])
        now = datetime.now(timezone.utc)
        await repository.upsert_runtime_candidate(
            screener_id,
            run_id=run_id,
            symbol_key="conid:1",
            symbol="TEST",
            lifecycle="WATCHING",
            fields={"price": 10, "relative_volume": 5},
            discovery={"gainers": 1, "volume": 2},
            last_seen_at=now,
            expires_at=None,
        )
        await repository.append_runtime_trace(
            run_id,
            stage_key="RESULTS",
            logical_order=3,
            symbol_key="conid:1",
            status="WATCHING",
            input_payload={
                "cycleId": f"{run_id}:cycle-1",
                "cycleAt": now.isoformat(),
                "rank": 1,
            },
            output_payload={
                "symbol": "TEST",
                "fields": {"price": 10, "relative_volume": 5},
                "contract": {"conId": 1},
                "supplementalFieldsReady": True,
            },
            reason_code=None,
            occurred_at=now,
        )
        candidate_page = await repository.runtime_candidates(
            screener_id,
            lifecycle="WATCHING",
            session_date=date(2026, 8, 11),
            cycle_id=None,
            offset=0,
            limit=10,
        )
        assert candidate_page["total"] == 1
        assert candidate_page["items"][0]["symbol"] == "TEST"
        assert candidate_page["items"][0]["fields"]["relative_volume"] == 5
        inserted_event_id = f"hod-{uuid4().hex}"
        inserted = await repository.create_screener_event(
            screener_id,
            run_id=run_id,
            event_id=inserted_event_id,
            symbol_key="conid:1",
            event_type="NEW_HIGH_OF_DAY",
            payload={"previousHigh": 9.9, "currentHigh": 10},
            occurred_at=now,
        )
        assert inserted is True
        duplicate = await repository.create_screener_event(
            screener_id,
            run_id=run_id,
            event_id=inserted_event_id,
            symbol_key="conid:1",
            event_type="NEW_HIGH_OF_DAY",
            payload={"previousHigh": 9.9, "currentHigh": 10},
            occurred_at=now,
        )
        assert duplicate is False
        event_page = await repository.runtime_events(screener_id, offset=0, limit=10)
        assert event_page["total"] == 1
        assert event_page["items"][0]["event_type"] == "NEW_HIGH_OF_DAY"
        assert await repository.active_runtime_count() >= 1
        recoverable = await repository.recoverable_runtimes()
        recovered_record = next(item for item in recoverable if item["screener_id"] == screener_id)
        assert recovered_record["state"] == "RUNNING"
        assert recovered_record["streamHandles"]["discovery"] == [
            "stream-1",
            "stream-2",
        ]
        limited_screener_id = f"phase5-integration-{uuid4().hex}"
        limited_definition = build_small_cap_hod_preset(
            SmallCapHodPresetRequest(screenerId=limited_screener_id),
            capability=capability,
            catalog_version=active_version,
        )
        await repository.create_definition(limited_definition, actor="phase5-integration")
        with pytest.raises(RuntimeError, match="screener_runtime_active_limit_exceeded"):
            await repository.prepare_runtime(
                limited_screener_id,
                revision=1,
                summary={"armed": True},
                max_active_definitions=1,
            )
        await repository.finish_session_run(run_id, status="COMPLETED", counts={"events": 1})
        stopped = await repository.transition_runtime(
            screener_id,
            expected_states=frozenset({"RUNNING"}),
            state="STOPPED",
            session_date=None,
            stream_handles={},
            summary={"armed": False, "candidateCount": 0},
            enabled=False,
        )
        assert stopped["state"] == "STOPPED"
        assert stopped["enabled"] is False
    finally:
        async with engine.session_factory()() as session:
            await session.execute(
                """
                DELETE run FROM screeners_runs run
                INNER JOIN screeners_definitions definition
                    ON definition.id = run.definition_id
                WHERE definition.screener_id LIKE ?
                """,
                ("phase5-integration-%",),
            )
            await session.execute(
                """
                DELETE runtime FROM screeners_runtime_state runtime
                INNER JOIN screeners_definitions definition
                    ON definition.id = runtime.definition_id
                WHERE definition.screener_id LIKE ?
                """,
                ("phase5-integration-%",),
            )
            await session.execute(
                "DELETE FROM screeners_definitions WHERE screener_id LIKE ?",
                ("phase5-integration-%",),
            )
        await engine.dispose()
