from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

from src.common.env_shared import parse_env_file
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.strategy_studio_service.repository import (
    StrategyStudioPresetRepository,
    StrategyStudioPresetStore,
    StrategyStudioWorkspaceRepository,
    StrategyStudioWorkspaceStore,
)
from src.strategy_studio_service.research_repository import StudioResearchRepository
from src.strategy_studio_service.research_schemas import (
    StudioResearchActionRequest,
    StudioResearchGeneratePresetRequest,
    StudioResearchManualSourceRequest,
    StudioResearchSettings,
)
from src.strategy_studio_service.research_service import StudioResearchService
from src.strategy_studio_service.service import StrategyStudioService


def _integration_env() -> dict[str, str]:
    env = dict(os.environ)
    env_file = Path(".env")
    if env_file.exists():
        env.update(parse_env_file(env_file))
    dsn = env.get("MARIADB_URL")
    if not dsn:
        pytest.skip("MARIADB_URL is required for Strategy Studio research integration tests")
    parts = urlsplit(dsn)
    if parts.hostname in {"mariadb", "middle-mariadb-1"}:
        netloc = "127.0.0.1"
        if parts.username:
            netloc = parts.username
            if parts.password:
                netloc += f":{parts.password}"
            netloc += "@127.0.0.1"
        if parts.port:
            netloc += f":{parts.port}"
        env["MARIADB_URL"] = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return env


@pytest.mark.integration
@pytest.mark.asyncio
async def test_phase1_phase2_use_real_mariadb(tmp_path: Path) -> None:
    env = _integration_env()
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    try:
        research_repository = StudioResearchRepository(engine.session_factory())
        workspace_repository = StrategyStudioWorkspaceRepository(engine.session_factory())
        preset_repository = StrategyStudioPresetRepository(engine.session_factory())
        await research_repository.ensure_schema()
        await workspace_repository.ensure_schema()
        await preset_repository.ensure_schema()

        unique_title = "Phase 1/2 Integration Momentum Idea"
        preset_id = "research_phase_1_2_integration_momentum"
        cleanup_sql = [
            ("DELETE FROM studio_strategy_idea_actions WHERE source_id IN (SELECT source_id FROM studio_strategy_sources WHERE title = ?)", (unique_title,)),
            ("DELETE FROM studio_strategy_ai_evaluations WHERE source_id IN (SELECT source_id FROM studio_strategy_sources WHERE title = ?)", (unique_title,)),
            ("DELETE FROM studio_strategy_sources WHERE title = ?", (unique_title,)),
            ("DELETE FROM studio_preset WHERE preset_id = ?", (preset_id,)),
        ]
        for sql, params in cleanup_sql:
            await research_repository.execute(sql, params)

        workspace_store = StrategyStudioWorkspaceStore(tmp_path / "workspace.json", repository=workspace_repository)
        await workspace_store.initialize()
        preset_store = StrategyStudioPresetStore(tmp_path / "presets.json", repository=preset_repository)
        await preset_store.initialize()
        studio_service = StrategyStudioService(
            workspace_store=workspace_store,
            preset_store=preset_store,
            signal_channel="strategy_studio.trade_signals",
            stage_job_channel="strategy_studio.job",
            market_data_service_url=None,
        )
        research_service = StudioResearchService(research_repository, studio_service=studio_service)
        await research_service.save_settings(
            StudioResearchSettings(manualEntryAutoEvaluate=False),
            updated_by="integration-test",
        )

        source = await research_service.create_manual_source(
            StudioResearchManualSourceRequest(
                title=unique_title,
                description="Manual Strategy Idea created by the Phase 1/2 integration test.",
                symbolsMentioned=["MNQ"],
                timeframesMentioned=["5m"],
                tags=["integration", "phase1", "phase2"],
            )
        )
        assert source.processing_status == "collected"

        await research_service.apply_action(source.source_id, StudioResearchActionRequest(actionType="watch"))
        _, source_with_note = await research_service.apply_action(
            source.source_id,
            StudioResearchActionRequest(actionType="add_note", note="Real MariaDB note action"),
        )
        assert source_with_note.latest_action is not None
        assert source_with_note.latest_action["actionType"] == "add_note"

        response = await research_service.generate_preset(
            source.source_id,
            StudioResearchGeneratePresetRequest(
                presetId=preset_id,
                name="Phase 1/2 Integration Momentum Preset",
                category="research",
                conflictPolicy="overwrite",
            ),
        )
        assert response.issues == []
        assert response.preset.preset_id == preset_id
        assert response.preset.workflow.metadata["researchSourceId"] == source.source_id
        assert response.source.latest_action is not None
        assert response.source.latest_action["linkedPresetId"] == preset_id

        persisted = studio_service.get_preset(preset_id).preset
        assert persisted.workflow.metadata["researchSourceId"] == source.source_id
        assert persisted.workflow.runtime_specs.risk_spec["schemaVersion"] == "risk.v2"
        assert persisted.workflow.runtime_specs.ee_spec["schemaVersion"] == "ee.v2"
    finally:
        await engine.dispose()
