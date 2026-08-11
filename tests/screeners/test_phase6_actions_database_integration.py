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
async def test_phase6_event_action_idempotency_and_trace_persistence() -> None:
    if os.environ.get("RUN_SCREENERS_DB_INTEGRATION") != "1":
        pytest.skip("RUN_SCREENERS_DB_INTEGRATION=1 is required")
    env = _integration_env()
    if not env.get("MARIADB_URL"):
        pytest.skip("MARIADB_URL is required")
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    repository = ScreenersRepository(engine.session_factory())
    screener_id = f"phase6-integration-{uuid4().hex}"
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
                        "scanner": {"supported": True, "streaming": True},
                    },
                },
            }
        )
        definition = build_small_cap_hod_preset(
            SmallCapHodPresetRequest(screenerId=screener_id),
            capability=capability,
            catalog_version=active_version,
        )
        await repository.create_definition(definition, actor="phase6-integration")
        run = await repository.create_session_run(
            screener_id, revision=1, session_date=date(2026, 8, 11)
        )
        event_id = f"phase6-event-{uuid4().hex}"
        await repository.create_screener_event(
            screener_id,
            run_id=str(run["run_id"]),
            event_id=event_id,
            symbol_key="conid:101",
            event_type="NEW_HIGH_OF_DAY",
            payload={"eventId": event_id, "symbol": "TEST", "price": 10.5},
            occurred_at=datetime.now(timezone.utc),
        )
        idempotency_key = f"{event_id}:BROWSER_NOTIFICATION"
        first = await repository.ensure_screener_action(
            action_id=f"action-{uuid4().hex}",
            event_id=event_id,
            action_type="BROWSER_NOTIFICATION",
            idempotency_key=idempotency_key,
            target={"channel": "browser"},
        )
        second = await repository.ensure_screener_action(
            action_id=f"action-{uuid4().hex}",
            event_id=event_id,
            action_type="BROWSER_NOTIFICATION",
            idempotency_key=idempotency_key,
            target={"channel": "browser"},
        )
        assert first["action_id"] == second["action_id"]
        assert len(await repository.screener_event_actions(event_id)) == 1
        claimed = await repository.update_screener_action(
            first["action_id"], status="RUNNING", expected_statuses=("PENDING",)
        )
        assert claimed is True
        completed = await repository.update_screener_action(
            first["action_id"],
            status="SENT",
            result={"notificationId": "notification-1"},
            expected_statuses=("RUNNING",),
        )
        assert completed is True
        actions = await repository.screener_event_actions(event_id)
        assert actions[0]["status"] == "SENT"
        assert actions[0]["result"]["notificationId"] == "notification-1"
        context = await repository.screener_event_context(event_id)
        assert context["definition"]["id"] == screener_id
        assert context["revision"] == 1
    finally:
        async with engine.session_factory()() as session:
            await session.execute(
                """
                DELETE run FROM screeners_runs run
                INNER JOIN screeners_definitions definition
                    ON definition.id = run.definition_id
                WHERE definition.screener_id LIKE ?
                """,
                ("phase6-integration-%",),
            )
            await session.execute(
                "DELETE FROM screeners_definitions WHERE screener_id LIKE ?",
                ("phase6-integration-%",),
            )
        await engine.dispose()
