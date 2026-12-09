"""MariaDB persistence primitives for Screeners."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from functools import wraps
import hashlib
import json
from typing import Any
from uuid import uuid4

from ati_shared_sdk.database import BaseRepository

from .report_archive_repository import ReportScanArchiveRepositoryMixin
from .report_archive_schema import REPORT_ARCHIVE_SCHEMA_CHECK_SQL, ReportArchiveSchemaUnavailable
from .catalog import CatalogDocument
from .compiler import CompiledScreenerPlan, ScreenerDefinition


SCREENERS_SCHEMA_TABLES = frozenset(
    {
        "screeners_actions",
        "screeners_adapter_capability_snapshots",
        "screeners_candidates",
        "screeners_catalog_items",
        "screeners_catalog_overrides",
        "screeners_catalog_sync_runs",
        "screeners_catalog_versions",
        "screeners_definition_revisions",
        "screeners_definitions",
        "screeners_events",
        "screeners_run_stages",
        "screeners_runs",
        "screeners_symbol_field_cache",
        "screeners_symbol_display_cache",
        "screeners_runtime_state",
        "screeners_stage_symbol_results",
        "screeners_report_scan_days",
        "screeners_report_scan_revisions",
    }
)


def retention_source(method):
    """Announce domain writes only after their owned transactions complete."""
    @wraps(method)
    async def committed(self, *args, **kwargs):
        result = await method(self, *args, **kwargs)
        self.retention_changes.set()
        self._retention_changes = asyncio.Event()
        return result
    return committed


class ScreenersRepository(ReportScanArchiveRepositoryMixin, BaseRepository):
    """Queries only the schema provisioned by ``data/algo_trader.sql``."""

    @property
    def retention_changes(self):
        if not hasattr(self, '_retention_changes'):
            self._retention_changes = asyncio.Event()
        return self._retention_changes

    async def next_retention_deadline(self, days):
        row = await self.fetch_one("""
            SELECT MIN(source_at) AS earliest FROM (
                SELECT MIN(COALESCE(run.finished_at, run.started_at, run.created_at)) AS source_at
                FROM screeners_runs run
                WHERE EXISTS (SELECT 1 FROM screeners_run_stages stage WHERE stage.run_id=run.run_id AND stage.stage_key<>'RESULTS')
                UNION ALL SELECT MIN(last_seen_at) FROM screeners_candidates
                UNION ALL SELECT MIN(fetched_at) FROM screeners_symbol_display_cache
            ) AS retained
        """)
        value = row.get('earliest') if row else None
        if value is None:
            return None
        if not isinstance(value, datetime):
            value = datetime.fromisoformat(str(value))
        value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        # Existing retention predicates are strict '<', including SQL microseconds.
        return value + timedelta(days=days, microseconds=1)

    async def ping(self) -> bool:
        if await self.fetch_all(REPORT_ARCHIVE_SCHEMA_CHECK_SQL):
            raise ReportArchiveSchemaUnavailable("screeners_report_schema_unavailable")
        placeholders = ", ".join("?" for _ in SCREENERS_SCHEMA_TABLES)
        row = await self.fetch_one(
            f"""
            SELECT COUNT(*) AS table_count
            FROM information_schema.tables
            WHERE table_schema = DATABASE()
              AND table_name IN ({placeholders})
            """,  # noqa: S608 - placeholders bind the fixed table-name allowlist.
            tuple(sorted(SCREENERS_SCHEMA_TABLES)),
        )
        return bool(row and int(row.get("table_count") or 0) == len(SCREENERS_SCHEMA_TABLES))

    async def preview_field_cache(
        self, *, adapter_id: str, symbol_keys: list[str]
    ) -> dict[str, dict[str, Any]]:
        if not symbol_keys:
            return {}
        placeholders = ", ".join("?" for _ in symbol_keys)
        rows = await self.fetch_all(
            f"""
            SELECT symbol_key, symbol_label, contract_json, fields_json,
                   status, error_json, fetched_at, expires_at,
                   CASE WHEN expires_at > CURRENT_TIMESTAMP THEN 1 ELSE 0 END AS fresh
            FROM screeners_symbol_field_cache
            WHERE adapter_id = ? AND symbol_key IN ({placeholders})
            """,  # noqa: S608 - placeholder count is derived from bound values.
            (adapter_id, *symbol_keys),
        )
        return {
            str(row["symbol_key"]): {
                "symbol": str(row["symbol_label"]),
                "contract": _json_value(row.get("contract_json")) or {},
                "fields": _json_value(row.get("fields_json")) or {},
                "status": str(row.get("status") or "READY"),
                "error": _json_value(row.get("error_json")) or {},
                "fetchedAt": _iso_value(row.get("fetched_at")),
                "expiresAt": _iso_value(row.get("expires_at")),
                "fresh": bool(row.get("fresh")),
            }
            for row in rows
        }

    async def upsert_preview_field_cache(
        self,
        *,
        adapter_id: str,
        symbol_key: str,
        symbol: str,
        contract: dict[str, Any],
        fields: dict[str, Any],
        fetched_at: datetime,
        expires_at: datetime,
        status: str = "READY",
        error: dict[str, Any] | None = None,
    ) -> None:
        await self.execute(
            """
            INSERT INTO screeners_symbol_field_cache
                (adapter_id, symbol_key, symbol_label, contract_json, fields_json,
                 status, error_json, fetched_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                symbol_label = VALUES(symbol_label), contract_json = VALUES(contract_json),
                fields_json = VALUES(fields_json), status = VALUES(status),
                error_json = VALUES(error_json), fetched_at = VALUES(fetched_at),
                expires_at = VALUES(expires_at)
            """,
            (
                adapter_id,
                symbol_key,
                symbol,
                _canonical_json(contract),
                _canonical_json(fields),
                status,
                _canonical_json(error) if error else None,
                _utc_sql(fetched_at),
                _utc_sql(expires_at),
            ),
        )

    async def symbol_display_cache(
        self, *, adapter_id: str, symbol_keys: list[str]
    ) -> dict[str, dict[str, Any]]:
        if not symbol_keys:
            return {}
        placeholders = ", ".join("?" for _ in symbol_keys)
        rows = await self.fetch_all(
            f"""
            SELECT symbol_key, fields_json, fetched_at, expires_at,
                   CASE WHEN expires_at > CURRENT_TIMESTAMP THEN 1 ELSE 0 END AS fresh
            FROM screeners_symbol_display_cache
            WHERE adapter_id = ? AND symbol_key IN ({placeholders})
            """,  # noqa: S608 - placeholder count is derived from bound values.
            (adapter_id, *symbol_keys),
        )
        return {
            str(row["symbol_key"]): {
                "fields": _json_value(row.get("fields_json")) or {},
                "fetchedAt": _iso_value(row.get("fetched_at")),
                "expiresAt": _iso_value(row.get("expires_at")),
                "fresh": bool(row.get("fresh")),
            }
            for row in rows
        }

    @retention_source
    async def upsert_symbol_display_cache(
        self,
        *,
        adapter_id: str,
        symbol_key: str,
        symbol: str,
        fields: dict[str, Any],
        fetched_at: datetime,
        expires_at: datetime,
    ) -> None:
        await self.execute(
            """
            INSERT INTO screeners_symbol_display_cache
                (adapter_id, symbol_key, symbol_label, fields_json, fetched_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                symbol_label = VALUES(symbol_label), fields_json = VALUES(fields_json),
                fetched_at = VALUES(fetched_at), expires_at = VALUES(expires_at)
            """,
            (
                adapter_id,
                symbol_key,
                symbol,
                _canonical_json(fields),
                _utc_sql(fetched_at),
                _utc_sql(expires_at),
            ),
        )

    async def retention_plan(self, cutoff: datetime) -> dict[str, int]:
        cutoff_sql = _utc_sql(cutoff)
        symbols = await self.fetch_one(
            """
            SELECT COUNT(*) AS total
            FROM screeners_stage_symbol_results symbol_result
            INNER JOIN screeners_run_stages stage ON stage.id = symbol_result.stage_id
            INNER JOIN screeners_runs run ON run.run_id = stage.run_id
            WHERE stage.stage_key<>'RESULTS' AND COALESCE(run.finished_at, run.started_at, run.created_at) < ?
            """,
            (cutoff_sql,),
        )
        stages = await self.fetch_one(
            """
            SELECT COUNT(*) AS total
            FROM screeners_run_stages stage
            INNER JOIN screeners_runs run ON run.run_id = stage.run_id
            WHERE stage.stage_key<>'RESULTS' AND COALESCE(run.finished_at, run.started_at, run.created_at) < ?
            """,
            (cutoff_sql,),
        )
        candidates = await self.fetch_one(
            """
            SELECT COUNT(*) AS total
            FROM screeners_candidates
            WHERE last_seen_at < ?
            """,
            (cutoff_sql,),
        )
        display_cache = await self.fetch_one(
            """
            SELECT COUNT(*) AS total
            FROM screeners_symbol_display_cache
            WHERE fetched_at < ?
            """,
            (cutoff_sql,),
        )
        return {
            "stage_symbol_results": _count(symbols),
            "run_stages": _count(stages),
            "candidates": _count(candidates),
            "symbol_display_cache": _count(display_cache),
        }

    async def cleanup_retention(self, cutoff: datetime) -> dict[str, int]:
        plan = await self.retention_plan(cutoff)
        cutoff_sql = _utc_sql(cutoff)
        await self.execute(
            "DELETE FROM screeners_candidates WHERE last_seen_at < ?",
            (cutoff_sql,),
        )
        await self.execute(
            "DELETE FROM screeners_symbol_display_cache WHERE fetched_at < ?",
            (cutoff_sql,),
        )
        await self.execute(
            """
            DELETE symbol_result
            FROM screeners_stage_symbol_results symbol_result
            INNER JOIN screeners_run_stages stage ON stage.id = symbol_result.stage_id
            INNER JOIN screeners_runs run ON run.run_id = stage.run_id
            WHERE stage.stage_key<>'RESULTS' AND COALESCE(run.finished_at, run.started_at, run.created_at) < ?
            """,
            (cutoff_sql,),
        )
        await self.execute(
            """
            DELETE stage
            FROM screeners_run_stages stage
            INNER JOIN screeners_runs run ON run.run_id = stage.run_id
            WHERE stage.stage_key<>'RESULTS' AND COALESCE(run.finished_at, run.started_at, run.created_at) < ?
            """,
            (cutoff_sql,),
        )
        return plan

    async def active_catalog(self, provider: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT id, provider, version, source_hash, fetched_at,
                   last_checked_at, activated_at
            FROM screeners_catalog_versions
            WHERE provider = ? AND status = 'ACTIVE'
            ORDER BY activated_at DESC, id DESC
            LIMIT 1
            """,
            (provider,),
        )
        return dict(row) if row else None

    async def save_capability_snapshot(self, profile: dict[str, Any]) -> str:
        stable = dict(profile)
        stable.pop("probedAt", None)
        snapshot_id = f"capability-{_payload_hash(stable)[:32]}"
        adapter = profile.get("adapter")
        adapter_payload = adapter if isinstance(adapter, dict) else {}
        await self.execute(
            """
            INSERT IGNORE INTO screeners_adapter_capability_snapshots
                (capability_snapshot_id, adapter_id, provider, profile_id,
                 profile_json, status, probed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot_id,
                str(adapter_payload.get("id") or "unknown"),
                str(adapter_payload.get("provider") or "unknown"),
                str(profile.get("profileId") or "") or None,
                _canonical_json(profile),
                "SUPPORTED" if profile.get("supported") else "UNSUPPORTED",
                _utc_sql(datetime.now(timezone.utc)),
            ),
        )
        return snapshot_id

    async def active_catalog_counts(self, provider: str) -> dict[str, int]:
        rows = await self.fetch_all(
            """
            SELECT item.kind, COUNT(*) AS total
            FROM screeners_catalog_items item
            INNER JOIN screeners_catalog_versions version ON version.id = item.version_id
            WHERE version.provider = ? AND version.status = 'ACTIVE'
            GROUP BY item.kind
            """,
            (provider,),
        )
        return {str(row["kind"]): int(row.get("total") or 0) for row in rows}

    async def begin_catalog_sync(
        self,
        sync_run_id: str,
        *,
        provider: str,
        trigger_type: str,
        adapter_id: str | None,
        started_at: datetime,
    ) -> None:
        await self.execute(
            """
            INSERT INTO screeners_catalog_sync_runs
                (sync_run_id, provider, trigger_type, status, adapter_id,
                 started_at)
            VALUES (?, ?, ?, 'RUNNING', ?, ?)
            """,
            (
                sync_run_id,
                provider,
                trigger_type,
                adapter_id,
                _utc_sql(started_at),
            ),
        )

    async def finish_catalog_sync(
        self,
        sync_run_id: str,
        *,
        status: str,
        finished_at: datetime,
        catalog_version: str | None = None,
        source_hash: str | None = None,
        counts: dict[str, int] | None = None,
        error_code: str | None = None,
        error_detail: dict[str, Any] | None = None,
    ) -> None:
        if status not in {"SUCCEEDED", "FAILED"}:
            raise ValueError("screener_catalog_sync_status_invalid")
        await self.execute(
            """
            UPDATE screeners_catalog_sync_runs
            SET status = ?, catalog_version = ?, source_hash = ?, counts_json = ?,
                finished_at = ?, error_code = ?, error_detail_json = ?
            WHERE sync_run_id = ? AND status = 'RUNNING'
            """,
            (
                status,
                catalog_version,
                source_hash,
                _canonical_json(counts) if counts is not None else None,
                _utc_sql(finished_at),
                error_code,
                _canonical_json(error_detail) if error_detail else None,
                sync_run_id,
            ),
        )

    async def latest_catalog_sync(self, provider: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT sync_run_id, trigger_type, status, adapter_id,
                   catalog_version, source_hash, counts_json, started_at,
                   finished_at, error_code, error_detail_json
            FROM screeners_catalog_sync_runs
            WHERE provider = ?
            ORDER BY started_at DESC, id DESC
            LIMIT 1
            """,
            (provider,),
        )
        if row is None:
            return None
        payload = dict(row)
        payload["counts"] = _json_value(payload.pop("counts_json")) or {}
        payload["errorDetail"] = _json_value(payload.pop("error_detail_json")) or {}
        return payload

    async def catalog_overrides(self, provider: str) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT provider, kind, item_key, name, description,
                   compatibility_json, reason, enabled, unverified,
                   created_by, updated_by, created_at, updated_at
            FROM screeners_catalog_overrides
            WHERE provider = ?
            ORDER BY kind, item_key
            """,
            (provider,),
        )
        return [_catalog_override_payload(row) for row in rows]

    async def create_catalog_override(
        self,
        *,
        provider: str,
        kind: str,
        item_key: str,
        name: str,
        description: str | None,
        compatibility: dict[str, Any],
        reason: str,
        actor: str,
    ) -> dict[str, Any]:
        existing = await self.fetch_one(
            """
            SELECT id FROM screeners_catalog_overrides
            WHERE provider = ? AND kind = ? AND item_key = ?
            """,
            (provider, kind, item_key),
        )
        if existing is not None:
            raise RuntimeError("screener_catalog_override_exists")
        await self.execute(
            """
            INSERT INTO screeners_catalog_overrides
                (provider, kind, item_key, name, description,
                 compatibility_json, reason, enabled, unverified,
                 created_by, updated_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?)
            """,
            (
                provider,
                kind,
                item_key,
                name,
                description,
                _canonical_json(compatibility),
                reason,
                actor,
                actor,
            ),
        )
        return await self.catalog_override(provider, kind, item_key)

    async def catalog_override(self, provider: str, kind: str, item_key: str) -> dict[str, Any]:
        row = await self.fetch_one(
            """
            SELECT provider, kind, item_key, name, description,
                   compatibility_json, reason, enabled, unverified,
                   created_by, updated_by, created_at, updated_at
            FROM screeners_catalog_overrides
            WHERE provider = ? AND kind = ? AND item_key = ?
            """,
            (provider, kind, item_key),
        )
        if row is None:
            raise KeyError("screener_catalog_override_not_found")
        return _catalog_override_payload(row)

    async def update_catalog_override(
        self,
        *,
        provider: str,
        kind: str,
        item_key: str,
        name: str,
        description: str | None,
        compatibility: dict[str, Any],
        reason: str,
        enabled: bool,
        actor: str,
    ) -> dict[str, Any]:
        result = await self.execute(
            """
            UPDATE screeners_catalog_overrides
            SET name = ?, description = ?, compatibility_json = ?, reason = ?,
                enabled = ?, unverified = 1, updated_by = ?
            WHERE provider = ? AND kind = ? AND item_key = ?
            """,
            (
                name,
                description,
                _canonical_json(compatibility),
                reason,
                int(enabled),
                actor,
                provider,
                kind,
                item_key,
            ),
        )
        if int(result.rowcount or 0) != 1:
            raise KeyError("screener_catalog_override_not_found")
        return await self.catalog_override(provider, kind, item_key)

    async def disable_catalog_override(
        self,
        *,
        provider: str,
        kind: str,
        item_key: str,
        actor: str,
    ) -> dict[str, Any]:
        current = await self.catalog_override(provider, kind, item_key)
        return await self.update_catalog_override(
            provider=provider,
            kind=kind,
            item_key=item_key,
            name=str(current["name"]),
            description=current.get("description"),
            compatibility=dict(current.get("compatibility") or {}),
            reason=str(current["reason"]),
            enabled=False,
            actor=actor,
        )

    async def activate_catalog(
        self, document: CatalogDocument, *, fetched_at: datetime
    ) -> dict[str, Any]:
        fetched_sql = _utc_sql(fetched_at)
        version = f"{document.provider}:{document.source_sha256[:24]}"
        async with self.session_factory() as session:
            active_result = await session.execute(
                """
                SELECT id, version, source_hash
                FROM screeners_catalog_versions
                WHERE provider = ? AND status = 'ACTIVE'
                ORDER BY activated_at DESC, id DESC
                LIMIT 1
                FOR UPDATE
                """,
                (document.provider,),
            )
            active_row = active_result.mappings().first()
            if active_row and active_row.get("source_hash") == document.source_sha256:
                await session.execute(
                    """
                    UPDATE screeners_catalog_versions
                    SET last_checked_at = ?
                    WHERE id = ?
                    """,
                    (fetched_sql, int(active_row["id"])),
                )
                return {
                    "changed": False,
                    "version": str(active_row["version"]),
                    "item_count": len(document.items),
                }

            prior_result = await session.execute(
                """
                SELECT id, status, source_hash
                FROM screeners_catalog_versions
                WHERE provider = ? AND version = ?
                FOR UPDATE
                """,
                (document.provider, version),
            )
            prior = prior_result.mappings().first()
            if prior is not None:
                if prior["source_hash"] != document.source_sha256 or prior["status"] != "RETIRED":
                    raise RuntimeError("screener_catalog_version_conflict")
                # The prior version and its items were published in one transaction.
                version_id = int(prior["id"])
            else:
                insert = await session.execute(
                    """
                    INSERT INTO screeners_catalog_versions
                        (provider, version, status, source_hash, fetched_at,
                         last_checked_at, activated_at, error_json)
                    VALUES (?, ?, 'PENDING', ?, ?, ?, NULL, NULL)
                    """,
                    (
                        document.provider,
                        version,
                        document.source_sha256,
                        fetched_sql,
                        fetched_sql,
                    ),
                )
                version_id = int(insert.lastrowid or 0)
                if version_id <= 0:
                    raise RuntimeError("screener_catalog_version_insert_failed")
                for item in document.items:
                    compatibility = dict(item.compatibility)
                    await session.execute(
                        """
                        INSERT INTO screeners_catalog_items
                            (version_id, kind, item_key, name, description, value_type,
                             operators_json, enum_values_json, compatibility_json,
                             search_text, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            version_id,
                            item.kind,
                            item.key,
                            item.name,
                            item.description,
                            item.value_type,
                            _canonical_json(list(item.operators)),
                            _canonical_json(list(item.enum_values)),
                            _canonical_json(compatibility),
                            item.search_text,
                            fetched_sql,
                        ),
                    )
            await session.execute(
                """
                UPDATE screeners_catalog_versions
                SET status = 'RETIRED'
                WHERE provider = ? AND status = 'ACTIVE'
                """,
                (document.provider,),
            )
            await session.execute(
                """
                UPDATE screeners_catalog_versions
                SET status = 'ACTIVE', activated_at = ?, last_checked_at = ?
                WHERE id = ?
                """,
                (fetched_sql, fetched_sql, version_id),
            )
        return {
            "changed": True,
            "version": version,
            "item_count": len(document.items),
        }

    async def search_catalog_items(
        self,
        *,
        provider: str,
        query: str,
        kind: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        normalized = " ".join(query.strip().split())
        if len(normalized) < 3:
            raise ValueError("screener_catalog_search_min_length")
        if limit < 1 or limit > 50:
            raise ValueError("screener_catalog_search_limit_invalid")
        tokens = [
            "".join(character for character in token if character.isalnum() or character in "_-")
            for token in normalized.split()
        ]
        search = " ".join(f"+{token}*" for token in tokens if token)
        if not search:
            raise ValueError("screener_catalog_search_invalid")
        sql = """
            SELECT item.kind, item.item_key, item.name, item.description,
                   item.value_type, item.operators_json, item.enum_values_json,
                   item.compatibility_json, version.version
            FROM screeners_catalog_items item
            INNER JOIN screeners_catalog_versions version ON version.id = item.version_id
            WHERE version.provider = ? AND version.status = 'ACTIVE'
              AND MATCH(item.search_text) AGAINST (? IN BOOLEAN MODE)
        """
        parameters: list[Any] = [provider, search]
        if kind:
            sql += " AND item.kind = ?"
            parameters.append(kind)
        sql += " ORDER BY item.kind, item.item_key LIMIT ?"
        parameters.append(limit)
        rows = await self.fetch_all(sql, tuple(parameters))
        merged = {
            (str(item["kind"]), str(item["key"])): item
            for item in (_catalog_item_payload(row) for row in rows)
        }
        lowered = normalized.casefold()
        for override in await self.catalog_overrides(provider):
            if not override["enabled"] or (kind and override["kind"] != kind):
                continue
            haystack = " ".join(
                (
                    str(override["key"]),
                    str(override["name"]),
                    str(override.get("description") or ""),
                )
            ).casefold()
            if lowered not in haystack:
                continue
            identity = (str(override["kind"]), str(override["key"]))
            merged[identity] = _override_as_catalog_item(override)
        return [merged[key] for key in sorted(merged)][:limit]

    async def browse_catalog_items(
        self, *, provider: str, kind: str, limit: int = 1000
    ) -> list[dict[str, Any]]:
        if limit < 1 or limit > 1000:
            raise ValueError("screener_catalog_browse_limit_invalid")
        rows = await self.fetch_all(
            """
            SELECT item.kind, item.item_key, item.name, item.description,
                   item.value_type, item.operators_json, item.enum_values_json,
                   item.compatibility_json, version.version
            FROM screeners_catalog_items item
            INNER JOIN screeners_catalog_versions version ON version.id = item.version_id
            WHERE version.provider = ? AND version.status = 'ACTIVE'
              AND item.kind = ?
            ORDER BY item.name, item.item_key
            LIMIT ?
            """,
            (provider, kind, limit),
        )
        return [_catalog_item_payload(row) for row in rows]

    async def active_catalog_items(
        self, provider: str
    ) -> tuple[str, dict[tuple[str, str], dict[str, Any]]]:
        active = await self.active_catalog(provider)
        if active is None:
            raise RuntimeError("screener_catalog_unavailable")
        rows = await self.fetch_all(
            """
            SELECT item.kind, item.item_key, item.name, item.description,
                   item.value_type, item.operators_json, item.enum_values_json,
                   item.compatibility_json
            FROM screeners_catalog_items item
            INNER JOIN screeners_catalog_versions version ON version.id = item.version_id
            WHERE version.provider = ? AND version.status = 'ACTIVE'
            """,
            (provider,),
        )
        items = {
            (str(row["kind"]), str(row["item_key"])): _catalog_item_payload(row) for row in rows
        }
        for override in await self.catalog_overrides(provider):
            if not override["enabled"]:
                continue
            items[(str(override["kind"]), str(override["key"]))] = _override_as_catalog_item(
                override
            )
        return str(active["version"]), items

    async def create_definition(
        self, definition: ScreenerDefinition, *, actor: str
    ) -> dict[str, Any]:
        created_at = _utc_sql(datetime.now(timezone.utc))
        payload = definition.model_dump(mode="json")
        definition_hash = _payload_hash(payload)
        async with self.session_factory() as session:
            inserted = await session.execute(
                """
                INSERT INTO screeners_definitions
                    (screener_id, name, adapter_binding_json, enabled,
                     active_revision_id, status, created_by, created_at, updated_at)
                VALUES (?, ?, ?, 1, NULL, 'DRAFT', ?, ?, ?)
                """,
                (
                    definition.id,
                    definition.name,
                    _canonical_json(payload["adapterBinding"]),
                    actor,
                    created_at,
                    created_at,
                ),
            )
            definition_id = int(inserted.lastrowid or 0)
            revision = await session.execute(
                """
                INSERT INTO screeners_definition_revisions
                    (definition_id, revision, schema_version, definition_json,
                     compiled_plan_json, definition_hash, compiled_plan_hash,
                     created_by, created_at)
                VALUES (?, ?, ?, ?, NULL, ?, NULL, ?, ?)
                """,
                (
                    definition_id,
                    definition.revision,
                    definition.schemaVersion,
                    _canonical_json(payload),
                    definition_hash,
                    actor,
                    created_at,
                ),
            )
            revision_id = int(revision.lastrowid or 0)
            if definition_id <= 0 or revision_id <= 0:
                raise RuntimeError("screener_definition_insert_failed")
            await session.execute(
                """
                UPDATE screeners_definitions
                SET active_revision_id = ?
                WHERE id = ?
                """,
                (revision_id, definition_id),
            )
        return await self.get_definition(definition.id)

    async def definition_exists(self, screener_id: str) -> bool:
        row = await self.fetch_one(
            """
            SELECT 1 AS present
            FROM screeners_definitions
            WHERE screener_id = ? AND deleted_at IS NULL
            LIMIT 1
            """,
            (screener_id,),
        )
        return row is not None

    async def get_definition(self, screener_id: str) -> dict[str, Any]:
        row = await self.fetch_one(
            """
            SELECT definition.id AS definition_db_id, definition.screener_id,
                   definition.name, definition.status, definition.enabled,
                   definition.created_by, definition.created_at,
                   definition.updated_at, revision.id AS revision_id,
                   revision.revision, revision.definition_json,
                   revision.compiled_plan_json, revision.definition_hash,
                   revision.compiled_plan_hash
            FROM screeners_definitions definition
            INNER JOIN screeners_definition_revisions revision
                ON revision.id = definition.active_revision_id
            WHERE definition.screener_id = ? AND definition.deleted_at IS NULL
            """,
            (screener_id,),
        )
        if row is None:
            raise KeyError("screener_definition_not_found")
        return _definition_payload(row)

    async def list_definitions(self) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT definition.screener_id, definition.name, definition.status,
                   definition.enabled, definition.updated_at, revision.revision,
                   definition.adapter_binding_json, revision.definition_hash,
                   revision.compiled_plan_hash,
                   JSON_UNQUOTE(JSON_EXTRACT(revision.definition_json, '$.runtime.timezone'))
                       AS timezone
            FROM screeners_definitions definition
            INNER JOIN screeners_definition_revisions revision
                ON revision.id = definition.active_revision_id
            WHERE definition.deleted_at IS NULL
            ORDER BY definition.updated_at DESC, definition.screener_id
            """
        )
        payloads: list[dict[str, Any]] = []
        for row in rows:
            payload = dict(row)
            payload["adapterBinding"] = _json_value(payload.pop("adapter_binding_json"))
            payloads.append(payload)
        return payloads

    async def update_definition(
        self,
        definition: ScreenerDefinition,
        *,
        expected_revision: int,
        actor: str,
    ) -> dict[str, Any]:
        now = _utc_sql(datetime.now(timezone.utc))
        payload = definition.model_dump(mode="json")
        async with self.session_factory() as session:
            current_result = await session.execute(
                """
                SELECT definition.id, definition.adapter_binding_json,
                       revision.revision
                FROM screeners_definitions definition
                INNER JOIN screeners_definition_revisions revision
                    ON revision.id = definition.active_revision_id
                WHERE definition.screener_id = ? AND definition.deleted_at IS NULL
                FOR UPDATE
                """,
                (definition.id,),
            )
            current = current_result.mappings().first()
            if current is None:
                raise KeyError("screener_definition_not_found")
            if int(current["revision"]) != expected_revision:
                raise RuntimeError("screener_revision_conflict")
            next_revision = expected_revision + 1
            payload["revision"] = next_revision
            definition_hash = _payload_hash(payload)
            inserted = await session.execute(
                """
                INSERT INTO screeners_definition_revisions
                    (definition_id, revision, schema_version, definition_json,
                     compiled_plan_json, definition_hash, compiled_plan_hash,
                     created_by, created_at)
                VALUES (?, ?, ?, ?, NULL, ?, NULL, ?, ?)
                """,
                (
                    int(current["id"]),
                    next_revision,
                    definition.schemaVersion,
                    _canonical_json(payload),
                    definition_hash,
                    actor,
                    now,
                ),
            )
            revision_id = int(inserted.lastrowid or 0)
            await session.execute(
                """
                UPDATE screeners_definitions
                SET name = ?, active_revision_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (definition.name, revision_id, now, int(current["id"])),
            )
        return await self.get_definition(definition.id)

    async def save_compiled_plan(
        self,
        screener_id: str,
        *,
        revision: int,
        plan: CompiledScreenerPlan,
    ) -> None:
        plan_payload = plan.model_dump(mode="json")
        result = await self.execute(
            """
            UPDATE screeners_definition_revisions revision
            INNER JOIN screeners_definitions definition
                ON definition.id = revision.definition_id
            SET revision.compiled_plan_json = ?, revision.compiled_plan_hash = ?
            WHERE definition.screener_id = ? AND revision.revision = ?
              AND definition.active_revision_id = revision.id
            """,
            (
                _canonical_json(plan_payload),
                _payload_hash(plan_payload),
                screener_id,
                revision,
            ),
        )
        if int(result.rowcount or 0) != 1:
            raise RuntimeError("screener_revision_conflict")

    @retention_source
    async def create_preview_run(
        self,
        screener_id: str,
        *,
        revision: int,
        through_stage: str,
    ) -> dict[str, Any]:
        run_id = f"preview-{uuid4().hex}"
        now = _utc_sql(datetime.now(timezone.utc))
        counts = {
            "throughStage": through_stage,
            "actionsDisabled": True,
            "stagesCompleted": 0,
        }
        result = await self.execute(
            """
            INSERT INTO screeners_runs
                (run_id, definition_id, revision_id, mode, session_date,
                 status, counts_json, started_at, finished_at, created_at, updated_at)
            SELECT ?, definition.id, revision.id, 'PREVIEW', NULL,
                   'QUEUED', ?, NULL, NULL, ?, ?
            FROM screeners_definitions definition
            INNER JOIN screeners_definition_revisions revision
                ON revision.definition_id = definition.id
            WHERE definition.screener_id = ?
              AND definition.deleted_at IS NULL
              AND revision.revision = ?
              AND definition.active_revision_id = revision.id
            """,
            (
                run_id,
                _canonical_json(counts),
                now,
                now,
                screener_id,
                revision,
            ),
        )
        if int(result.rowcount or 0) != 1:
            raise RuntimeError("screener_revision_conflict")
        return await self.get_preview_run(run_id)

    async def get_preview_run(self, run_id: str) -> dict[str, Any]:
        row = await self.fetch_one(
            """
            SELECT run.run_id, definition.screener_id, revision.revision,
                   run.mode, run.status, run.counts_json, run.started_at,
                   run.finished_at, run.created_at, run.updated_at
            FROM screeners_runs run
            INNER JOIN screeners_definitions definition
                ON definition.id = run.definition_id
            INNER JOIN screeners_definition_revisions revision
                ON revision.id = run.revision_id
            WHERE run.run_id = ? AND run.mode = 'PREVIEW'
            """,
            (run_id,),
        )
        if row is None:
            raise KeyError("screener_preview_not_found")
        stages = await self.fetch_all(
            """
            SELECT stage_key, logical_order, status, input_count, output_count,
                   input_json, output_json, error_json, duration_ms,
                   started_at, finished_at
            FROM screeners_run_stages
            WHERE run_id = ?
            ORDER BY logical_order, id
            """,
            (run_id,),
        )
        payload = dict(row)
        payload["counts"] = _json_value(payload.pop("counts_json")) or {}
        payload["stages"] = [_preview_stage_payload(stage) for stage in stages]
        return payload

    @retention_source
    async def begin_preview_run(self, run_id: str) -> None:
        now = _utc_sql(datetime.now(timezone.utc))
        result = await self.execute(
            """
            UPDATE screeners_runs
            SET status = 'RUNNING', started_at = ?, updated_at = ?
            WHERE run_id = ? AND mode = 'PREVIEW' AND status = 'QUEUED'
            """,
            (now, now, run_id),
        )
        if int(result.rowcount or 0) != 1:
            raise RuntimeError("screener_preview_not_startable")

    @retention_source
    async def finish_preview_run(
        self,
        run_id: str,
        *,
        status: str,
        counts: dict[str, Any],
    ) -> None:
        if status not in {"COMPLETED", "FAILED", "CANCELLED"}:
            raise ValueError("screener_preview_terminal_status_invalid")
        now = _utc_sql(datetime.now(timezone.utc))
        await self.execute(
            """
            UPDATE screeners_runs
            SET status = ?, counts_json = ?, finished_at = ?, updated_at = ?
            WHERE run_id = ? AND mode = 'PREVIEW'
            """,
            (status, _canonical_json(counts), now, now, run_id),
        )

    async def request_preview_cancel(self, run_id: str) -> dict[str, Any]:
        now = _utc_sql(datetime.now(timezone.utc))
        result = await self.execute(
            """
            UPDATE screeners_runs
            SET status = 'CANCELLING', updated_at = ?
            WHERE run_id = ? AND mode = 'PREVIEW'
              AND status IN ('QUEUED', 'RUNNING')
            """,
            (now, run_id),
        )
        if int(result.rowcount or 0) == 0:
            current = await self.get_preview_run(run_id)
            if current["status"] not in {"CANCELLING", "CANCELLED"}:
                raise RuntimeError("screener_preview_not_cancellable")
        return await self.get_preview_run(run_id)

    async def preview_cancel_requested(self, run_id: str) -> bool:
        row = await self.fetch_one(
            "SELECT status FROM screeners_runs WHERE run_id = ? AND mode = 'PREVIEW'",
            (run_id,),
        )
        if row is None:
            raise KeyError("screener_preview_not_found")
        return str(row["status"]) == "CANCELLING"

    @retention_source
    async def save_preview_stage(
        self,
        run_id: str,
        *,
        stage_key: str,
        logical_order: int,
        status: str,
        input_count: int,
        output_count: int,
        input_payload: dict[str, Any],
        output_payload: dict[str, Any],
        error_payload: dict[str, Any] | None,
        started_at: datetime,
        finished_at: datetime,
        symbols: list[dict[str, Any]],
    ) -> None:
        duration_ms = max(0, int((finished_at - started_at).total_seconds() * 1000))
        async with self.session_factory() as session:
            await session.execute(
                """
                INSERT INTO screeners_run_stages
                    (run_id, stage_key, logical_order, status, input_count,
                     output_count, input_json, output_json, error_json,
                     duration_ms, started_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE
                    status = VALUES(status), input_count = VALUES(input_count),
                    output_count = VALUES(output_count), input_json = VALUES(input_json),
                    output_json = VALUES(output_json), error_json = VALUES(error_json),
                    duration_ms = VALUES(duration_ms), started_at = VALUES(started_at),
                    finished_at = VALUES(finished_at)
                """,
                (
                    run_id,
                    stage_key,
                    logical_order,
                    status,
                    input_count,
                    output_count,
                    _canonical_json(input_payload),
                    _canonical_json(output_payload),
                    _canonical_json(error_payload) if error_payload else None,
                    duration_ms,
                    _utc_sql(started_at),
                    _utc_sql(finished_at),
                ),
            )
            stage_result = await session.execute(
                """
                SELECT id FROM screeners_run_stages
                WHERE run_id = ? AND stage_key = ?
                """,
                (run_id, stage_key),
            )
            stage = stage_result.mappings().first()
            if stage is None:
                raise RuntimeError("screener_preview_stage_insert_failed")
            stage_id = int(stage["id"])
            await session.execute(
                "DELETE FROM screeners_stage_symbol_results WHERE stage_id = ?",
                (stage_id,),
            )
            for symbol in symbols:
                await session.execute(
                    """
                    INSERT INTO screeners_stage_symbol_results
                        (stage_id, symbol_key, status, input_json, output_json,
                         reason_code, error_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stage_id,
                        symbol["symbolKey"],
                        symbol["status"],
                        _canonical_json(symbol.get("input") or {}),
                        _canonical_json(symbol.get("output") or {}),
                        symbol.get("reasonCode"),
                        (_canonical_json(symbol["error"]) if symbol.get("error") else None),
                    ),
                )

    async def preview_stage_symbols(
        self,
        run_id: str,
        stage_key: str,
        *,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        if offset < 0 or limit < 1 or limit > 100:
            raise ValueError("screener_preview_page_invalid")
        stage = await self.fetch_one(
            """
            SELECT id FROM screeners_run_stages
            WHERE run_id = ? AND stage_key = ?
            """,
            (run_id, stage_key),
        )
        if stage is None:
            raise KeyError("screener_preview_stage_not_found")
        stage_id = int(stage["id"])
        total = await self.fetch_one(
            "SELECT COUNT(*) AS total FROM screeners_stage_symbol_results WHERE stage_id = ?",
            (stage_id,),
        )
        rows = await self.fetch_all(
            """
            SELECT symbol_key, status, input_json, output_json, reason_code, error_json
            FROM screeners_stage_symbol_results
            WHERE stage_id = ?
            ORDER BY symbol_key
            LIMIT ? OFFSET ?
            """,
            (stage_id, limit, offset),
        )
        return {
            "items": [_preview_symbol_payload(row) for row in rows],
            "offset": offset,
            "limit": limit,
            "total": _count(total),
        }

    @retention_source
    async def fail_interrupted_previews(self) -> int:
        now = _utc_sql(datetime.now(timezone.utc))
        result = await self.execute(
            """
            UPDATE screeners_runs
            SET status = 'FAILED', finished_at = ?, updated_at = ?,
                counts_json = JSON_SET(COALESCE(counts_json, JSON_OBJECT()),
                    '$.errorCode', 'screener_preview_service_restarted')
            WHERE mode = 'PREVIEW' AND status IN ('QUEUED', 'RUNNING', 'CANCELLING')
            """,
            (now, now),
        )
        return int(result.rowcount or 0)

    async def prepare_runtime(
        self,
        screener_id: str,
        *,
        revision: int,
        summary: dict[str, Any],
        max_active_definitions: int | None = None,
    ) -> dict[str, Any]:
        if max_active_definitions is not None and max_active_definitions < 1:
            raise ValueError("screener_runtime_active_limit_invalid")
        now = _utc_sql(datetime.now(timezone.utc))
        async with self.session_factory() as session:
            if max_active_definitions is not None:
                active_result = await session.execute(
                    """
                    SELECT COUNT(*) AS total
                    FROM screeners_runtime_state
                    WHERE state IN ('PREPARING', 'RUNNING', 'PAUSED',
                                    'DEGRADED', 'RECOVERING', 'ADAPTER_UNAVAILABLE')
                    FOR UPDATE
                    """
                )
                active_row = active_result.mappings().first()
                if int((active_row or {}).get("total") or 0) >= max_active_definitions:
                    raise RuntimeError("screener_runtime_active_limit_exceeded")
            selected = await session.execute(
                """
                SELECT definition.id AS definition_id, revision.id AS revision_id,
                       runtime.state
                FROM screeners_definitions definition
                INNER JOIN screeners_definition_revisions revision
                    ON revision.id = definition.active_revision_id
                LEFT JOIN screeners_runtime_state runtime
                    ON runtime.definition_id = definition.id
                WHERE definition.screener_id = ?
                  AND definition.deleted_at IS NULL
                  AND revision.revision = ?
                FOR UPDATE
                """,
                (screener_id, revision),
            )
            row = selected.mappings().first()
            if row is None:
                raise RuntimeError("screener_revision_conflict")
            current_state = str(row.get("state") or "STOPPED")
            if current_state in {
                "PREPARING",
                "RUNNING",
                "PAUSED",
                "DEGRADED",
                "RECOVERING",
                "ADAPTER_UNAVAILABLE",
            }:
                raise RuntimeError("screener_runtime_already_active")
            await session.execute(
                """
                INSERT INTO screeners_runtime_state
                    (definition_id, revision_id, session_date, state,
                     stream_handles_json, summary_json, heartbeat_at)
                VALUES (?, ?, NULL, 'PREPARING', JSON_OBJECT(), ?, ?)
                ON DUPLICATE KEY UPDATE
                    revision_id = VALUES(revision_id), session_date = NULL,
                    state = 'PREPARING', stream_handles_json = JSON_OBJECT(),
                    summary_json = VALUES(summary_json), heartbeat_at = VALUES(heartbeat_at)
                """,
                (
                    int(row["definition_id"]),
                    int(row["revision_id"]),
                    _canonical_json(summary),
                    now,
                ),
            )
            await session.execute(
                """
                UPDATE screeners_definitions
                SET enabled = 1, status = 'PREPARING', updated_at = ?
                WHERE id = ?
                """,
                (now, int(row["definition_id"])),
            )
        return await self.runtime_state(screener_id)

    async def runtime_state(self, screener_id: str) -> dict[str, Any]:
        row = await self.fetch_one(
            """
            SELECT definition.screener_id, definition.name, definition.enabled,
                   definition.status AS definition_status, revision.revision,
                   runtime.session_date, runtime.state,
                   runtime.stream_handles_json, runtime.summary_json,
                   runtime.heartbeat_at, runtime.created_at, runtime.updated_at
            FROM screeners_definitions definition
            INNER JOIN screeners_runtime_state runtime
                ON runtime.definition_id = definition.id
            INNER JOIN screeners_definition_revisions revision
                ON revision.id = runtime.revision_id
            WHERE definition.screener_id = ? AND definition.deleted_at IS NULL
            """,
            (screener_id,),
        )
        if row is None:
            raise KeyError("screener_runtime_not_found")
        return _runtime_state_payload(row)

    async def transition_runtime(
        self,
        screener_id: str,
        *,
        expected_states: frozenset[str],
        state: str,
        session_date: date | None,
        stream_handles: dict[str, Any],
        summary: dict[str, Any],
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        allowed_states = {
            "STOPPED",
            "PREPARING",
            "RUNNING",
            "PAUSED",
            "DEGRADED",
            "RECOVERING",
            "ERROR",
            "ADAPTER_UNAVAILABLE",
        }
        if state not in allowed_states or not expected_states <= allowed_states:
            raise ValueError("screener_runtime_state_invalid")
        if not expected_states:
            raise ValueError("screener_runtime_expected_state_required")
        placeholders = ", ".join("?" for _ in expected_states)
        now = _utc_sql(datetime.now(timezone.utc))
        ordered_expected = tuple(sorted(expected_states))
        async with self.session_factory() as session:
            updated = await session.execute(
                f"""
                UPDATE screeners_runtime_state runtime
                INNER JOIN screeners_definitions definition
                    ON definition.id = runtime.definition_id
                SET runtime.state = ?, runtime.session_date = ?,
                    runtime.stream_handles_json = ?, runtime.summary_json = ?,
                    runtime.heartbeat_at = ?
                WHERE definition.screener_id = ?
                  AND definition.deleted_at IS NULL
                  AND runtime.state IN ({placeholders})
                """,  # noqa: S608 - placeholders are generated from a fixed state allowlist.
                (
                    state,
                    session_date.isoformat() if session_date else None,
                    _canonical_json(stream_handles),
                    _canonical_json(summary),
                    now,
                    screener_id,
                    *ordered_expected,
                ),
            )
            if int(updated.rowcount or 0) != 1:
                raise RuntimeError("screener_runtime_state_conflict")
            definition_status = state
            definition_enabled = int(enabled) if enabled is not None else None
            await session.execute(
                """
                UPDATE screeners_definitions
                SET status = ?, enabled = COALESCE(?, enabled), updated_at = ?
                WHERE screener_id = ? AND deleted_at IS NULL
                """,
                (definition_status, definition_enabled, now, screener_id),
            )
        return await self.runtime_state(screener_id)

    @retention_source
    async def create_session_run(
        self,
        screener_id: str,
        *,
        revision: int,
        session_date: date,
    ) -> dict[str, Any]:
        run_id = f"session-{screener_id}-{revision}-{session_date.isoformat()}"
        now = _utc_sql(datetime.now(timezone.utc))
        await self.execute(
            """
            INSERT INTO screeners_runs
                (run_id, definition_id, revision_id, mode, session_date,
                 status, counts_json, started_at, created_at, updated_at)
            SELECT ?, definition.id, revision.id, 'SESSION', ?, 'RUNNING',
                   JSON_OBJECT(), ?, ?, ?
            FROM screeners_definitions definition
            INNER JOIN screeners_definition_revisions revision
                ON revision.definition_id = definition.id
            WHERE definition.screener_id = ?
              AND definition.deleted_at IS NULL
              AND revision.revision = ?
            ON DUPLICATE KEY UPDATE
                status = 'RUNNING', finished_at = NULL,
                started_at = COALESCE(started_at, VALUES(started_at)),
                updated_at = VALUES(updated_at)
            """,
            (
                run_id,
                session_date.isoformat(),
                now,
                now,
                now,
                screener_id,
                revision,
            ),
        )
        row = await self.fetch_one(
            """
            SELECT run_id, mode, session_date, status, counts_json,
                   started_at, finished_at
            FROM screeners_runs
            WHERE run_id = ?
            """,
            (run_id,),
        )
        if row is None:
            raise RuntimeError("screener_session_run_create_failed")
        payload = dict(row)
        payload["counts"] = _json_value(payload.pop("counts_json")) or {}
        return payload

    @retention_source
    async def finish_session_run(self, run_id: str, *, status: str, counts: dict[str, Any]) -> None:
        if status not in {"COMPLETED", "FAILED", "CANCELLED"}:
            raise ValueError("screener_session_run_status_invalid")
        now = _utc_sql(datetime.now(timezone.utc))
        await self.execute(
            """
            UPDATE screeners_runs
            SET status = ?, counts_json = ?, finished_at = ?, updated_at = ?
            WHERE run_id = ? AND mode = 'SESSION'
            """,
            (status, _canonical_json(counts), now, now, run_id),
        )

    @retention_source
    async def upsert_runtime_candidate(
        self,
        screener_id: str,
        *,
        run_id: str,
        symbol_key: str,
        symbol: str,
        lifecycle: str,
        fields: dict[str, Any],
        discovery: dict[str, Any],
        last_seen_at: datetime,
        expires_at: datetime | None,
    ) -> None:
        await self.execute(
            """
            INSERT INTO screeners_candidates
                (definition_id, run_id, symbol_key, symbol_label, lifecycle,
                 fields_json, discovery_json, last_seen_at, expires_at)
            SELECT definition.id, ?, ?, ?, ?, ?, ?, ?, ?
            FROM screeners_definitions definition
            WHERE definition.screener_id = ? AND definition.deleted_at IS NULL
            ON DUPLICATE KEY UPDATE
                run_id = VALUES(run_id), symbol_label = VALUES(symbol_label),
                lifecycle = VALUES(lifecycle), fields_json = VALUES(fields_json),
                discovery_json = VALUES(discovery_json),
                last_seen_at = VALUES(last_seen_at), expires_at = VALUES(expires_at)
            """,
            (
                run_id,
                symbol_key,
                symbol,
                lifecycle,
                _canonical_json(fields),
                _canonical_json(discovery),
                _utc_sql(last_seen_at),
                _utc_sql(expires_at) if expires_at else None,
                screener_id,
            ),
        )

    async def delete_runtime_candidate(self, screener_id: str, *, symbol_key: str) -> None:
        await self.execute(
            """
            DELETE candidate
            FROM screeners_candidates candidate
            INNER JOIN screeners_definitions definition
                ON definition.id = candidate.definition_id
            WHERE definition.screener_id = ? AND candidate.symbol_key = ?
            """,
            (screener_id, symbol_key),
        )

    async def create_screener_event(
        self,
        screener_id: str,
        *,
        run_id: str,
        event_id: str,
        symbol_key: str,
        event_type: str,
        payload: dict[str, Any],
        occurred_at: datetime,
    ) -> bool:
        result = await self.execute(
            """
            INSERT IGNORE INTO screeners_events
                (event_id, definition_id, run_id, symbol_key, event_type,
                 payload_json, occurred_at)
            SELECT ?, definition.id, ?, ?, ?, ?, ?
            FROM screeners_definitions definition
            WHERE definition.screener_id = ? AND definition.deleted_at IS NULL
            """,
            (
                event_id,
                run_id,
                symbol_key,
                event_type,
                _canonical_json(payload),
                _utc_sql(occurred_at),
                screener_id,
            ),
        )
        return int(result.rowcount or 0) == 1

    async def screener_event_context(self, event_id: str) -> dict[str, Any]:
        row = await self.fetch_one(
            """
            SELECT event.event_id, event.run_id, event.symbol_key,
                   event.event_type, event.payload_json, event.occurred_at,
                   definition.screener_id, revision.revision,
                   revision.definition_json
            FROM screeners_events event
            INNER JOIN screeners_definitions definition
                ON definition.id = event.definition_id
            INNER JOIN screeners_runs run ON run.run_id = event.run_id
            INNER JOIN screeners_definition_revisions revision
                ON revision.id = run.revision_id
            WHERE event.event_id = ?
            """,
            (event_id,),
        )
        if row is None:
            raise KeyError("screener_event_not_found")
        payload = dict(row)
        payload["payload"] = _json_value(payload.pop("payload_json")) or {}
        payload["definition"] = _json_value(payload.pop("definition_json")) or {}
        return payload

    async def ensure_screener_action(
        self,
        *,
        action_id: str,
        event_id: str,
        action_type: str,
        idempotency_key: str,
        target: dict[str, Any],
    ) -> dict[str, Any]:
        await self.execute(
            """
            INSERT IGNORE INTO screeners_actions
                (action_id, event_id, action_type, status, idempotency_key,
                 target_json)
            VALUES (?, ?, ?, 'PENDING', ?, ?)
            """,
            (
                action_id,
                event_id,
                action_type,
                idempotency_key,
                _canonical_json(target),
            ),
        )
        return await self.get_screener_action_by_idempotency(idempotency_key)

    async def get_screener_action_by_idempotency(self, idempotency_key: str) -> dict[str, Any]:
        row = await self.fetch_one(
            """
            SELECT action_id, event_id, action_type, status, idempotency_key,
                   target_json, result_json, error_json, created_at, updated_at
            FROM screeners_actions
            WHERE idempotency_key = ?
            """,
            (idempotency_key,),
        )
        if row is None:
            raise KeyError("screener_action_not_found")
        return _screener_action_payload(row)

    async def update_screener_action(
        self,
        action_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        expected_statuses: tuple[str, ...] | None = None,
    ) -> bool:
        predicate = ""
        parameters: list[Any] = [
            status,
            _canonical_json(result) if result is not None else None,
            _canonical_json(error) if error is not None else None,
            action_id,
        ]
        if expected_statuses:
            placeholders = ", ".join("?" for _ in expected_statuses)
            predicate = f" AND status IN ({placeholders})"
            parameters.extend(expected_statuses)
        changed = await self.execute(
            f"""
            UPDATE screeners_actions
            SET status = ?, result_json = ?, error_json = ?
            WHERE action_id = ?{predicate}
            """,  # noqa: S608 - placeholders are generated from a tuple only.
            tuple(parameters),
        )
        return int(changed.rowcount or 0) == 1

    async def screener_event_actions(self, event_id: str) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT action_id, event_id, action_type, status, idempotency_key,
                   target_json, result_json, error_json, created_at, updated_at
            FROM screeners_actions
            WHERE event_id = ?
            ORDER BY id ASC
            """,
            (event_id,),
        )
        return [_screener_action_payload(row) for row in rows]

    async def recoverable_screener_actions(self) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT action_id, event_id, action_type, status, idempotency_key,
                   target_json, result_json, error_json, created_at, updated_at
            FROM screeners_actions
            WHERE status IN ('PENDING', 'RUNNING')
            ORDER BY id ASC
            """
        )
        return [_screener_action_payload(row) for row in rows]

    async def active_runtime_count(self) -> int:
        row = await self.fetch_one(
            """
            SELECT COUNT(*) AS total
            FROM screeners_runtime_state
            WHERE state IN ('PREPARING', 'RUNNING', 'PAUSED',
                            'DEGRADED', 'RECOVERING', 'ADAPTER_UNAVAILABLE')
            """
        )
        return _count(row)

    async def recoverable_runtimes(self) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT definition.screener_id, revision.revision, runtime.state,
                   runtime.session_date, runtime.summary_json,
                   runtime.stream_handles_json, runtime.heartbeat_at
            FROM screeners_runtime_state runtime
            INNER JOIN screeners_definitions definition
                ON definition.id = runtime.definition_id
            INNER JOIN screeners_definition_revisions revision
                ON revision.id = runtime.revision_id
            WHERE definition.enabled = 1
              AND definition.deleted_at IS NULL
              AND runtime.state IN ('PREPARING', 'RUNNING', 'PAUSED',
                                    'DEGRADED', 'RECOVERING', 'ERROR',
                                    'ADAPTER_UNAVAILABLE')
            ORDER BY definition.id
            """
        )
        return [_runtime_recovery_payload(row) for row in rows]

    @retention_source
    async def append_runtime_trace(
        self,
        run_id: str,
        *,
        stage_key: str,
        logical_order: int,
        symbol_key: str,
        status: str,
        input_payload: dict[str, Any],
        output_payload: dict[str, Any],
        reason_code: str | None = None,
        error_payload: dict[str, Any] | None = None,
        occurred_at: datetime,
    ) -> None:
        if not stage_key or logical_order < 1 or not symbol_key:
            raise ValueError("screener_runtime_trace_invalid")
        timestamp = _utc_sql(occurred_at)
        async with self.session_factory() as session:
            await session.execute(
                """
                INSERT INTO screeners_run_stages
                    (run_id, stage_key, logical_order, status, input_count,
                     output_count, input_json, output_json, error_json,
                     duration_ms, started_at, finished_at)
                VALUES (?, ?, ?, 'RUNNING', 0, 0, JSON_OBJECT(), JSON_OBJECT(),
                        NULL, NULL, ?, NULL)
                ON DUPLICATE KEY UPDATE logical_order = VALUES(logical_order)
                """,
                (run_id, stage_key, logical_order, timestamp),
            )
            stage_result = await session.execute(
                """
                SELECT id FROM screeners_run_stages
                WHERE run_id = ? AND stage_key = ?
                """,
                (run_id, stage_key),
            )
            stage = stage_result.mappings().first()
            if stage is None:
                raise RuntimeError("screener_runtime_trace_stage_unavailable")
            await session.execute(
                """
                INSERT INTO screeners_stage_symbol_results
                    (stage_id, symbol_key, status, input_json, output_json,
                     reason_code, error_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(stage["id"]),
                    symbol_key,
                    status,
                    _canonical_json(input_payload),
                    _canonical_json(output_payload),
                    reason_code,
                    _canonical_json(error_payload) if error_payload else None,
                    timestamp,
                ),
            )
            await session.execute(
                """
                UPDATE screeners_run_stages
                SET input_count = input_count + 1,
                    output_count = output_count + ?,
                    status = CASE WHEN ? = 'ERROR' THEN 'DEGRADED' ELSE status END,
                    output_json = ?, error_json = ?, finished_at = ?
                WHERE id = ?
                """,
                (
                    1 if status in {"PASS", "WATCHING", "EVENT"} else 0,
                    status,
                    _canonical_json(output_payload),
                    _canonical_json(error_payload) if error_payload else None,
                    timestamp,
                    int(stage["id"]),
                ),
            )
            # Candidate history is a report input even when the optional
            # whole-scan archive is unavailable. Wake its consumers only after
            # these RESULTS rows commit; notification failures must not turn a
            # successful append into a retry of the same trace.
            signals = getattr(self, "report_signals", None)
            if stage_key == "RESULTS" and signals is not None:
                session.after_commit(lambda: signals.notify("screeners.report.archive", "*"))

    async def runtime_candidates(
        self,
        screener_id: str,
        *,
        lifecycle: str | None,
        session_date: date | None,
        cycle_id: str | None,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        if offset < 0 or limit < 1 or limit > 100:
            raise ValueError("screener_runtime_page_invalid")
        candidate_projection = lifecycle == "CANDIDATE"
        lifecycle_clause = (
            " AND result.status IN ('PENDING_FIELDS', 'PENDING', 'PARTIAL_DATA', 'WATCHING', 'ERROR')"
            " AND result.summary_visible = 'true'"
            if candidate_projection
            else " AND result.status = ?"
            if lifecycle
            else ""
        )
        selected_date = session_date
        if selected_date is None:
            latest_lifecycle_clause = (
                " AND result.status IN ('PENDING_FIELDS', 'PENDING', 'PARTIAL_DATA', 'WATCHING', 'ERROR')"
                " AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(result.input_json, '$.summaryVisible')), 'true') = 'true'"
                if candidate_projection
                else " AND result.status = ?"
                if lifecycle
                else ""
            )
            latest = await self.fetch_one(
                f"""
                SELECT MAX(run.session_date) AS session_date
                FROM screeners_stage_symbol_results result
                INNER JOIN screeners_run_stages stage ON stage.id = result.stage_id
                INNER JOIN screeners_runs run ON run.run_id = stage.run_id
                INNER JOIN screeners_definitions definition ON definition.id = run.definition_id
                WHERE definition.screener_id = ? AND run.mode = 'SESSION'
                  AND stage.stage_key = 'RESULTS'
                  {latest_lifecycle_clause}
                """,  # noqa: S608 - clause is selected from fixed strings above.
                (screener_id, *((lifecycle,) if lifecycle and not candidate_projection else ())),
            )
            raw_date = latest.get("session_date") if latest else None
            selected_date = (
                raw_date
                if isinstance(raw_date, date)
                else date.fromisoformat(str(raw_date)) if raw_date else None
            )
        if selected_date is None:
            return {
                "items": [],
                "offset": offset,
                "limit": limit,
                "total": 0,
                "candidateCount": 0,
                "cycleCount": 0,
                "hasMore": False,
                "sessionDate": None,
            }
        selected_date_value = selected_date.isoformat()
        scoped_results_sql = """
            SELECT result.id, stage.run_id, result.stage_id, result.symbol_key,
                   result.status, result.input_json, result.output_json,
                   result.reason_code, result.error_json, result.created_at,
                   JSON_UNQUOTE(JSON_EXTRACT(result.input_json, '$.cycleId')) AS cycle_id,
                   JSON_UNQUOTE(JSON_EXTRACT(result.input_json, '$.cycleAt')) AS cycle_at,
                   CAST(JSON_UNQUOTE(JSON_EXTRACT(result.input_json, '$.rank')) AS UNSIGNED)
                       AS cycle_rank,
                   COALESCE(
                       JSON_UNQUOTE(JSON_EXTRACT(result.input_json, '$.summaryVisible')),
                       'true'
                   ) AS summary_visible,
                   ROW_NUMBER() OVER (
                       PARTITION BY result.stage_id, result.symbol_key,
                           JSON_UNQUOTE(JSON_EXTRACT(result.input_json, '$.cycleId'))
                       ORDER BY result.id DESC
                   ) AS result_recency
            FROM screeners_stage_symbol_results result
            INNER JOIN screeners_run_stages stage ON stage.id = result.stage_id
            INNER JOIN screeners_runs run ON run.run_id = stage.run_id
            INNER JOIN screeners_definitions definition ON definition.id = run.definition_id
            WHERE definition.screener_id = ? AND run.mode = 'SESSION'
              AND stage.stage_key = 'RESULTS' AND run.session_date = ?
        """
        cycles = await self.fetch_all(
            f"""
            WITH scoped_results AS ({scoped_results_sql})
            SELECT result.cycle_id, MAX(result.cycle_at) AS cycle_at
            FROM scoped_results result
            WHERE result.result_recency = 1
            GROUP BY result.cycle_id
            ORDER BY cycle_at DESC
            """,  # noqa: S608 - fixed query fragment defined above.
            (screener_id, selected_date_value),
        )
        available_cycles = [row for row in cycles if row.get("cycle_id")]
        selected_index: int | None = None
        if cycle_id is not None:
            selected_index = next(
                (
                    index
                    for index, row in enumerate(available_cycles)
                    if str(row["cycle_id"]) == cycle_id
                ),
                -1,
            )
            if selected_index < 0:
                raise ValueError("screener_runtime_cycle_not_found")
        if not available_cycles:
            return {
                "items": [],
                "offset": offset,
                "limit": limit,
                "total": 0,
                "candidateCount": 0,
                "cycleCount": 0,
                "hasMore": False,
                "sessionDate": selected_date_value,
                "cycleId": None,
                "cycleAt": None,
            }
        selected_cycle = (
            available_cycles[selected_index] if selected_index is not None else None
        )
        selected_cycle_id = str(selected_cycle["cycle_id"]) if selected_cycle else None
        cycle_clause = (
            " AND result.cycle_id = ?"
            if selected_cycle_id
            else ""
        )
        result_total = await self.fetch_one(
            f"""
            WITH scoped_results AS ({scoped_results_sql})
            SELECT COUNT(*) AS total
            FROM scoped_results result
            WHERE result.result_recency = 1
              {cycle_clause}
              {lifecycle_clause}
            """,  # noqa: S608 - clauses are selected from fixed strings above.
            (
                screener_id,
                selected_date_value,
                *((selected_cycle_id,) if selected_cycle_id else ()),
                *((lifecycle,) if lifecycle and not candidate_projection else ()),
            ),
        )
        rows: list[dict[str, Any]] = []
        rows = await self.fetch_all(
            f"""
            WITH scoped_results AS ({scoped_results_sql})
            SELECT result.id, result.run_id, result.symbol_key, result.status,
                   result.input_json, result.output_json, result.reason_code,
                   result.error_json, result.created_at,
                   COUNT(*) OVER (PARTITION BY result.symbol_key) AS duplicate_count
            FROM scoped_results result
            WHERE result.result_recency = 1
              {cycle_clause}
              {lifecycle_clause}
            ORDER BY result.cycle_at DESC, result.cycle_rank,
                     result.symbol_key
            LIMIT ? OFFSET ?
            """,  # noqa: S608 - clauses are selected from fixed strings above.
            (
                screener_id,
                selected_date_value,
                *((selected_cycle_id,) if selected_cycle_id else ()),
                *((lifecycle,) if lifecycle and not candidate_projection else ()),
                limit,
                offset,
            ),
        )
        previous_cycle = (
            available_cycles[selected_index + 1]
            if selected_index is not None and selected_index + 1 < len(available_cycles)
            else None
        )
        next_cycle = (
            available_cycles[selected_index - 1]
            if selected_index is not None and selected_index > 0
            else None
        )
        candidate_count = _count(result_total)
        return {
            "items": [_runtime_result_payload(row) for row in rows],
            "offset": offset,
            "limit": limit,
            "total": candidate_count,
            "candidateCount": candidate_count,
            "cycleCount": len(available_cycles),
            "hasMore": offset + len(rows) < candidate_count,
            "sessionDate": selected_date_value,
            "cycleId": selected_cycle_id,
            "cycleAt": selected_cycle.get("cycle_at") if selected_cycle else None,
            "previousCycleId": (
                str(previous_cycle["cycle_id"]) if previous_cycle else None
            ),
            "previousCycleAt": previous_cycle.get("cycle_at") if previous_cycle else None,
            "nextCycleId": str(next_cycle["cycle_id"]) if next_cycle else None,
            "nextCycleAt": next_cycle.get("cycle_at") if next_cycle else None,
        }

    async def runtime_candidate_dates(
        self,
        screener_id: str,
        *,
        start_date: date,
        end_date: date,
    ) -> dict[str, Any]:
        rows = await self.fetch_all(
            """
            SELECT DISTINCT run.session_date
            FROM screeners_stage_symbol_results result
            INNER JOIN screeners_run_stages stage ON stage.id = result.stage_id
            INNER JOIN screeners_runs run ON run.run_id = stage.run_id
            INNER JOIN screeners_definitions definition ON definition.id = run.definition_id
            WHERE definition.screener_id = ? AND run.mode = 'SESSION'
              AND stage.stage_key = 'RESULTS'
              AND run.session_date >= ? AND run.session_date < ?
            ORDER BY run.session_date
            """,
            (screener_id, start_date.isoformat(), end_date.isoformat()),
        )
        latest = await self.fetch_one(
            """
            SELECT MAX(run.session_date) AS session_date
            FROM screeners_stage_symbol_results result
            INNER JOIN screeners_run_stages stage ON stage.id = result.stage_id
            INNER JOIN screeners_runs run ON run.run_id = stage.run_id
            INNER JOIN screeners_definitions definition ON definition.id = run.definition_id
            WHERE definition.screener_id = ? AND run.mode = 'SESSION'
              AND stage.stage_key = 'RESULTS'
            """,
            (screener_id,),
        )
        return {
            "dates": [
                value.isoformat() if isinstance(value, date) else str(value)
                for row in rows
                if (value := row.get("session_date")) is not None
            ],
            "latestDate": (
                latest["session_date"].isoformat()
                if latest and isinstance(latest.get("session_date"), date)
                else str(latest["session_date"])
                if latest and latest.get("session_date")
                else None
            ),
        }

    async def runtime_logs(
        self,
        screener_id: str,
        *,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        """Return runtime state, run lifecycle, and per-symbol execution trace."""
        if offset < 0 or limit < 1 or limit > 100:
            raise ValueError("screener_runtime_page_invalid")
        entries_sql = """
            SELECT CONCAT('state:', runtime.id) AS entry_id,
                   JSON_UNQUOTE(JSON_EXTRACT(runtime.summary_json, '$.runId')) AS run_id,
                   'RUNTIME_STATE' AS stage_key, 0 AS logical_order,
                   'runtime' AS symbol_key, runtime.state AS status,
                   JSON_OBJECT('sessionDate', runtime.session_date) AS input_json,
                   COALESCE(runtime.summary_json, JSON_OBJECT()) AS output_json,
                   JSON_UNQUOTE(JSON_EXTRACT(runtime.summary_json, '$.reason')) AS reason_code,
                   COALESCE(
                       JSON_EXTRACT(runtime.summary_json, '$.error'),
                       JSON_EXTRACT(runtime.summary_json, '$.lastCycleResult.error')
                   ) AS error_json,
                   COALESCE(runtime.heartbeat_at, runtime.updated_at, runtime.created_at) AS created_at
            FROM screeners_runtime_state runtime
            INNER JOIN screeners_definitions definition
                ON definition.id = runtime.definition_id
            WHERE definition.screener_id = ? AND definition.deleted_at IS NULL

            UNION ALL

            SELECT CONCAT('run:', run.id) AS entry_id, run.run_id,
                   'RUNTIME' AS stage_key, 0 AS logical_order,
                   'runtime' AS symbol_key, run.status,
                   JSON_OBJECT(
                       'mode', run.mode,
                       'sessionDate', CAST(run.session_date AS CHAR)
                   ) AS input_json,
                   COALESCE(run.counts_json, JSON_OBJECT()) AS output_json,
                   CASE run.status
                       WHEN 'FAILED' THEN 'screener_runtime_run_failed'
                       WHEN 'COMPLETED' THEN 'screener_runtime_run_completed'
                       WHEN 'CANCELLED' THEN 'screener_runtime_run_cancelled'
                       ELSE 'screener_runtime_run_started'
                   END AS reason_code,
                   COALESCE(
                       JSON_EXTRACT(run.counts_json, '$.error'),
                       JSON_EXTRACT(run.counts_json, '$.lastCycleResult.error')
                   ) AS error_json,
                   COALESCE(run.finished_at, run.started_at, run.created_at) AS created_at
            FROM screeners_runs run
            INNER JOIN screeners_definitions definition
                ON definition.id = run.definition_id
            WHERE definition.screener_id = ? AND definition.deleted_at IS NULL

            UNION ALL

            SELECT CONCAT('trace:', result.id) AS entry_id, stage.run_id,
                   stage.stage_key, stage.logical_order, result.symbol_key,
                   result.status, result.input_json, result.output_json,
                   result.reason_code, result.error_json, result.created_at
            FROM screeners_stage_symbol_results result
            INNER JOIN screeners_run_stages stage ON stage.id = result.stage_id
            INNER JOIN screeners_runs run ON run.run_id = stage.run_id
            INNER JOIN screeners_definitions definition ON definition.id = run.definition_id
            WHERE definition.screener_id = ? AND definition.deleted_at IS NULL
              AND stage.stage_key <> 'RESULTS'
        """
        total = await self.fetch_one(
            f"SELECT COUNT(*) AS total FROM ({entries_sql}) entries",  # noqa: S608
            (screener_id, screener_id, screener_id),
        )
        rows = await self.fetch_all(
            f"""
            SELECT * FROM ({entries_sql}) entries
            ORDER BY created_at DESC, entry_id DESC
            LIMIT ? OFFSET ?
            """,  # noqa: S608
            (screener_id, screener_id, screener_id, limit, offset),
        )
        return {
            "items": [_runtime_log_payload(row) for row in rows],
            "offset": offset,
            "limit": limit,
            "total": _count(total),
        }

    async def runtime_events(
        self,
        screener_id: str,
        *,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        if offset < 0 or limit < 1 or limit > 100:
            raise ValueError("screener_runtime_page_invalid")
        total = await self.fetch_one(
            """
            SELECT COUNT(*) AS total
            FROM screeners_events event
            INNER JOIN screeners_definitions definition
                ON definition.id = event.definition_id
            WHERE definition.screener_id = ?
            """,
            (screener_id,),
        )
        rows = await self.fetch_all(
            """
            SELECT event.event_id, event.run_id, event.symbol_key,
                   event.event_type, event.payload_json, event.occurred_at,
                   event.created_at
            FROM screeners_events event
            INNER JOIN screeners_definitions definition
                ON definition.id = event.definition_id
            WHERE definition.screener_id = ?
            ORDER BY event.occurred_at DESC, event.id DESC
            LIMIT ? OFFSET ?
            """,
            (screener_id, limit, offset),
        )
        return {
            "items": [_runtime_event_payload(row) for row in rows],
            "offset": offset,
            "limit": limit,
            "total": _count(total),
        }


def _count(row: Any) -> int:
    return int(row.get("total") or 0) if row else 0


def _utc_sql(value: datetime) -> str:
    normalized = (
        value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    )
    return normalized.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _iso_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        current = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return current.astimezone(timezone.utc).isoformat()
    return str(value)


def _catalog_item_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    payload["key"] = payload.pop("item_key")
    for key in ("operators_json", "enum_values_json", "compatibility_json"):
        raw = payload.pop(key, None)
        output_key = {
            "operators_json": "operators",
            "enum_values_json": "enumValues",
            "compatibility_json": "compatibility",
        }[key]
        if isinstance(raw, str):
            payload[output_key] = json.loads(raw)
        elif raw is None:
            payload[output_key] = [] if key != "compatibility_json" else {}
        else:
            payload[output_key] = raw
    return payload


def _catalog_override_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    payload["key"] = payload.pop("item_key")
    payload["compatibility"] = _json_value(payload.pop("compatibility_json")) or {}
    payload["enabled"] = bool(payload.get("enabled"))
    payload["unverified"] = bool(payload.get("unverified"))
    return payload


def _override_as_catalog_item(override: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": override["kind"],
        "key": override["key"],
        "name": override["name"],
        "description": override.get("description"),
        "value_type": None,
        "operators": [],
        "enumValues": [],
        "compatibility": {
            **dict(override.get("compatibility") or {}),
            "override": True,
            "unverified": bool(override.get("unverified", True)),
        },
    }


def _definition_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    payload["definition"] = _json_value(payload.pop("definition_json"))
    payload["compiledPlan"] = _json_value(payload.pop("compiled_plan_json"))
    return payload


def _preview_stage_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    for source, target in (
        ("input_json", "input"),
        ("output_json", "output"),
        ("error_json", "error"),
    ):
        payload[target] = _json_value(payload.pop(source)) or {}
    return payload


def _preview_symbol_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    for source, target in (
        ("input_json", "input"),
        ("output_json", "output"),
        ("error_json", "error"),
    ):
        payload[target] = _json_value(payload.pop(source)) or {}
    return payload


def _runtime_state_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    payload["streamHandles"] = _json_value(payload.pop("stream_handles_json")) or {}
    payload["summary"] = _json_value(payload.pop("summary_json")) or {}
    payload["enabled"] = bool(payload.get("enabled"))
    return payload


def _runtime_recovery_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    payload["streamHandles"] = _json_value(payload.pop("stream_handles_json")) or {}
    payload["summary"] = _json_value(payload.pop("summary_json")) or {}
    return payload


def _runtime_candidate_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    payload["symbol"] = payload.pop("symbol_label")
    payload["fields"] = _json_value(payload.pop("fields_json")) or {}
    payload["discovery"] = _json_value(payload.pop("discovery_json")) or {}
    error_payload = _json_value(payload.pop("candidate_error_json", None))
    error_stage = payload.pop("error_stage", None)
    error_reason_code = payload.pop("error_reason_code", None)
    payload["error"] = (
        {
            "stage": error_stage,
            "reasonCode": error_reason_code,
            "details": error_payload,
        }
        if error_stage or error_reason_code or error_payload
        else None
    )
    return payload


def _runtime_result_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    input_payload = _json_value(payload.pop("input_json")) or {}
    output_payload = _json_value(payload.pop("output_json")) or {}
    error_payload = _json_value(payload.pop("error_json"))
    payload.update(
        {
            "cycle_id": input_payload.get("cycleId"),
            "cycle_at": input_payload.get("cycleAt"),
            "rank": input_payload.get("rank"),
            "summary_visible": input_payload.get("summaryVisible", True),
            "symbol": output_payload.get("symbol") or payload["symbol_key"],
            "lifecycle": payload.pop("status"),
            "fields": output_payload.get("fields") or {},
            "supplemental_fields_ready": bool(output_payload.get("supplementalFieldsReady")),
            "duplicate_count": max(1, int(payload.get("duplicate_count") or 1)),
            "discovery": {"contract": output_payload.get("contract") or {}},
            "error": (
                {
                    "stage": "FIELDS",
                    "reasonCode": payload.get("reason_code"),
                    "details": error_payload,
                }
                if error_payload
                else None
            ),
            "updated_at": _iso_value(payload.get("created_at")),
        }
    )
    return payload


def _runtime_log_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    if "entry_id" in payload:
        payload["id"] = payload.pop("entry_id")
    payload["input"] = _json_value(payload.pop("input_json")) or {}
    payload["output"] = _json_value(payload.pop("output_json")) or {}
    payload["error"] = _json_value(payload.pop("error_json"))
    payload["created_at"] = _iso_value(payload.get("created_at"))
    return payload


def _runtime_event_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    payload["payload"] = _json_value(payload.pop("payload_json")) or {}
    return payload


def _screener_action_payload(row: Any) -> dict[str, Any]:
    payload = dict(row)
    payload["target"] = _json_value(payload.pop("target_json")) or {}
    payload["result"] = _json_value(payload.pop("result_json"))
    payload["error"] = _json_value(payload.pop("error_json"))
    return payload


def _json_value(value: object) -> Any:
    if isinstance(value, (dict, list)) or value is None:
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    return json.loads(str(value))


def _payload_hash(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


__all__ = ["SCREENERS_SCHEMA_TABLES", "ScreenersRepository"]
