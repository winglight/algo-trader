from __future__ import annotations

from typing import Sequence

import pytest

from src.strategy_studio_service.research_repository import StudioResearchRepository


class _RecordingResearchRepository(StudioResearchRepository):
    def __init__(self) -> None:
        super().__init__(lambda: None)  # type: ignore[arg-type]
        self.statements: list[str] = []

    async def execute(
        self,
        sql: str,
        parameters: Sequence | None = None,
        *,
        commit: bool = True,
    ):
        self.statements.append(" ".join(sql.split()))
        return None


@pytest.mark.asyncio
async def test_ensure_schema_migrates_research_settings_scope_to_user_id() -> None:
    repository = _RecordingResearchRepository()

    await repository.ensure_schema()

    assert any(
        statement
        == "ALTER TABLE studio_research_settings ADD COLUMN IF NOT EXISTS user_id VARCHAR(191) NOT NULL DEFAULT 'guest'"
        for statement in repository.statements
    )
    assert any(
        statement == "DROP INDEX IF EXISTS uq_studio_research_settings_scope ON studio_research_settings"
        for statement in repository.statements
    )
    assert any(
        statement
        == "CREATE UNIQUE INDEX IF NOT EXISTS uq_studio_research_settings_scope ON studio_research_settings (tenant_id, user_id, settings_key)"
        for statement in repository.statements
    )
    assert any(
        statement
        == "ALTER TABLE studio_strategy_sources ADD COLUMN IF NOT EXISTS source_identity_key VARCHAR(255) NULL"
        for statement in repository.statements
    )
    assert any(
        statement
        == "CREATE UNIQUE INDEX uq_studio_strategy_sources_identity ON studio_strategy_sources (tenant_id, owner_user_id, source_type, source_identity_key)"
        for statement in repository.statements
    )
