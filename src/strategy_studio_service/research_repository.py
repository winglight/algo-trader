"""Database repository for Strategy Studio research automation."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any, Mapping

from src.database import BaseRepository

from .research_schemas import StudioResearchSettings

_SOURCE_TABLE = "studio_strategy_sources"
_EVALUATION_TABLE = "studio_strategy_ai_evaluations"
_ACTION_TABLE = "studio_strategy_idea_actions"
_SETTINGS_TABLE = "studio_research_settings"
_COLLECT_RUN_TABLE = "studio_research_collect_runs"
_BATCH_RUN_TABLE = "studio_research_batch_runs"


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _evaluation_float(evaluation: Mapping[str, Any], *keys: str) -> float:
    for key in keys:
        value = evaluation.get(key)
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Research evaluation field {key} must be numeric") from exc
    return 0.0


def _json_loads(value: Any, fallback: Any) -> Any:
    if value in (None, "", b""):
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return fallback


def _format_ts(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or UTC).isoformat()
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z") or re.search(r"[+-]\d{2}:?\d{2}$", text):
        return text
    return f"{text.replace(' ', 'T')}+00:00"


def _db_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace(" ", "T"))
            except ValueError:
                return None
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(UTC).replace(tzinfo=None)


class StudioResearchRepository(BaseRepository):
    async def ensure_schema(self) -> None:
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_SOURCE_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                source_id VARCHAR(191) NOT NULL,
                tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
                owner_user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
                source_type VARCHAR(64) NOT NULL,
                title VARCHAR(512) NOT NULL,
                url TEXT NULL,
                source_identity_key VARCHAR(255) NULL,
                author VARCHAR(255) NULL,
                published_at DATETIME NULL,
                collected_at DATETIME NOT NULL,
                raw_content_ref TEXT NULL,
                raw_content_hash VARCHAR(128) NULL,
                symbols_json LONGTEXT NULL,
                timeframes_json LONGTEXT NULL,
                has_code TINYINT(1) NOT NULL DEFAULT 0,
                public_code TINYINT(1) NOT NULL DEFAULT 0,
                rights_status VARCHAR(64) NOT NULL,
                processing_status VARCHAR(64) NOT NULL,
                duplicate_of_source_id VARCHAR(191) NULL,
                source_json LONGTEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_studio_strategy_sources_source_id UNIQUE KEY (source_id),
                KEY idx_studio_strategy_sources_status (processing_status),
                KEY idx_studio_strategy_sources_scope_owner (tenant_id, owner_user_id, processing_status),
                KEY idx_studio_strategy_sources_collected_at (collected_at),
                KEY idx_studio_strategy_sources_hash (raw_content_hash),
                CONSTRAINT uq_studio_strategy_sources_identity
                    UNIQUE KEY (tenant_id, owner_user_id, source_type, source_identity_key)
            )
            """
        )
        await self._run_schema_statements(
            (
                f"ALTER TABLE {_SOURCE_TABLE} ADD COLUMN IF NOT EXISTS owner_user_id VARCHAR(191) NOT NULL DEFAULT 'guest'",
                f"ALTER TABLE {_SOURCE_TABLE} ADD COLUMN IF NOT EXISTS source_identity_key VARCHAR(255) NULL",
                f"CREATE INDEX IF NOT EXISTS idx_studio_strategy_sources_scope_owner ON {_SOURCE_TABLE} (tenant_id, owner_user_id, processing_status)",
                f"CREATE UNIQUE INDEX uq_studio_strategy_sources_identity ON {_SOURCE_TABLE} (tenant_id, owner_user_id, source_type, source_identity_key)",
                f"ALTER TABLE {_COLLECT_RUN_TABLE} ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud'",
                f"ALTER TABLE {_COLLECT_RUN_TABLE} ADD COLUMN IF NOT EXISTS user_id VARCHAR(191) NOT NULL DEFAULT 'guest'",
                f"CREATE INDEX IF NOT EXISTS idx_studio_research_collect_runs_scope ON {_COLLECT_RUN_TABLE} (tenant_id, user_id)",
            )
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_EVALUATION_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                evaluation_id VARCHAR(191) NOT NULL,
                source_id VARCHAR(191) NOT NULL,
                llm_log_id VARCHAR(191) NULL,
                overall_score DOUBLE NOT NULL DEFAULT 0,
                research_value_score DOUBLE NOT NULL DEFAULT 0,
                clarity_score DOUBLE NOT NULL DEFAULT 0,
                implementability_score DOUBLE NOT NULL DEFAULT 0,
                risk_score DOUBLE NOT NULL DEFAULT 0,
                overfitting_risk_score DOUBLE NOT NULL DEFAULT 0,
                source_reliability_score DOUBLE NOT NULL DEFAULT 0,
                studio_compatibility_score DOUBLE NOT NULL DEFAULT 0,
                recommended_action VARCHAR(64) NOT NULL,
                evaluation_json LONGTEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_studio_strategy_ai_evaluations_eval_id UNIQUE KEY (evaluation_id),
                KEY idx_studio_strategy_ai_evaluations_source_id (source_id),
                KEY idx_studio_strategy_ai_evaluations_score (overall_score)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_ACTION_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                action_id VARCHAR(191) NOT NULL,
                source_id VARCHAR(191) NOT NULL,
                user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
                action_type VARCHAR(64) NOT NULL,
                note TEXT NULL,
                linked_workflow_id VARCHAR(191) NULL,
                linked_strategy_id VARCHAR(191) NULL,
                metadata_json LONGTEXT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_studio_strategy_idea_actions_action_id UNIQUE KEY (action_id),
                KEY idx_studio_strategy_idea_actions_source_id (source_id),
                KEY idx_studio_strategy_idea_actions_type (action_type)
            )
            """
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_SETTINGS_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
                user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
                settings_key VARCHAR(191) NOT NULL DEFAULT 'default',
                settings_json LONGTEXT NOT NULL,
                updated_by VARCHAR(191) NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_studio_research_settings_scope UNIQUE KEY (tenant_id, user_id, settings_key)
            )
            """
        )
        await self._run_schema_statements(
            (
                f"ALTER TABLE {_SETTINGS_TABLE} ADD COLUMN IF NOT EXISTS user_id VARCHAR(191) NOT NULL DEFAULT 'guest'",
                f"DROP INDEX IF EXISTS uq_studio_research_settings_scope ON {_SETTINGS_TABLE}",
                f"CREATE UNIQUE INDEX IF NOT EXISTS uq_studio_research_settings_scope ON {_SETTINGS_TABLE} (tenant_id, user_id, settings_key)",
            )
        )
        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_COLLECT_RUN_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
                user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
                status VARCHAR(64) NOT NULL,
                started_at DATETIME NOT NULL,
                finished_at DATETIME NULL,
                sources_requested_json LONGTEXT NOT NULL,
                total_found INT NOT NULL DEFAULT 0,
                total_created INT NOT NULL DEFAULT 0,
                total_duplicates INT NOT NULL DEFAULT 0,
                total_failed INT NOT NULL DEFAULT 0,
                run_json LONGTEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_studio_research_collect_runs_run_id UNIQUE KEY (run_id),
                KEY idx_studio_research_collect_runs_scope (tenant_id, user_id),
                KEY idx_studio_research_collect_runs_started_at (started_at),
                KEY idx_studio_research_collect_runs_status (status)
            )
            """
        )
        await self._run_schema_statements(
            (
                f"ALTER TABLE {_COLLECT_RUN_TABLE} ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud'",
                f"ALTER TABLE {_COLLECT_RUN_TABLE} ADD COLUMN IF NOT EXISTS user_id VARCHAR(191) NOT NULL DEFAULT 'guest'",
                f"CREATE INDEX IF NOT EXISTS idx_studio_research_collect_runs_scope ON {_COLLECT_RUN_TABLE} (tenant_id, user_id)",
            )
        )

        await self.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_BATCH_RUN_TABLE} (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                run_id VARCHAR(191) NOT NULL,
                tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
                user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
                status VARCHAR(64) NOT NULL,
                started_at DATETIME NOT NULL,
                finished_at DATETIME NULL,
                current_source_id VARCHAR(191) NULL,
                llm_paused_until DATETIME NULL,
                total_ideas INT NOT NULL DEFAULT 0,
                need_crawl INT NOT NULL DEFAULT 0,
                need_evaluate INT NOT NULL DEFAULT 0,
                need_workflow INT NOT NULL DEFAULT 0,
                workflow_rate_over4 INT NOT NULL DEFAULT 0,
                success_count INT NOT NULL DEFAULT 0,
                failed_count INT NOT NULL DEFAULT 0,
                run_json LONGTEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_studio_research_batch_runs_run_id UNIQUE KEY (run_id),
                KEY idx_studio_research_batch_runs_started_at (started_at),
                KEY idx_studio_research_batch_runs_status (status),
                KEY idx_studio_research_batch_runs_scope (tenant_id, user_id)
            )
            """
        )

    async def _run_schema_statements(self, statements: tuple[str, ...]) -> None:
        for statement in statements:
            try:
                await self.execute(statement)
            except Exception:
                # Older local MariaDB variants may not support IF NOT EXISTS for
                # indexes; the create-table path already covers new databases.
                pass

    async def load_settings(self, *, tenant_id: str, user_id: str, settings_key: str = "default") -> tuple[StudioResearchSettings, str | None]:
        row = await self.fetch_one(
            f"""
            SELECT settings_json, updated_at FROM {_SETTINGS_TABLE}
            WHERE tenant_id = ? AND user_id = ? AND settings_key = ?
            """,
            (tenant_id, user_id, settings_key),
        )
        if row is None:
            return StudioResearchSettings(), None
        payload = _json_loads(row.get("settings_json"), {})
        return StudioResearchSettings.model_validate(payload), _format_ts(row.get("updated_at"))

    async def save_settings(
        self,
        settings: StudioResearchSettings,
        *,
        tenant_id: str,
        user_id: str,
        settings_key: str = "default",
        updated_by: str | None = None,
    ) -> tuple[StudioResearchSettings, str | None]:
        await self.execute(
            f"""
            INSERT INTO {_SETTINGS_TABLE}
            (tenant_id, user_id, settings_key, settings_json, updated_by)
            VALUES (?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                settings_json = VALUES(settings_json),
                updated_by = VALUES(updated_by),
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                tenant_id,
                user_id,
                settings_key,
                settings.model_dump_json(by_alias=True),
                updated_by,
            ),
        )
        return await self.load_settings(tenant_id=tenant_id, user_id=user_id, settings_key=settings_key)

    async def create_source(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self.execute(
            f"""
            INSERT INTO {_SOURCE_TABLE}
            (source_id, tenant_id, owner_user_id, source_type, title, url, source_identity_key, author, published_at,
             collected_at, raw_content_ref, raw_content_hash, symbols_json, timeframes_json,
             has_code, public_code, rights_status, processing_status, duplicate_of_source_id, source_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["source_id"],
                payload.get("tenant_id") or "public-cloud",
                payload.get("owner_user_id") or payload.get("user_id") or "guest",
                payload["source_type"],
                payload["title"],
                payload.get("url"),
                payload.get("source_identity_key"),
                payload.get("author"),
                payload.get("published_at"),
                payload["collected_at"],
                payload.get("raw_content_ref"),
                payload.get("raw_content_hash"),
                _json_dumps(payload.get("symbols_mentioned") or []),
                _json_dumps(payload.get("timeframes_mentioned") or []),
                1 if payload.get("has_code") else 0,
                1 if payload.get("public_code") else 0,
                payload.get("rights_status") or "user_provided",
                payload.get("processing_status") or "collected",
                payload.get("duplicate_of_source_id"),
                _json_dumps(payload.get("source") or {}),
            ),
        )
        return await self.get_source(str(payload["source_id"]))  # type: ignore[return-value]

    async def get_source(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        filters = ["source_id = ?"]
        params: list[Any] = [source_id]
        if tenant_id:
            filters.append("tenant_id = ?")
            params.append(tenant_id)
        effective_owner_user_id = owner_user_id or user_id
        if effective_owner_user_id:
            filters.append("owner_user_id = ?")
            params.append(effective_owner_user_id)
        row = await self.fetch_one(
            f"SELECT * FROM {_SOURCE_TABLE} WHERE {' AND '.join(filters)}",
            params,
        )
        return self._hydrate_source(row) if row else None

    async def find_source_by_hash(
        self,
        content_hash: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        filters = ["raw_content_hash = ?"]
        params: list[Any] = [content_hash]
        if tenant_id:
            filters.append("tenant_id = ?")
            params.append(tenant_id)
        effective_owner_user_id = owner_user_id or user_id
        if effective_owner_user_id:
            filters.append("owner_user_id = ?")
            params.append(effective_owner_user_id)
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_SOURCE_TABLE}
            WHERE {' AND '.join(filters)}
            ORDER BY collected_at DESC LIMIT 1
            """,
            params,
        )
        return self._hydrate_source(row) if row else None

    async def find_source_by_url(
        self,
        url: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        filters = ["url = ?"]
        params: list[Any] = [url]
        if tenant_id:
            filters.append("tenant_id = ?")
            params.append(tenant_id)
        effective_owner_user_id = owner_user_id or user_id
        if effective_owner_user_id:
            filters.append("owner_user_id = ?")
            params.append(effective_owner_user_id)
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_SOURCE_TABLE}
            WHERE {' AND '.join(filters)}
            ORDER BY collected_at DESC, id DESC LIMIT 1
            """,
            params,
        )
        return self._hydrate_source(row) if row else None

    async def find_source_by_identity_key(
        self,
        *,
        source_type: str,
        source_identity_key: str,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        filters = ["source_type = ?", "source_identity_key = ?"]
        params: list[Any] = [source_type, source_identity_key]
        if tenant_id:
            filters.append("tenant_id = ?")
            params.append(tenant_id)
        effective_owner_user_id = owner_user_id or user_id
        if effective_owner_user_id:
            filters.append("owner_user_id = ?")
            params.append(effective_owner_user_id)
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_SOURCE_TABLE}
            WHERE {' AND '.join(filters)}
            ORDER BY collected_at DESC, id DESC LIMIT 1
            """,
            params,
        )
        return self._hydrate_source(row) if row else None

    async def delete_source(
        self,
        source_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> bool:
        existing = await self.get_source(
            source_id,
            tenant_id=tenant_id,
            user_id=user_id,
            owner_user_id=owner_user_id,
        )
        if existing is None:
            return False
        await self.execute(f"DELETE FROM {_ACTION_TABLE} WHERE source_id = ?", (source_id,))
        await self.execute(f"DELETE FROM {_EVALUATION_TABLE} WHERE source_id = ?", (source_id,))
        await self.execute(f"DELETE FROM {_SOURCE_TABLE} WHERE source_id = ?", (source_id,))
        return True

    async def list_sources(
        self,
        *,
        status: str | None = None,
        source_type: str | None = None,
        query: str | None = None,
        tenant_id: str | None = None,
        user_id: str | None = None,
        owner_user_id: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        filters: list[str] = []
        params: list[Any] = []
        if tenant_id:
            filters.append("tenant_id = ?")
            params.append(tenant_id)
        effective_owner_user_id = owner_user_id or user_id
        if effective_owner_user_id:
            filters.append("owner_user_id = ?")
            params.append(effective_owner_user_id)
        if status:
            filters.append("processing_status = ?")
            params.append(status)
        if source_type:
            filters.append("source_type = ?")
            params.append(source_type)
        if query:
            filters.append("(title LIKE ? OR author LIKE ?)")
            like = f"%{query}%"
            params.extend([like, like])
        where_sql = f"WHERE {' AND '.join(filters)}" if filters else ""
        count_row = await self.fetch_one(
            f"SELECT COUNT(*) AS total FROM {_SOURCE_TABLE} {where_sql}",
            params,
        )
        offset = max(page - 1, 0) * page_size
        rows = await self.fetch_all(
            f"""
            SELECT * FROM {_SOURCE_TABLE}
            {where_sql}
            ORDER BY updated_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, page_size, offset),
        )
        return [self._hydrate_source(row) for row in rows], int((count_row or {}).get("total") or 0)

    async def list_sources_for_batch(
        self,
        *,
        tenant_id: str,
        user_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        filters = ["tenant_id = ?"]
        params: list[Any] = [tenant_id]
        effective_owner_user_id = owner_user_id or user_id
        if effective_owner_user_id:
            filters.append("owner_user_id = ?")
            params.append(effective_owner_user_id)
        rows = await self.fetch_all(
            f"""
            SELECT * FROM {_SOURCE_TABLE}
            WHERE {' AND '.join(filters)}
            ORDER BY updated_at ASC, id ASC
            """,
            params,
        )
        sources = [self._hydrate_source(row) for row in rows]
        for source in sources:
            source_id = str(source.get("sourceId") or "")
            if not source_id:
                continue
            source["latestEvaluation"] = await self.latest_evaluation(source_id)
            source["latestAction"] = await self.latest_action(source_id)
        return sources

    async def migrate_guest_resources_to_admin(
        self,
        *,
        target_user_id: str,
        target_tenant_id: str,
    ) -> dict[str, int]:
        raise RuntimeError("guest research migration has been removed")

    async def save_evaluation(
        self,
        *,
        evaluation_id: str,
        source_id: str,
        evaluation: Mapping[str, Any],
        llm_log_id: str | None = None,
    ) -> dict[str, Any]:
        await self.execute(
            f"""
            INSERT INTO {_EVALUATION_TABLE}
            (evaluation_id, source_id, llm_log_id, overall_score, research_value_score,
             clarity_score, implementability_score, risk_score, overfitting_risk_score,
             source_reliability_score, studio_compatibility_score, recommended_action, evaluation_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evaluation_id,
                source_id,
                llm_log_id,
                _evaluation_float(evaluation, "overallScore", "overall_score"),
                _evaluation_float(evaluation, "researchValueScore", "research_value_score"),
                _evaluation_float(evaluation, "clarityScore", "clarity_score"),
                _evaluation_float(evaluation, "implementabilityScore", "implementability_score"),
                _evaluation_float(evaluation, "riskScore", "risk_score"),
                _evaluation_float(evaluation, "overfittingRiskScore", "overfitting_risk_score"),
                _evaluation_float(evaluation, "sourceReliabilityScore", "source_reliability_score"),
                _evaluation_float(evaluation, "studioCompatibilityScore", "studio_compatibility_score"),
                str(evaluation.get("recommendedAction") or "watch"),
                _json_dumps(evaluation),
            ),
        )
        await self.update_source_status(source_id, "evaluated")
        return await self.latest_evaluation(source_id) or {}

    async def latest_evaluation(self, source_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_EVALUATION_TABLE}
            WHERE source_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (source_id,),
        )
        if row is None:
            return None
        payload = _json_loads(row.get("evaluation_json"), {})
        if isinstance(payload, dict):
            payload.setdefault("evaluationId", row.get("evaluation_id"))
            payload.setdefault("llmLogId", row.get("llm_log_id"))
            payload.setdefault("createdAt", _format_ts(row.get("created_at")))
        return payload

    async def create_action(
        self,
        *,
        action_id: str,
        source_id: str,
        user_id: str,
        action_type: str,
        note: str | None,
        linked_workflow_id: str | None,
        linked_strategy_id: str | None,
        metadata: Mapping[str, Any],
    ) -> dict[str, Any]:
        await self.execute(
            f"""
            INSERT INTO {_ACTION_TABLE}
            (action_id, source_id, user_id, action_type, note, linked_workflow_id,
             linked_strategy_id, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                action_id,
                source_id,
                user_id,
                action_type,
                note,
                linked_workflow_id,
                linked_strategy_id,
                _json_dumps(metadata),
            ),
        )
        if action_type == "mark_duplicate":
            duplicate_of = metadata.get("duplicateOfSourceId") or metadata.get("duplicate_of_source_id")
            await self.mark_duplicate(source_id, str(duplicate_of or ""))
        elif action_type == "unwatch":
            await self.update_source_status(source_id, "collected")
        elif action_type in {"reject", "watch", "review"}:
            await self.update_source_status(source_id, f"user_{action_type}")
        return await self.latest_action(source_id) or {}

    async def latest_action(self, source_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_ACTION_TABLE}
            WHERE source_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            (source_id,),
        )
        if row is None:
            return None
        return {
            "actionId": row.get("action_id"),
            "sourceId": row.get("source_id"),
            "userId": row.get("user_id"),
            "actionType": row.get("action_type"),
            "note": row.get("note"),
            "linkedWorkflowId": row.get("linked_workflow_id"),
            "linkedStrategyId": row.get("linked_strategy_id"),
            "metadata": _json_loads(row.get("metadata_json"), {}),
            "createdAt": _format_ts(row.get("created_at")),
        }

    async def update_source_status(self, source_id: str, status: str) -> None:
        await self.execute(
            f"UPDATE {_SOURCE_TABLE} SET processing_status = ? WHERE source_id = ?",
            (status, source_id),
        )

    async def update_source_payload(
        self,
        source_id: str,
        *,
        title: str | None = None,
        raw_content_hash: str | None = None,
        has_code: bool | None = None,
        public_code: bool | None = None,
        source: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        await self.execute(
            f"""
            UPDATE {_SOURCE_TABLE}
            SET title = COALESCE(?, title),
                raw_content_hash = COALESCE(?, raw_content_hash),
                has_code = COALESCE(?, has_code),
                public_code = COALESCE(?, public_code),
                source_json = ?
            WHERE source_id = ?
            """,
            (
                title,
                raw_content_hash,
                None if has_code is None else int(has_code),
                None if public_code is None else int(public_code),
                _json_dumps(source),
                source_id,
            ),
        )
        return await self.get_source(source_id)

    async def mark_duplicate(self, source_id: str, duplicate_of_source_id: str) -> None:
        await self.execute(
            f"""
            UPDATE {_SOURCE_TABLE}
            SET processing_status = 'duplicate', duplicate_of_source_id = ?
            WHERE source_id = ?
            """,
            (duplicate_of_source_id or None, source_id),
        )

    async def save_collect_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        await self.execute(
            f"""
            INSERT INTO {_COLLECT_RUN_TABLE}
            (run_id, tenant_id, user_id, status, started_at, finished_at, sources_requested_json,
             total_found, total_created, total_duplicates, total_failed, run_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                status = VALUES(status),
                finished_at = VALUES(finished_at),
                sources_requested_json = VALUES(sources_requested_json),
                total_found = VALUES(total_found),
                total_created = VALUES(total_created),
                total_duplicates = VALUES(total_duplicates),
                total_failed = VALUES(total_failed),
                run_json = VALUES(run_json)
            """,
            (
                payload["runId"],
                payload.get("tenantId") or "public-cloud",
                payload.get("userId") or "guest",
                payload["status"],
                _db_ts(payload["startedAt"]),
                _db_ts(payload.get("finishedAt")),
                _json_dumps(payload.get("sourcesRequested") or []),
                int(payload.get("totalFound") or 0),
                int(payload.get("totalCreated") or 0),
                int(payload.get("totalDuplicates") or 0),
                int(payload.get("totalFailed") or 0),
                _json_dumps(payload),
            ),
        )
        return await self.get_collect_run(str(payload["runId"])) or dict(payload)

    async def get_collect_run(
        self,
        run_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        filters = ["run_id = ?"]
        params: list[Any] = [run_id]
        if tenant_id:
            filters.append("tenant_id = ?")
            params.append(tenant_id)
        if user_id:
            filters.append("user_id = ?")
            params.append(user_id)
        row = await self.fetch_one(
            f"SELECT * FROM {_COLLECT_RUN_TABLE} WHERE {' AND '.join(filters)}",
            params,
        )
        return self._hydrate_collect_run(row) if row else None

    async def list_collect_runs(
        self,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        filters: list[str] = []
        params: list[Any] = []
        if tenant_id:
            filters.append("tenant_id = ?")
            params.append(tenant_id)
        if user_id:
            filters.append("user_id = ?")
            params.append(user_id)
        where_sql = f"WHERE {' AND '.join(filters)}" if filters else ""
        count_row = await self.fetch_one(f"SELECT COUNT(*) AS total FROM {_COLLECT_RUN_TABLE} {where_sql}", params)
        offset = max(page - 1, 0) * page_size
        rows = await self.fetch_all(
            f"""
            SELECT * FROM {_COLLECT_RUN_TABLE}
            {where_sql}
            ORDER BY started_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, page_size, offset),
        )
        return [self._hydrate_collect_run(row) for row in rows], int((count_row or {}).get("total") or 0)

    async def list_run_history(
        self,
        *,
        tenant_id: str,
        user_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return task and batch runs in one database-sorted timeline."""
        filters = ["tenant_id = ?"]
        params: list[Any] = [tenant_id]
        if user_id:
            filters.append("user_id = ?")
            params.append(user_id)
        where_sql = f"WHERE {' AND '.join(filters)}"
        count_row = await self.fetch_one(
            f"""
            SELECT COUNT(*) AS total FROM (
                SELECT run_id FROM {_COLLECT_RUN_TABLE} {where_sql}
                UNION ALL
                SELECT run_id FROM {_BATCH_RUN_TABLE} {where_sql}
            ) AS research_runs
            """,
            (*params, *params),
        )
        offset = max(page - 1, 0) * page_size
        rows = await self.fetch_all(
            f"""
            SELECT * FROM (
                SELECT run_id, started_at, 'collect' AS run_kind
                FROM {_COLLECT_RUN_TABLE} {where_sql}
                UNION ALL
                SELECT run_id, started_at, 'batch' AS run_kind
                FROM {_BATCH_RUN_TABLE} {where_sql}
            ) AS research_runs
            ORDER BY started_at DESC, run_id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, *params, page_size, offset),
        )
        hydrated: list[dict[str, Any]] = []
        for row in rows:
            run_id = str(row.get("run_id") or "")
            if row.get("run_kind") == "batch":
                run = await self.get_batch_run(run_id)
            else:
                run = await self.get_collect_run(run_id)
            if run is not None:
                hydrated.append({"kind": row.get("run_kind"), "run": run})
        return hydrated, int((count_row or {}).get("total") or 0)

    async def save_batch_run(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        initial = payload.get("initial") if isinstance(payload.get("initial"), Mapping) else {}
        totals = payload.get("totals") if isinstance(payload.get("totals"), Mapping) else {}
        await self.execute(
            f"""
            INSERT INTO {_BATCH_RUN_TABLE}
            (run_id, tenant_id, user_id, status, started_at, finished_at,
             current_source_id, llm_paused_until, total_ideas, need_crawl, need_evaluate,
             need_workflow, workflow_rate_over4, success_count, failed_count, run_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                status = VALUES(status),
                finished_at = VALUES(finished_at),
                current_source_id = VALUES(current_source_id),
                llm_paused_until = VALUES(llm_paused_until),
                total_ideas = VALUES(total_ideas),
                need_crawl = VALUES(need_crawl),
                need_evaluate = VALUES(need_evaluate),
                need_workflow = VALUES(need_workflow),
                workflow_rate_over4 = VALUES(workflow_rate_over4),
                success_count = VALUES(success_count),
                failed_count = VALUES(failed_count),
                run_json = VALUES(run_json)
            """,
            (
                payload["runId"],
                payload.get("tenantId") or "public-cloud",
                payload.get("userId") or "guest",
                payload["status"],
                _db_ts(payload["startedAt"]),
                _db_ts(payload.get("finishedAt")),
                payload.get("currentSourceId"),
                _db_ts(payload.get("llmPausedUntil")),
                int(initial.get("totalIdeas") or 0),
                int(initial.get("needCrawl") or 0),
                int(initial.get("needEvaluate") or 0),
                int(initial.get("needWorkflow") or 0),
                int(totals.get("workflowRateOver4") or 0),
                int(totals.get("success") or 0),
                int(totals.get("failed") or 0),
                _json_dumps(payload),
            ),
        )
        return await self.get_batch_run(str(payload["runId"])) or dict(payload)

    async def get_batch_run(self, run_id: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            f"SELECT * FROM {_BATCH_RUN_TABLE} WHERE run_id = ?",
            (run_id,),
        )
        return self._hydrate_batch_run(row) if row else None

    async def latest_batch_run(
        self,
        *,
        tenant_id: str,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        filters = ["tenant_id = ?"]
        params: list[Any] = [tenant_id]
        if user_id:
            filters.append("user_id = ?")
            params.append(user_id)
        row = await self.fetch_one(
            f"""
            SELECT * FROM {_BATCH_RUN_TABLE}
            WHERE {' AND '.join(filters)}
            ORDER BY started_at DESC, id DESC
            LIMIT 1
            """,
            params,
        )
        return self._hydrate_batch_run(row) if row else None

    async def list_batch_runs(
        self,
        *,
        tenant_id: str,
        user_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        filters = ["tenant_id = ?"]
        params: list[Any] = [tenant_id]
        if user_id:
            filters.append("user_id = ?")
            params.append(user_id)
        where_sql = f"WHERE {' AND '.join(filters)}"
        count_row = await self.fetch_one(
            f"SELECT COUNT(*) AS total FROM {_BATCH_RUN_TABLE} {where_sql}",
            params,
        )
        offset = max(page - 1, 0) * page_size
        rows = await self.fetch_all(
            f"""
            SELECT * FROM {_BATCH_RUN_TABLE}
            {where_sql}
            ORDER BY started_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, page_size, offset),
        )
        return [self._hydrate_batch_run(row) for row in rows], int((count_row or {}).get("total") or 0)

    def _hydrate_batch_run(self, row: Mapping[str, Any]) -> dict[str, Any]:
        payload = _json_loads(row.get("run_json"), {})
        if not isinstance(payload, dict):
            payload = {}
        payload.setdefault("runId", row.get("run_id"))
        payload.setdefault("tenantId", row.get("tenant_id"))
        payload.setdefault("userId", row.get("user_id"))
        payload.setdefault("status", row.get("status"))
        payload["startedAt"] = _format_ts(payload.get("startedAt") or row.get("started_at"))
        payload["resumedAt"] = _format_ts(payload.get("resumedAt"))
        payload["finishedAt"] = _format_ts(payload.get("finishedAt") or row.get("finished_at"))
        payload.setdefault("currentSourceId", row.get("current_source_id"))
        payload.setdefault("currentSourceTitle", None)
        payload["llmPausedUntil"] = _format_ts(payload.get("llmPausedUntil") or row.get("llm_paused_until"))
        payload.setdefault(
            "initial",
            {
                "totalIdeas": int(row.get("total_ideas") or 0),
                "needCrawl": int(row.get("need_crawl") or 0),
                "needEvaluate": int(row.get("need_evaluate") or 0),
                "needWorkflow": int(row.get("need_workflow") or 0),
            },
        )
        payload.setdefault(
            "totals",
            {
                "success": int(row.get("success_count") or 0),
                "failed": int(row.get("failed_count") or 0),
                "workflowRateOver4": int(row.get("workflow_rate_over4") or 0),
            },
        )
        payload.setdefault("evaluationResults", [])
        payload.setdefault("errors", [])
        payload.setdefault("logs", [])
        return payload

    def _hydrate_collect_run(self, row: Mapping[str, Any]) -> dict[str, Any]:
        payload = _json_loads(row.get("run_json"), {})
        if not isinstance(payload, dict):
            payload = {}
        payload.setdefault("runId", row.get("run_id"))
        payload.setdefault("tenantId", row.get("tenant_id"))
        payload.setdefault("userId", row.get("user_id"))
        payload.setdefault("status", row.get("status"))
        payload["startedAt"] = _format_ts(payload.get("startedAt") or row.get("started_at"))
        payload["finishedAt"] = _format_ts(payload.get("finishedAt") or row.get("finished_at"))
        payload.setdefault("sourcesRequested", _json_loads(row.get("sources_requested_json"), []))
        payload.setdefault("totalFound", int(row.get("total_found") or 0))
        payload.setdefault("totalCreated", int(row.get("total_created") or 0))
        payload.setdefault("totalDuplicates", int(row.get("total_duplicates") or 0))
        payload.setdefault("totalFailed", int(row.get("total_failed") or 0))
        payload.setdefault("items", [])
        payload.setdefault("logs", [])
        return payload

    def _hydrate_source(self, row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "sourceId": row.get("source_id"),
            "tenantId": row.get("tenant_id"),
            "ownerUserId": row.get("owner_user_id") or "guest",
            "sourceType": row.get("source_type"),
            "title": row.get("title"),
            "url": row.get("url"),
            "author": row.get("author"),
            "publishedAt": _format_ts(row.get("published_at")),
            "collectedAt": _format_ts(row.get("collected_at")),
            "rawContentHash": row.get("raw_content_hash"),
            "symbolsMentioned": _json_loads(row.get("symbols_json"), []),
            "timeframesMentioned": _json_loads(row.get("timeframes_json"), []),
            "hasCode": bool(row.get("has_code")),
            "publicCode": bool(row.get("public_code")),
            "rightsStatus": row.get("rights_status"),
            "processingStatus": row.get("processing_status"),
            "duplicateOfSourceId": row.get("duplicate_of_source_id"),
            "source": _json_loads(row.get("source_json"), {}),
        }
