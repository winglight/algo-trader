from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from ati_shared_sdk.common.env_shared import parse_env_file
from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings
from src.screeners.capabilities import project_screener_capability
from src.screeners.compiler import ScreenersCompiler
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
async def test_phase4_definition_catalog_and_preview_persistence() -> None:
    if os.environ.get("RUN_SCREENERS_DB_INTEGRATION") != "1":
        pytest.skip("RUN_SCREENERS_DB_INTEGRATION=1 is required")
    env = _integration_env()
    if not env.get("MARIADB_URL"):
        pytest.skip("MARIADB_URL is required")
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    repository = ScreenersRepository(engine.session_factory())
    screener_id = f"phase4-integration-{uuid4().hex}"
    override_key = f"phase4Field{uuid4().hex[:12]}"
    try:
        assert await repository.ping() is True
        active_version, catalog = await repository.active_catalog_items("ib")
        for identity in (
            ("discovery_source", "TOP_PERC_GAIN"),
            ("discovery_source", "HOT_BY_VOLUME"),
            ("native_field", "priceAbove"),
            ("native_field", "priceBelow"),
            ("native_field", "floatSharesBelow"),
        ):
            assert identity in catalog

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
            },
            catalog_versions={"active": active_version},
        )
        definition = build_small_cap_hod_preset(
            SmallCapHodPresetRequest(screenerId=screener_id),
            capability=capability,
            catalog_version=active_version,
        )
        plan = ScreenersCompiler().compile(
            definition,
            capability=capability,
            catalog_items=catalog,
            active_catalog_version=active_version,
        )
        created = await repository.create_definition(
            definition, actor="phase4-integration"
        )
        assert created["definition"]["revision"] == 1
        await repository.save_compiled_plan(
            screener_id, revision=1, plan=plan
        )
        assert (await repository.get_definition(screener_id))["compiledPlan"]

        run = await repository.create_preview_run(
            screener_id, revision=1, through_stage="DISCOVERY"
        )
        run_id = str(run["run_id"])
        await repository.begin_preview_run(run_id)
        now = datetime.now(timezone.utc)
        await repository.save_preview_stage(
            run_id,
            stage_key="DISCOVERY",
            logical_order=1,
            status="COMPLETED",
            input_count=2,
            output_count=1,
            input_payload={"combination": "ALL"},
            output_payload={
                "count": 1,
                "top10": [{"symbol": "TEST"}],
                "actionsDisabled": True,
            },
            error_payload=None,
            started_at=now,
            finished_at=now,
            symbols=[
                {
                    "symbolKey": "conid:1",
                    "status": "PASS",
                    "input": {"sources": 2},
                    "output": {"symbol": "TEST"},
                    "reasonCode": None,
                    "error": {},
                }
            ],
        )
        detail = await repository.preview_stage_symbols(
            run_id, "DISCOVERY", offset=0, limit=50
        )
        assert detail["total"] == 1
        assert detail["items"][0]["output"]["symbol"] == "TEST"
        await repository.finish_preview_run(
            run_id,
            status="COMPLETED",
            counts={"actionsDisabled": True, "stagesCompleted": 1},
        )
        assert (await repository.get_preview_run(run_id))["status"] == "COMPLETED"

        override = await repository.create_catalog_override(
            provider="ib",
            kind="native_field",
            item_key=override_key,
            name="Phase 4 integration field",
            description="Temporary integration override",
            compatibility={"nativeKind": "ib_scanner_field"},
            reason="Verify immutable override persistence",
            actor="phase4-integration",
        )
        assert override["key"] == override_key
        disabled = await repository.disable_catalog_override(
            provider="ib",
            kind="native_field",
            item_key=override_key,
            actor="phase4-integration",
        )
        assert disabled["enabled"] is False
    finally:
        async with engine.session_factory()() as session:
            await session.execute(
                "DELETE FROM screeners_catalog_overrides WHERE provider = ? AND kind = ? AND item_key LIKE ?",
                ("ib", "native_field", "phase4Field%"),
            )
            await session.execute(
                """
                DELETE run FROM screeners_runs run
                INNER JOIN screeners_definitions definition
                    ON definition.id = run.definition_id
                WHERE definition.screener_id LIKE ?
                """,
                ("phase4-integration-%",),
            )
            await session.execute(
                "DELETE FROM screeners_definitions WHERE screener_id LIKE ?",
                ("phase4-integration-%",),
            )
        await engine.dispose()
