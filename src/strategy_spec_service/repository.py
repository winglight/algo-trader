"""Database-backed persistence for the Strategy Spec service."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping

from ati_shared_sdk.common.schemas import StrategyPackageBundle
from ati_shared_sdk.common.workflow_storage_encryption import (
    JsonStorageCodec,
    StaticWorkflowEncryptionSettingsProvider,
    UnconfiguredJsonStorageCodec,
    WorkflowEncryptionSettingsProvider,
)
from ati_shared_sdk.database import BaseRepository
from ati_shared_sdk.database.engine import AsyncSession

__all__ = ["StrategySpecRepository"]

_RUNTIME_EVENT_RETENTION_LIMIT = 5_000
_RUNTIME_EVENT_PRUNE_INTERVAL = 200
_DEPLOYMENT_FLAT = """
    NOT EXISTS (
        SELECT 1 FROM position_groups AS pg
        WHERE pg.deployment_id = strategy_deployments.id
          AND (pg.net_quantity <> 0 OR pg.status = 'pending')
    )
    AND NOT EXISTS (
        SELECT 1 FROM orders AS o
        WHERE (o.deployment_id = strategy_deployments.id
               OR o.metrics_owner_id = CONCAT('spec-deployment:', strategy_deployments.id)
               OR o.position_group_id IN (
                   SELECT pg.id FROM position_groups AS pg WHERE pg.deployment_id = strategy_deployments.id
               ))
          AND (LOWER(REPLACE(COALESCE(o.status, ''), ' ', '')) NOT IN (
                   'filled', 'cancelled', 'canceled', 'apicancelled', 'rejected', 'inactive', 'expired'
               )
               OR (LOWER(o.status) = 'filled' AND COALESCE(o.quantity_decimal, o.quantity, o.filled_quantity, 0) <= 0)
               OR (CASE WHEN LOWER(o.status) = 'filled'
                   THEN COALESCE(o.quantity_decimal, o.quantity, o.filled_quantity, 0)
                   ELSE COALESCE(o.filled_quantity, 0)
               END > COALESCE((
                   SELECT SUM(f.quantity) FROM order_fills AS f WHERE f.order_id = o.id
                   AND f.adapter_execution_id <> '' AND f.quantity > 0 AND f.price IS NOT NULL
               ), 0) + 0.000000000001)
               OR (o.filled_quantity > 0 AND NOT EXISTS (
                   SELECT 1 FROM position_groups AS pg
                   WHERE pg.id = o.position_group_id AND pg.deployment_id = strategy_deployments.id
               )))
    )
    AND NOT EXISTS (
        SELECT 1 FROM spec_runtime_events AS intent
        WHERE intent.deployment_id = strategy_deployments.id
          AND intent.trace_type = 'order_intent' AND intent.event_name = 'order.intent.submitted'
          AND NOT EXISTS (
              SELECT 1 FROM orders AS o
              WHERE o.intent_id = intent.trace_id AND o.deployment_id = intent.deployment_id
          )
          AND NOT EXISTS (
              SELECT 1 FROM spec_runtime_events AS outcome
              WHERE outcome.trace_type = intent.trace_type AND outcome.trace_id = intent.trace_id
                AND outcome.deployment_id = intent.deployment_id AND outcome.id > intent.id
                AND outcome.event_name IN ('order.submit_blocked', 'order.submit_skipped')
          )
    )
"""
_DEPLOYMENT_CUTOVER_FILTER = f"""
    AND status = ? AND ({_DEPLOYMENT_FLAT}) AND EXISTS (
        SELECT 1 FROM strategy_package_versions AS target WHERE target.id = ?
        AND target.package_id = strategy_deployments.package_id AND target.spec_hash = ?
    )
"""


class StrategySpecRepository(BaseRepository):
    """Persist imported strategy packages and versions."""

    def __init__(
        self,
        *args: Any,
        bundle_encryption_settings_provider: WorkflowEncryptionSettingsProvider | None = None,
        bundle_storage_codec: JsonStorageCodec | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        from .deployment_events import DeploymentChanges
        self.changes = DeploymentChanges()
        self.signals = None
        self._table_exists_cache: dict[str, bool] = {}
        self._column_cache: dict[str, set[str]] = {}
        self._bundle_encryption_settings_provider = (
            bundle_encryption_settings_provider or StaticWorkflowEncryptionSettingsProvider()
        )
        self._bundle_storage_codec = bundle_storage_codec or UnconfiguredJsonStorageCodec()

    def _deployment_changed(self, deployment_id):
        self.changes.notify("strategy_spec.deployment", str(deployment_id))
        if self.signals is not None:
            self.signals.notify("strategy_spec.deployment", str(deployment_id))

    async def _execute_change(self, sql, parameters=None, *, change_deployment_id=None):
        async with self.session_factory() as session:
            result = await session.execute(sql, tuple(parameters or ()))
            if change_deployment_id is not None and getattr(result, "rowcount", 0):
                session.after_commit(lambda: self._deployment_changed(change_deployment_id))
            await session.commit()
            return result

    async def _build_spec_order_filters(
        self,
        *,
        package_id: int | None = None,
        version_id: int | None = None,
        deployment_id: int | None = None,
        position_group_id: int | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        filled_only: bool = False,
    ) -> tuple[set[str], list[str], list[Any]]:
        available = await self._list_columns("orders")
        conditions: list[str] = []
        params: list[Any] = []
        if "is_deleted" in available:
            conditions.append("(is_deleted = 0 OR is_deleted IS NULL)")
        identity_conditions: list[str] = []
        identity_params: list[Any] = []
        direct_conditions: list[str] = []
        direct_params: list[Any] = []
        for column_name, json_key, value in (
            ("package_id", "package_id", package_id),
            ("package_version_id", "package_version_id", version_id),
            ("deployment_id", "deployment_id", deployment_id),
        ):
            if value is None:
                continue
            matches: list[str] = []
            local_params: list[Any] = []
            if column_name in available:
                matches.append(f"{column_name} = ?")
                local_params.append(value)
            if "raw_payload" in available:
                matches.append(f"JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.{json_key}')) = ?")
                local_params.append(str(value))
            if matches:
                direct_conditions.append(f"({' OR '.join(matches)})")
                direct_params.extend(local_params)
        if direct_conditions:
            identity_conditions.append(f"({' AND '.join(direct_conditions)})")
            identity_params.extend(direct_params)
            attribution_conditions, attribution_params = await self._build_spec_attribution_filters(
                available,
                package_id=package_id,
                deployment_id=deployment_id,
            )
            if attribution_conditions:
                identity_conditions.append(f"({' OR '.join(attribution_conditions)})")
                identity_params.extend(attribution_params)
            conditions.append(f"({' OR '.join(identity_conditions)})")
            params.extend(identity_params)
        if position_group_id is not None:
            matches = []
            local_params = []
            if "position_group_id" in available:
                matches.append("position_group_id = ?")
                local_params.append(position_group_id)
            if "raw_payload" in available:
                matches.append("JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.position_group_id')) = ?")
                local_params.append(str(position_group_id))
            if matches:
                conditions.append(f"({' OR '.join(matches)})")
                params.extend(local_params)
        order_time_expr = "COALESCE(executed_at, updated_at, created_at)"
        if start_time is not None:
            conditions.append(f"{order_time_expr} >= ?")
            params.append(start_time)
        if end_time is not None:
            conditions.append(f"{order_time_expr} <= ?")
            params.append(end_time)
        if filled_only:
            filled_matches: list[str] = []
            if "status" in available:
                filled_matches.append("LOWER(status) = 'filled'")
            if "filled_quantity" in available:
                filled_matches.append("COALESCE(filled_quantity, 0) > 0")
            if "raw_payload" in available:
                filled_matches.append("LOWER(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.status'))) = 'filled'")
                filled_matches.append(
                    "COALESCE(CAST(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.filled_quantity')) AS DECIMAL(20,8)), "
                    "CAST(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.filledQuantity')) AS DECIMAL(20,8)), 0) > 0"
                )
            if filled_matches:
                conditions.append(f"({' OR '.join(filled_matches)})")
        return available, conditions, params

    async def _build_spec_attribution_filters(
        self,
        available: set[str],
        *,
        package_id: int | None,
        deployment_id: int | None,
    ) -> tuple[list[str], list[Any]]:
        if "entry_strategy_ids" not in available and "entry_strategy_names" not in available:
            return [], []
        package_key: str | None = None
        package_name: str | None = None
        if deployment_id is not None:
            deployment = await self.get_deployment(deployment_id)
            if deployment is not None:
                package_key = str(deployment.get("package_key") or "").strip() or None
                package_name = str(deployment.get("package_name") or "").strip() or None
        if package_key is None and package_id is not None:
            package = await self.get_package(package_id)
            if package is not None:
                package_key = str(package.get("package_key") or "").strip() or None
                package_name = str(package.get("name") or "").strip() or None
        conditions: list[str] = []
        params: list[Any] = []
        deployment_owner = f"spec-deployment:{deployment_id}" if deployment_id is not None else None
        for value in (deployment_owner, package_key, package_name):
            if not value:
                continue
            if "entry_strategy_ids" in available:
                conditions.append("entry_strategy_ids LIKE ?")
                params.append(f"%{json.dumps(value)}%")
            if "entry_strategy_names" in available:
                conditions.append("entry_strategy_names LIKE ?")
                params.append(f"%{json.dumps(value)}%")
        return conditions, params

    async def ensure_compat_schema(self) -> None:
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_packages (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                package_key VARCHAR(191) NOT NULL,
                name VARCHAR(255) NOT NULL,
                description TEXT NULL,
                schema_version VARCHAR(32) NOT NULL DEFAULT 'spec.v2',
                package_type VARCHAR(64) NOT NULL DEFAULT 'STRATEGY_DEFINITION_PACKAGE',
                lifecycle_status VARCHAR(32) NOT NULL DEFAULT 'published',
                source_type VARCHAR(32) NOT NULL DEFAULT 'import',
                current_draft_version_id BIGINT UNSIGNED NULL,
                latest_published_version_id BIGINT UNSIGNED NULL,
                metadata_json LONGTEXT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_strategy_packages_package_key UNIQUE KEY (package_key)
            )
            """
        )
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_package_versions (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                package_id BIGINT UNSIGNED NOT NULL,
                version_no INT NOT NULL,
                version_label VARCHAR(64) NOT NULL,
                state VARCHAR(32) NOT NULL DEFAULT 'published',
                schema_version VARCHAR(32) NOT NULL DEFAULT 'spec.v2',
                package_manifest_json LONGTEXT NOT NULL,
                normalized_spec_json LONGTEXT NOT NULL,
                compiled_spec_json LONGTEXT NULL,
                compile_diagnostics_json LONGTEXT NULL,
                simulation_summary_json LONGTEXT NULL,
                compatibility_reports_json LONGTEXT NULL,
                release_metadata_json LONGTEXT NOT NULL,
                ui_layout_json LONGTEXT NULL,
                bundle_storage_mode VARCHAR(32) NOT NULL DEFAULT 'plaintext',
                bundle_encryption_policy_id VARCHAR(191) NULL,
                encrypted_bundle_json LONGTEXT NULL,
                encrypted_bundle_ref TEXT NULL,
                bundle_ciphertext_hash VARCHAR(128) NULL,
                bundle_plaintext_hash VARCHAR(128) NULL,
                spec_hash CHAR(64) NOT NULL,
                compiler_version VARCHAR(64) NULL,
                import_source VARCHAR(32) NOT NULL DEFAULT 'manual_upload',
                import_bundle_hash CHAR(64) NOT NULL,
                imported_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                imported_by VARCHAR(191) NULL,
                remote_workflow_id VARCHAR(191) NULL,
                remote_package_key VARCHAR(191) NULL,
                remote_version_label VARCHAR(64) NULL,
                remote_published_at DATETIME NULL,
                update_channel VARCHAR(64) NULL,
                installed_from_release_uri TEXT NULL,
                import_diagnostics_json LONGTEXT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_strategy_package_versions_package_version UNIQUE KEY (package_id, version_no),
                CONSTRAINT uq_strategy_package_versions_package_label UNIQUE KEY (package_id, version_label)
            )
            """
        )
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS spec_runtime_events (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                package_id BIGINT UNSIGNED NULL,
                version_id BIGINT UNSIGNED NULL,
                deployment_id BIGINT UNSIGNED NULL,
                simulation_run_id BIGINT UNSIGNED NULL,
                run_id VARCHAR(64) NULL,
                event_scope VARCHAR(64) NOT NULL,
                event_type VARCHAR(64) NOT NULL,
                event_name VARCHAR(128) NOT NULL,
                trace_type VARCHAR(64) NULL,
                trace_id VARCHAR(191) NULL,
                node_id VARCHAR(128) NULL,
                order_id BIGINT UNSIGNED NULL,
                position_group_id BIGINT UNSIGNED NULL,
                correlation_id VARCHAR(191) NULL,
                severity VARCHAR(16) NOT NULL DEFAULT 'info',
                payload_json LONGTEXT NULL,
                occurred_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_deployments (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                package_id BIGINT UNSIGNED NOT NULL,
                version_id BIGINT UNSIGNED NOT NULL,
                deployment_version INT NOT NULL DEFAULT 1,
                runtime_profile_key VARCHAR(128) NOT NULL,
                status VARCHAR(32) NOT NULL DEFAULT 'draft',
                entries_paused TINYINT NOT NULL DEFAULT 0,
                run_id VARCHAR(64) NULL,
                symbol_override VARCHAR(64) NULL,
                runtime_override_json LONGTEXT NULL,
                runtime_state_json LONGTEXT NULL,
                subscription_bindings_json LONGTEXT NULL,
                compatibility_snapshot_json LONGTEXT NULL,
                deployment_validation_json LONGTEXT NULL,
                started_at DATETIME NULL,
                stopped_at DATETIME NULL,
                last_heartbeat_at DATETIME NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            )
            """
        )
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS position_groups (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                group_key VARCHAR(64) NOT NULL,
                package_id BIGINT UNSIGNED NOT NULL,
                version_id BIGINT UNSIGNED NOT NULL,
                deployment_id BIGINT UNSIGNED NOT NULL,
                asset_family VARCHAR(32) NOT NULL DEFAULT 'NON_OPTION',
                underlying_symbol VARCHAR(64) NOT NULL,
                instrument_type VARCHAR(32) NOT NULL DEFAULT 'UNKNOWN',
                grouping_mode VARCHAR(32) NOT NULL DEFAULT 'STRATEGY_SYMBOL',
                status VARCHAR(32) NOT NULL DEFAULT 'open',
                entry_order_id BIGINT UNSIGNED NULL,
                exit_order_id BIGINT UNSIGNED NULL,
                net_quantity DECIMAL(24,8) NULL,
                avg_entry_price DECIMAL(24,8) NULL,
                avg_exit_price DECIMAL(24,8) NULL,
                realized_pnl DECIMAL(24,8) NULL,
                unrealized_pnl DECIMAL(24,8) NULL,
                metadata_json LONGTEXT NULL,
                opened_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                closed_at DATETIME NULL,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                CONSTRAINT uq_position_groups_group_key UNIQUE KEY (group_key)
            )
            """
        )
        await self._ensure_runtime_event_columns()
        await self._ensure_deployment_columns()
        await self._ensure_position_group_columns()
        await self._ensure_orders_spec_columns()
        await self._ensure_package_version_columns()
        await self._ensure_indexes()

    async def _table_exists(self, table_name: str) -> bool:
        if table_name in self._table_exists_cache:
            return self._table_exists_cache[table_name]
        try:
            row = await self.fetch_one(f"SHOW TABLES LIKE '{table_name}'")
        except Exception:
            self._table_exists_cache[table_name] = False
            return False
        exists = row is not None
        self._table_exists_cache[table_name] = exists
        return exists

    async def _list_columns(self, table_name: str) -> set[str]:
        cached = self._column_cache.get(table_name)
        if cached is not None:
            return set(cached)
        try:
            rows = await self.fetch_all(f"SHOW COLUMNS FROM {table_name}")
        except Exception:
            return set()
        columns: set[str] = set()
        for row in rows:
            field = row.get("Field") or row.get("field")
            if isinstance(field, str) and field:
                columns.add(field)
        self._column_cache[table_name] = set(columns)
        return columns

    async def _ensure_table_columns(
        self,
        table_name: str,
        definitions: dict[str, str],
    ) -> None:
        if not await self._table_exists(table_name):
            return
        available = await self._list_columns(table_name)
        for column_name, definition in definitions.items():
            if column_name in available:
                continue
            try:
                await self.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}"
                )
                available.add(column_name)
                self._column_cache[table_name] = set(available)
            except Exception:
                continue

    async def _list_indexes(self, table_name: str) -> set[str]:
        try:
            rows = await self.fetch_all(f"SHOW INDEX FROM {table_name}")
        except Exception:
            return set()
        indexes: set[str] = set()
        for row in rows:
            key_name = row.get("Key_name") or row.get("key_name")
            if isinstance(key_name, str) and key_name:
                indexes.add(key_name)
        return indexes

    async def _ensure_index(
        self,
        table_name: str,
        index_name: str,
        definition: str,
    ) -> None:
        if not await self._table_exists(table_name):
            return
        indexes = await self._list_indexes(table_name)
        if index_name in indexes:
            return
        try:
            await self.execute(
                f"CREATE INDEX {index_name} ON {table_name} ({definition})"
            )
        except Exception:
            return

    async def _ensure_indexes(self) -> None:
        await self._ensure_index(
            "spec_runtime_events",
            "idx_spec_runtime_events_trace_event",
            "trace_type, trace_id, event_name",
        )
        await self._ensure_index(
            "spec_runtime_events",
            "idx_spec_runtime_events_deployment_type_occurred",
            "deployment_id, event_type, occurred_at, id",
        )
        await self._ensure_index(
            "spec_runtime_events",
            "idx_spec_runtime_events_occurred_id",
            "occurred_at, id",
        )
        await self._ensure_index(
            "strategy_deployments",
            "idx_strategy_deployments_status_updated",
            "status, updated_at, id",
        )
        await self._ensure_index(
            "position_groups",
            "idx_position_groups_deployment_updated",
            "deployment_id, updated_at, id",
        )
        await self.prune_runtime_events(retain_limit=_RUNTIME_EVENT_RETENTION_LIMIT)
        await self._ensure_index(
            "orders",
            "idx_orders_spec_deployment_updated",
            "deployment_id, updated_at, id",
        )

    async def _ensure_runtime_event_columns(self) -> None:
        await self._ensure_table_columns(
            "spec_runtime_events",
            {
                "simulation_run_id": "BIGINT UNSIGNED NULL",
                "run_id": "VARCHAR(64) NULL",
                "trace_type": "VARCHAR(64) NULL",
                "trace_id": "VARCHAR(191) NULL",
                "node_id": "VARCHAR(128) NULL",
                "order_id": "BIGINT UNSIGNED NULL",
                "position_group_id": "BIGINT UNSIGNED NULL",
                "correlation_id": "VARCHAR(191) NULL",
            },
        )

    async def _ensure_deployment_columns(self) -> None:
        await self._ensure_table_columns(
            "strategy_deployments",
            {
                "deployment_version": "INT NOT NULL DEFAULT 1",
                "entries_paused": "TINYINT NOT NULL DEFAULT 0",
                "run_id": "VARCHAR(64) NULL",
                "runtime_state_json": "LONGTEXT NULL",
                "subscription_bindings_json": "LONGTEXT NULL",
                "last_heartbeat_at": "DATETIME NULL",
                "deployment_type": "VARCHAR(32) NOT NULL DEFAULT 'FIXED_SYMBOL'",
                "screener_id": "VARCHAR(191) NULL",
                "screener_revision": "INT NULL",
                "selection_policy": "VARCHAR(32) NULL",
                "one_shot_state": "VARCHAR(32) NULL",
                "deadline_at": "DATETIME NULL",
                "armed_at": "DATETIME NULL",
                "assigned_symbol": "VARCHAR(191) NULL",
                "assigned_symbol_key": "VARCHAR(191) NULL",
                "assigned_candidate_id": "VARCHAR(191) NULL",
                "assigned_event_id": "VARCHAR(191) NULL",
                "assigned_contract_json": "LONGTEXT NULL",
                "assigned_at": "DATETIME NULL",
                "completion_reason": "VARCHAR(64) NULL",
                "one_shot_version": "INT NOT NULL DEFAULT 0",
            },
        )
        await self.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_one_shot_delivery_ledger (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
                deployment_id BIGINT UNSIGNED NOT NULL,
                event_id VARCHAR(191) NOT NULL,
                candidate_id VARCHAR(191) NOT NULL,
                outcome VARCHAR(32) NOT NULL,
                payload_json LONGTEXT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY uq_strategy_one_shot_delivery (deployment_id, event_id),
                KEY idx_strategy_one_shot_candidate (candidate_id, deployment_id)
            )
            """
        )

    async def _ensure_position_group_columns(self) -> None:
        await self._ensure_table_columns(
            "position_groups",
            {
                "asset_family": "VARCHAR(32) NOT NULL DEFAULT 'NON_OPTION'",
                "instrument_type": "VARCHAR(32) NOT NULL DEFAULT 'UNKNOWN'",
                "grouping_mode": "VARCHAR(32) NOT NULL DEFAULT 'STRATEGY_SYMBOL'",
                "status": "VARCHAR(32) NOT NULL DEFAULT 'open'",
                "entry_order_id": "BIGINT UNSIGNED NULL",
                "exit_order_id": "BIGINT UNSIGNED NULL",
                "net_quantity": "DECIMAL(24,8) NULL",
                "avg_entry_price": "DECIMAL(24,8) NULL",
                "avg_exit_price": "DECIMAL(24,8) NULL",
                "realized_pnl": "DECIMAL(24,8) NULL",
                "unrealized_pnl": "DECIMAL(24,8) NULL",
                "metadata_json": "LONGTEXT NULL",
                "closed_at": "DATETIME NULL",
            },
        )

    async def _ensure_orders_spec_columns(self) -> None:
        if not await self._table_exists("orders"):
            return
        await self._ensure_table_columns(
            "orders",
            {
                "package_id": "BIGINT UNSIGNED NULL",
                "package_version_id": "BIGINT UNSIGNED NULL",
                "deployment_id": "BIGINT UNSIGNED NULL",
                "position_group_id": "BIGINT UNSIGNED NULL",
                "order_spec_id": "VARCHAR(128) NULL",
                "signal_node_id": "VARCHAR(128) NULL",
                "ee_rule_id": "VARCHAR(128) NULL",
                "intent_type": "VARCHAR(64) NULL",
                "intent_id": "VARCHAR(128) NULL",
                "correlation_id": "VARCHAR(191) NULL",
                "pricing_policy": "VARCHAR(64) NULL",
                "pricing_trace_json": "LONGTEXT NULL",
            },
        )

    async def _ensure_package_version_columns(self) -> None:
        await self._ensure_table_columns(
            "strategy_package_versions",
            {
                "bundle_storage_mode": "VARCHAR(32) NOT NULL DEFAULT 'plaintext'",
                "bundle_encryption_policy_id": "VARCHAR(191) NULL",
                "encrypted_bundle_json": "LONGTEXT NULL",
                "encrypted_bundle_ref": "TEXT NULL",
                "bundle_ciphertext_hash": "VARCHAR(128) NULL",
                "bundle_plaintext_hash": "VARCHAR(128) NULL",
                "import_diagnostics_json": "LONGTEXT NULL",
                "remote_workflow_id": "VARCHAR(191) NULL",
            },
        )

    async def import_bundle(
        self,
        *,
        bundle: StrategyPackageBundle,
        source: str,
        overwrite_existing: bool,
        installed_from_release_uri: str | None = None,
        update_channel: str | None = None,
        remote_workflow_id: str | None = None,
        remote_package_key: str | None = None,
        remote_version_label: str | None = None,
        import_diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        source_type = "local_user" if source == "local_user" else "import"
        release = bundle.release_metadata
        package_key, remote_label = release.package_key, remote_version_label or release.version_label
        remote_key = remote_package_key or package_key
        bundle_hash = self.compute_bundle_hash(bundle)
        payload = bundle.model_dump(by_alias=True, mode="json")
        # A refreshed download can have a new timestamp and signature even
        # when the executable bundle and its source evidence are identical.
        release_identity = payload["releaseMetadata"].copy()
        release_identity.pop("exportedAt", None)
        release_identity.pop("signature", None)
        identity = {**payload, "releaseMetadata": release_identity}
        revision = hashlib.sha256(self._dump_json([
            identity, source, remote_workflow_id, remote_key, remote_label,
        ]).encode()).hexdigest()
        diagnostics = {**(import_diagnostics or {}), "bundleRevisionHash": revision}
        name = str(bundle.normalized_spec.metadata.name or "").strip()
        description = self._clean_text(bundle.manifest.metadata.get("description"))
        metadata_json = self._dump_json({**bundle.manifest.metadata, "usage": bundle.normalized_spec.metadata.usage})
        version_label = release.version_label

        async with self.session_factory() as session:
            await session.execute(
                """
                INSERT INTO strategy_packages (
                    package_key, name, description, schema_version, package_type,
                    lifecycle_status, source_type, metadata_json
                ) VALUES (?, ?, ?, ?, ?, 'published', ?, ?)
                ON DUPLICATE KEY UPDATE package_key = VALUES(package_key)
                """,
                (package_key, name, description, release.schema_version,
                 bundle.manifest.package_type, source_type, metadata_json),
            )
            package = await session.execute(
                "SELECT id FROM strategy_packages WHERE package_key = ? FOR UPDATE", (package_key,),
            )
            package_id = int(package.mappings().first()["id"])
            version_query = """
                SELECT id, import_bundle_hash, import_source, remote_workflow_id, remote_package_key,
                       remote_version_label, import_diagnostics_json
                FROM strategy_package_versions WHERE package_id = ? AND version_label = ?
            """
            row = (await session.execute(version_query, (package_id, version_label))).mappings().first()
            if row is not None:
                if not overwrite_existing:
                    raise ValueError(f"package {package_key} version {version_label} already exists")
                same_initial_bundle = (
                    row["import_bundle_hash"] == bundle_hash
                    and (row["import_source"], row["remote_workflow_id"],
                         row["remote_package_key"], row["remote_version_label"])
                    == (source, remote_workflow_id, remote_key, remote_label)
                )
                if not same_initial_bundle and self._load_json_object(
                    row["import_diagnostics_json"]
                ).get("bundleRevisionHash") != revision:
                    # Keep the signed release label in the bundle. The local
                    # alias distinguishes corrected downloads of that label.
                    version_label = f"{version_label[:38]}-r{revision[:24]}"
                    row = (await session.execute(version_query, (package_id, version_label))).mappings().first()
                    if row is not None and self._load_json_object(
                        row["import_diagnostics_json"]
                    ).get("bundleRevisionHash") != revision:
                        raise ValueError("strategy_bundle_revision_label_conflict")

            inserted = row is None
            if inserted:
                sequence = await session.execute(
                    "SELECT COALESCE(MAX(version_no), 0) AS max_version_no "
                    "FROM strategy_package_versions WHERE package_id = ?",
                    (package_id,),
                )
                version_no = int(sequence.mappings().first()["max_version_no"]) + 1
                storage = await self._bundle_storage_codec.encode_json_for_storage(
                    payload,
                    settings=await self._bundle_encryption_settings_provider.current(),
                    context_id=f"{package_key}:{version_label}",
                    ref_kind="strategy-spec-bundle",
                )
                encrypted = storage.storage_mode == "encrypted"
                result = await session.execute(
                    """
                    INSERT INTO strategy_package_versions (
                        package_id, version_no, version_label, state, schema_version,
                        package_manifest_json, normalized_spec_json, compiled_spec_json,
                        compile_diagnostics_json, simulation_summary_json, compatibility_reports_json,
                        release_metadata_json, ui_layout_json, bundle_storage_mode,
                        bundle_encryption_policy_id, encrypted_bundle_json, encrypted_bundle_ref,
                        bundle_ciphertext_hash, bundle_plaintext_hash, spec_hash, compiler_version,
                        import_source, import_bundle_hash, imported_by, remote_workflow_id, remote_package_key,
                        remote_version_label, remote_published_at, update_channel,
                        installed_from_release_uri, import_diagnostics_json
                    ) VALUES (?, ?, ?, 'published', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        package_id, version_no, version_label, release.schema_version,
                        "{}" if encrypted else self._dump_json(payload["manifest"]),
                        "{}" if encrypted else self._dump_json(payload["normalizedSpec"]),
                        "{}" if encrypted else self._dump_json(payload["compiledSpec"]),
                        "{}" if encrypted else self._dump_json(payload["compileDiagnostics"]),
                        "{}" if encrypted else self._dump_json(payload["simulationSummary"]),
                        "[]" if encrypted else self._dump_json(payload["compatibilityReports"]),
                        "{}" if encrypted else self._dump_json(payload["releaseMetadata"]),
                        "{}" if encrypted else self._dump_json(payload["uiLayout"]),
                        storage.storage_mode, storage.encryption_policy_id,
                        storage.payload_json if encrypted else None, storage.encrypted_ref,
                        storage.ciphertext_hash, storage.plaintext_hash,
                        release.spec_hash, release.compiler_version, source, bundle_hash, release.exported_by,
                        remote_workflow_id, remote_key, remote_label,
                        self._parse_utc_datetime(release.exported_at), update_channel,
                        installed_from_release_uri, self._dump_json(diagnostics),
                    ),
                )
                version_id = int(result.lastrowid)
                await session.execute(
                    """
                    UPDATE strategy_packages
                    SET name = ?, description = ?, metadata_json = ?, source_type = ?,
                        latest_published_version_id = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (name, description, metadata_json, source_type, version_id, package_id),
                )
                await self.record_event(
                    package_id=package_id,
                    version_id=version_id,
                    event_scope="import",
                    event_type="package",
                    event_name="strategy_spec.imported",
                    severity="info",
                    payload={
                        "packageKey": package_key,
                        "versionLabel": version_label,
                        "remoteVersionLabel": remote_label,
                        "source": source,
                    },
                    _session=session,
                )
            else:
                version_id = int(row["id"])
            await session.commit()

        if inserted:
            await self._maybe_prune_runtime_events()
        return await self.get_version(version_id)

    async def list_packages(self) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT
                p.id,
                p.package_key,
                p.name,
                p.description,
                p.schema_version,
                p.package_type,
                p.lifecycle_status,
                p.source_type,
                p.metadata_json,
                p.created_at,
                p.updated_at,
                v.id AS latest_version_id,
                v.version_no AS latest_version_no,
                v.version_label AS latest_version_label,
                v.remote_version_label AS latest_remote_version_label,
                v.spec_hash AS latest_spec_hash
            FROM strategy_packages p
            LEFT JOIN strategy_package_versions v
              ON v.id = p.latest_published_version_id
            ORDER BY p.updated_at DESC, p.id DESC
            """
        )
        return [self._hydrate_package_row(row) for row in rows]

    async def get_package(self, package_id: int) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT
                p.id,
                p.package_key,
                p.name,
                p.description,
                p.schema_version,
                p.package_type,
                p.lifecycle_status,
                p.source_type,
                p.metadata_json,
                p.created_at,
                p.updated_at,
                v.id AS latest_version_id,
                v.version_no AS latest_version_no,
                v.version_label AS latest_version_label,
                v.remote_version_label AS latest_remote_version_label,
                v.spec_hash AS latest_spec_hash
            FROM strategy_packages p
            LEFT JOIN strategy_package_versions v
              ON v.id = p.latest_published_version_id
            WHERE p.id = ?
            """,
            (package_id,),
        )
        return None if row is None else self._hydrate_package_row(row)

    async def get_package_by_key(self, package_key: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT
                p.id,
                p.package_key,
                p.name,
                p.description,
                p.schema_version,
                p.package_type,
                p.lifecycle_status,
                p.source_type,
                p.metadata_json,
                p.created_at,
                p.updated_at,
                v.id AS latest_version_id,
                v.version_no AS latest_version_no,
                v.version_label AS latest_version_label,
                v.remote_version_label AS latest_remote_version_label,
                v.spec_hash AS latest_spec_hash
            FROM strategy_packages p
            LEFT JOIN strategy_package_versions v
              ON v.id = p.latest_published_version_id
            WHERE p.package_key = ?
            """,
            (package_key,),
        )
        return None if row is None else self._hydrate_package_row(row)

    async def delete_package(self, package_id: int) -> bool:
        package = await self.get_package(package_id)
        if package is None:
            return False
        version_rows = await self.fetch_all(
            """
            SELECT id FROM strategy_package_versions
            WHERE package_id = ?
            """,
            (package_id,),
        )
        version_ids = [int(row["id"]) for row in version_rows]
        deployment_rows = await self.fetch_all(
            """
            SELECT id FROM strategy_deployments
            WHERE package_id = ?
            """,
            (package_id,),
        )
        deployment_ids = [int(row["id"]) for row in deployment_rows]

        if deployment_ids:
            placeholders = ", ".join(["?"] * len(deployment_ids))
            await self.execute(
                f"DELETE FROM spec_runtime_events WHERE deployment_id IN ({placeholders})",
                deployment_ids,
            )
        if version_ids:
            placeholders = ", ".join(["?"] * len(version_ids))
            await self.execute(
                f"DELETE FROM spec_runtime_events WHERE version_id IN ({placeholders})",
                version_ids,
            )
        await self.execute(
            """
            DELETE FROM spec_runtime_events
            WHERE package_id = ?
            """,
            (package_id,),
        )
        await self.execute(
            """
            DELETE FROM strategy_deployments
            WHERE package_id = ?
            """,
            (package_id,),
        )
        await self.execute(
            """
            DELETE FROM strategy_package_versions
            WHERE package_id = ?
            """,
            (package_id,),
        )
        await self.execute(
            """
            DELETE FROM strategy_packages
            WHERE id = ?
            """,
            (package_id,),
        )
        return True

    async def list_versions_for_package(self, package_id: int) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT
                v.id,
                v.package_id,
                p.package_key,
                p.name AS package_name,
                v.version_no,
                v.version_label,
                v.state,
                v.schema_version,
                v.spec_hash,
                v.compiler_version,
                v.import_source,
                v.import_bundle_hash,
                v.imported_at,
                v.imported_by,
                v.remote_workflow_id,
                v.remote_package_key,
                v.remote_version_label,
                v.remote_published_at,
                v.update_channel,
                v.installed_from_release_uri,
                v.import_diagnostics_json,
                v.created_at,
                v.updated_at
            FROM strategy_package_versions v
            INNER JOIN strategy_packages p ON p.id = v.package_id
            WHERE v.package_id = ?
            ORDER BY v.version_no DESC, v.id DESC
            """,
            (package_id,),
        )
        return [self._hydrate_version_row(row) for row in rows]

    async def get_version(self, version_id: int) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT
                v.id,
                v.package_id,
                p.package_key,
                p.name AS package_name,
                v.version_no,
                v.version_label,
                v.state,
                v.schema_version,
                v.spec_hash,
                v.compiler_version,
                v.import_source,
                v.import_bundle_hash,
                v.imported_at,
                v.imported_by,
                v.remote_workflow_id,
                v.remote_package_key,
                v.remote_version_label,
                v.remote_published_at,
                v.update_channel,
                v.installed_from_release_uri,
                v.import_diagnostics_json,
                v.created_at,
                v.updated_at
            FROM strategy_package_versions v
            INNER JOIN strategy_packages p ON p.id = v.package_id
            WHERE v.id = ?
            """,
            (version_id,),
        )
        return None if row is None else self._hydrate_version_row(row)

    async def get_version_by_label(self, package_id: int, version_label: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT
                v.id,
                v.package_id,
                p.package_key,
                p.name AS package_name,
                v.version_no,
                v.version_label,
                v.state,
                v.schema_version,
                v.spec_hash,
                v.compiler_version,
                v.import_source,
                v.import_bundle_hash,
                v.imported_at,
                v.imported_by,
                v.remote_workflow_id,
                v.remote_package_key,
                v.remote_version_label,
                v.remote_published_at,
                v.update_channel,
                v.installed_from_release_uri,
                v.import_diagnostics_json,
                v.created_at,
                v.updated_at
            FROM strategy_package_versions v
            INNER JOIN strategy_packages p ON p.id = v.package_id
            WHERE v.package_id = ? AND v.version_label = ?
            """,
            (package_id, version_label),
        )
        return None if row is None else self._hydrate_version_row(row)

    async def get_version_bundle_payload(self, version_id: int) -> dict[str, Any] | None:
        """Return stored bundle data for observational views without schema migration."""
        row = await self.fetch_one(
            """
            SELECT
                package_manifest_json,
                normalized_spec_json,
                compiled_spec_json,
                ui_layout_json,
                compile_diagnostics_json,
                simulation_summary_json,
                release_metadata_json,
                compatibility_reports_json,
                bundle_storage_mode,
                bundle_encryption_policy_id,
                encrypted_bundle_json
            FROM strategy_package_versions
            WHERE id = ?
            """,
            (version_id,),
        )
        if row is None:
            return None
        storage_mode = str(row.get("bundle_storage_mode") or "plaintext").strip().lower()
        if storage_mode == "encrypted":
            return await self._bundle_storage_codec.decode_json_for_internal_use(
                row,
                payload_field="encrypted_bundle_json",
            )
        return {
            "manifest": self._load_json_object(row.get("package_manifest_json")),
            "normalizedSpec": self._load_json_object(row.get("normalized_spec_json")),
            "compiledSpec": self._load_json_object(row.get("compiled_spec_json")),
            "uiLayout": self._load_json_object(row.get("ui_layout_json")),
            "compileDiagnostics": self._load_json_object(row.get("compile_diagnostics_json")),
            "simulationSummary": self._load_json_object(row.get("simulation_summary_json")),
            "releaseMetadata": self._load_json_object(row.get("release_metadata_json")),
            "compatibilityReports": self._load_json_list(row.get("compatibility_reports_json")),
        }

    async def get_version_bundle(self, version_id: int) -> StrategyPackageBundle | None:
        payload = await self.get_version_bundle_payload(version_id)
        if payload is None:
            return None
        return StrategyPackageBundle.model_validate(payload)

    async def record_event(
        self,
        *,
        package_id: int | None,
        version_id: int | None,
        deployment_id: int | None = None,
        simulation_run_id: int | None = None,
        run_id: str | None = None,
        event_scope: str,
        event_type: str,
        event_name: str,
        trace_type: str | None = None,
        trace_id: str | None = None,
        node_id: str | None = None,
        order_id: int | None = None,
        position_group_id: int | None = None,
        correlation_id: str | None = None,
        severity: str,
        payload: dict[str, Any] | None = None,
        occurred_at: str | None = None,
        _session: AsyncSession | None = None,
    ) -> None:
        if self._is_heartbeat_event(event_type=event_type, event_name=event_name):
            return
        occurred_at_value = self._parse_utc_datetime(occurred_at)
        if occurred_at_value is None:
            occurred_at_value = self._format_datetime(datetime.now(timezone.utc))
        execute = self.execute if _session is None else _session.execute
        await execute(
            """
            INSERT INTO spec_runtime_events (
                package_id, version_id, deployment_id, simulation_run_id, run_id,
                event_scope, event_type, event_name, trace_type, trace_id, node_id,
                order_id, position_group_id, correlation_id, severity, payload_json, occurred_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                package_id,
                version_id,
                deployment_id,
                simulation_run_id,
                run_id,
                event_scope,
                event_type,
                event_name,
                trace_type,
                trace_id,
                node_id,
                order_id,
                position_group_id,
                correlation_id,
                severity,
                self._dump_json(payload or {}),
                occurred_at_value,
            ),
        )
        if _session is None:
            await self._maybe_prune_runtime_events()

    @staticmethod
    def _is_heartbeat_event(*, event_type: str | None, event_name: str | None) -> bool:
        normalized_name = str(event_name or "").strip().lower()
        normalized_type = str(event_type or "").strip().lower()
        return normalized_name == "deployment.heartbeat" or (
            normalized_type == "deployment" and "heartbeat" in normalized_name
        )

    async def _maybe_prune_runtime_events(self) -> None:
        counter = int(getattr(self, "_runtime_event_prune_counter", 0) or 0) + 1
        if counter < _RUNTIME_EVENT_PRUNE_INTERVAL:
            setattr(self, "_runtime_event_prune_counter", counter)
            return
        setattr(self, "_runtime_event_prune_counter", 0)
        await self.prune_runtime_events(retain_limit=_RUNTIME_EVENT_RETENTION_LIMIT)

    async def prune_runtime_events(self, *, retain_limit: int = _RUNTIME_EVENT_RETENTION_LIMIT) -> None:
        limit = max(1, int(retain_limit))
        await self.execute(
            """
            DELETE FROM spec_runtime_events
            WHERE id NOT IN (
                SELECT id FROM (
                    SELECT id
                    FROM spec_runtime_events
                    ORDER BY occurred_at DESC, id DESC
                    LIMIT ?
                ) AS retained_runtime_events
            )
            """,
            (limit,),
        )

    async def runtime_event_exists(
        self,
        *,
        trace_type: str | None,
        trace_id: str | None,
        event_name: str,
    ) -> bool:
        if not trace_type or not trace_id:
            return False
        row = await self.fetch_one(
            """
            SELECT id
            FROM spec_runtime_events
            WHERE trace_type = ? AND trace_id = ? AND event_name = ?
            LIMIT 1
            """,
            (trace_type, trace_id, event_name),
        )
        return row is not None

    @staticmethod
    def compute_bundle_hash(bundle: StrategyPackageBundle) -> str:
        payload = bundle.model_dump(by_alias=True, mode="json")
        serialized = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def _hydrate_package_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "package_key": str(row["package_key"]),
            "name": str(row["name"]),
            "description": row.get("description"),
            "schema_version": str(row["schema_version"]),
            "package_type": str(row["package_type"]),
            "lifecycle_status": str(row["lifecycle_status"]),
            "source_type": str(row["source_type"]),
            "usage": (json.loads(row["metadata_json"]).get("usage") or "GENERAL") if isinstance(row.get("metadata_json"), str) else "GENERAL",
            "latest_version_id": int(row["latest_version_id"]) if row.get("latest_version_id") is not None else None,
            "latest_version_no": int(row["latest_version_no"]) if row.get("latest_version_no") is not None else None,
            "latest_version_label": row.get("latest_version_label"),
            "latest_remote_version_label": row.get("latest_remote_version_label"),
            "latest_spec_hash": row.get("latest_spec_hash"),
            "created_at": self._stringify_datetime(row.get("created_at")),
            "updated_at": self._stringify_datetime(row.get("updated_at")),
        }

    async def create_deployment(
        self,
        *,
        package_id: int,
        version_id: int,
        runtime_profile_key: str,
        run_id: str | None,
        symbol_override: str | None,
        runtime_override: dict[str, Any],
        runtime_state: dict[str, Any],
        subscription_bindings: list[dict[str, Any]],
        compatibility_snapshot: dict[str, Any],
        deployment_validation: dict[str, Any],
        deployment_type: str = "FIXED_SYMBOL",
        screener_id: str | None = None,
        screener_revision: int | None = None,
        selection_policy: str | None = None,
        one_shot_state: str | None = None,
        deadline_at: datetime | None = None,
    ) -> dict[str, Any]:
        result = await self.execute(
            """
            INSERT INTO strategy_deployments (
                package_id, version_id, runtime_profile_key, status, run_id, symbol_override,
                runtime_override_json, runtime_state_json, subscription_bindings_json,
                compatibility_snapshot_json, deployment_validation_json,
                deployment_type, screener_id, screener_revision, selection_policy,
                one_shot_state, deadline_at, armed_at
            ) VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (
                package_id,
                version_id,
                runtime_profile_key,
                run_id,
                symbol_override,
                self._dump_json(runtime_override),
                self._dump_json(runtime_state),
                self._dump_json(subscription_bindings),
                self._dump_json(compatibility_snapshot),
                self._dump_json(deployment_validation),
                deployment_type,
                screener_id,
                screener_revision,
                selection_policy,
                one_shot_state,
                deadline_at,
            ),
        )
        deployment_id = int(result.lastrowid or 0)
        return await self.get_deployment(deployment_id)  # type: ignore[return-value]

    async def find_screener_event_deployment(
        self, *, event_id: str, version_id: int
    ) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT d.id
            FROM strategy_deployments d
            WHERE d.version_id = ?
              AND JSON_UNQUOTE(JSON_EXTRACT(
                    d.runtime_override_json, '$._screenerSource.eventId'
                  )) = ?
            ORDER BY d.id ASC
            LIMIT 1
            """,
            (version_id, event_id),
        )
        return None if row is None else await self.get_deployment(int(row["id"]))

    async def active_screener_deployments(
        self, *, screener_id: str, symbol: str | None = None
    ) -> list[dict[str, Any]]:
        symbol_filter = " AND UPPER(d.symbol_override) = UPPER(?)" if symbol else ""
        parameters: tuple[Any, ...] = (
            (screener_id, symbol) if symbol is not None else (screener_id,)
        )
        rows = await self.fetch_all(
            f"""
            SELECT d.id
            FROM strategy_deployments d
            WHERE d.status IN ('draft', 'running')
              AND JSON_UNQUOTE(JSON_EXTRACT(
                    d.runtime_override_json, '$._screenerSource.screenerId'
                  )) = ?{symbol_filter}
            ORDER BY d.created_at DESC, d.id DESC
            """,  # noqa: S608 - optional predicate is a fixed internal fragment.
            parameters,
        )
        deployments: list[dict[str, Any]] = []
        for row in rows:
            deployment = await self.get_deployment(int(row["id"]))
            if deployment is not None:
                deployments.append(deployment)
        return deployments

    async def active_screener_origin_deployments_for_symbol(
        self,
        *,
        symbol: str,
    ) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT d.id
            FROM strategy_deployments d
            WHERE d.status IN ('draft', 'running')
              AND UPPER(d.symbol_override) = UPPER(?)
              AND JSON_UNQUOTE(JSON_EXTRACT(
                    d.runtime_override_json, '$._screenerSource.source'
                  )) IN ('screener', 'manual-result-selection')
            ORDER BY d.created_at DESC, d.id DESC
            """,
            (symbol,),
        )
        deployments: list[dict[str, Any]] = []
        for row in rows:
            deployment = await self.get_deployment(int(row["id"]))
            if deployment is not None:
                deployments.append(deployment)
        return deployments

    async def latest_screener_symbol_deployment(
        self, *, screener_id: str, symbol: str
    ) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT d.id
            FROM strategy_deployments d
            WHERE JSON_UNQUOTE(JSON_EXTRACT(
                    d.runtime_override_json, '$._screenerSource.screenerId'
                  )) = ?
              AND UPPER(d.symbol_override) = UPPER(?)
            ORDER BY d.created_at DESC, d.id DESC
            LIMIT 1
            """,
            (screener_id, symbol),
        )
        return None if row is None else await self.get_deployment(int(row["id"]))

    async def list_deployments(self) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT
                d.id,
                d.package_id,
                d.version_id,
                d.deployment_version,
                d.entries_paused,
                p.package_key,
                p.name AS package_name,
                p.package_type,
                v.version_no,
                v.version_label,
                p.latest_published_version_id,
                latest_v.spec_hash AS latest_spec_hash,
                d.runtime_profile_key,
                d.status,
                d.run_id,
                d.symbol_override,
                d.runtime_override_json,
                d.runtime_state_json,
                d.subscription_bindings_json,
                d.compatibility_snapshot_json,
                d.deployment_validation_json,
                d.created_at,
                d.updated_at,
                d.started_at,
                d.stopped_at,
                d.last_heartbeat_at
                , d.deployment_type, d.screener_id, d.screener_revision,
                d.selection_policy, d.one_shot_state, d.deadline_at, d.armed_at,
                d.assigned_symbol, d.assigned_symbol_key, d.assigned_candidate_id,
                d.assigned_event_id, d.assigned_contract_json, d.assigned_at,
                d.completion_reason, d.one_shot_version
            FROM strategy_deployments d
            INNER JOIN strategy_packages p ON p.id = d.package_id
            INNER JOIN strategy_package_versions v ON v.id = d.version_id
            LEFT JOIN strategy_package_versions latest_v ON latest_v.id = p.latest_published_version_id
            ORDER BY d.updated_at DESC, d.id DESC
            """
        )
        return [self._hydrate_deployment_row(row) for row in rows]

    async def list_deployment_summaries(self) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT
                d.id,
                d.package_id,
                d.version_id,
                d.deployment_version,
                d.entries_paused,
                p.package_key,
                p.name AS package_name,
                p.package_type,
                v.version_no,
                v.version_label,
                p.latest_published_version_id,
                latest_v.spec_hash AS latest_spec_hash,
                d.runtime_profile_key,
                d.status,
                d.run_id,
                d.symbol_override,
                d.runtime_override_json,
                d.runtime_state_json,
                d.subscription_bindings_json,
                d.deployment_validation_json,
                d.created_at,
                d.updated_at,
                d.started_at,
                d.stopped_at,
                d.last_heartbeat_at
                , d.deployment_type, d.screener_id, d.screener_revision,
                d.one_shot_state, d.assigned_symbol
            FROM strategy_deployments d
            INNER JOIN strategy_packages p ON p.id = d.package_id
            INNER JOIN strategy_package_versions v ON v.id = d.version_id
            LEFT JOIN strategy_package_versions latest_v ON latest_v.id = p.latest_published_version_id
            ORDER BY d.updated_at DESC, d.id DESC
            """
        )
        return [self._hydrate_deployment_summary_row(row) for row in rows]

    async def get_deployment(self, deployment_id: int) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT
                d.id,
                d.package_id,
                d.version_id,
                d.deployment_version,
                d.entries_paused,
                p.package_key,
                p.name AS package_name,
                p.package_type,
                v.version_no,
                v.version_label,
                p.latest_published_version_id,
                latest_v.spec_hash AS latest_spec_hash,
                d.runtime_profile_key,
                d.status,
                d.run_id,
                d.symbol_override,
                d.runtime_override_json,
                d.runtime_state_json,
                d.subscription_bindings_json,
                d.compatibility_snapshot_json,
                d.deployment_validation_json,
                d.created_at,
                d.updated_at,
                d.started_at,
                d.stopped_at,
                d.last_heartbeat_at
                , d.deployment_type, d.screener_id, d.screener_revision,
                d.selection_policy, d.one_shot_state, d.deadline_at, d.armed_at,
                d.assigned_symbol, d.assigned_symbol_key, d.assigned_candidate_id,
                d.assigned_event_id, d.assigned_contract_json, d.assigned_at,
                d.completion_reason, d.one_shot_version
            FROM strategy_deployments d
            INNER JOIN strategy_packages p ON p.id = d.package_id
            INNER JOIN strategy_package_versions v ON v.id = d.version_id
            LEFT JOIN strategy_package_versions latest_v ON latest_v.id = p.latest_published_version_id
            WHERE d.id = ?
            """,
            (deployment_id,),
        )
        return None if row is None else self._hydrate_deployment_row(row)

    async def delete_deployment(self, deployment_id: int) -> bool:
        deployment = await self.get_deployment(deployment_id)
        if deployment is None:
            return False
        await self.execute(
            """
            DELETE FROM spec_runtime_events
            WHERE deployment_id = ?
            """,
            (deployment_id,),
        )
        await self.execute(
            """
            DELETE FROM strategy_deployments
            WHERE id = ?
            """,
            (deployment_id,),
        )
        return True

    async def update_deployment_status(self, deployment_id: int, *, status: str) -> dict[str, Any] | None:
        if status == "running":
            await self._execute_change(
                """
                UPDATE strategy_deployments
                SET status = 'running', started_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (deployment_id,),
                change_deployment_id=deployment_id,
            )
        else:
            await self._execute_change(
                """
                UPDATE strategy_deployments
                SET status = ?, stopped_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (status, deployment_id),
                change_deployment_id=deployment_id,
            )
        return await self.get_deployment(deployment_id)

    async def start_deployment_if_current(
        self,
        deployment_id: int,
        *,
        expected_version_id: int,
        expected_deployment_version: int,
        expected_status: str,
        started_at: datetime,
    ) -> bool:
        result = await self._execute_change(
            """
            UPDATE strategy_deployments
            SET status = 'running', started_at = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND version_id = ? AND deployment_version = ? AND status = ?
            """,
            (
                self._format_datetime(started_at),
                deployment_id,
                expected_version_id,
                expected_deployment_version,
                expected_status,
            ),
            change_deployment_id=deployment_id,
        )
        return int(getattr(result, "rowcount", 0) or 0) == 1

    async def claim_one_shot_candidate(
        self,
        deployment_id: int,
        *,
        event_id: str,
        candidate_id: str,
        symbol: str,
        symbol_key: str,
        contract: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        result = await self.execute(
            """
            UPDATE strategy_deployments
            SET assigned_symbol = ?, assigned_symbol_key = ?, assigned_candidate_id = ?,
                assigned_event_id = ?, assigned_contract_json = ?, assigned_at = CURRENT_TIMESTAMP,
                one_shot_state = 'SYMBOL_ASSIGNED', one_shot_version = one_shot_version + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND deployment_type = 'SCREENER_ONE_SHOT'
              AND one_shot_state = 'WAITING_FOR_SYMBOL' AND assigned_symbol IS NULL
              AND (deadline_at IS NULL OR deadline_at > CURRENT_TIMESTAMP)
            """,
            (symbol, symbol_key, candidate_id, event_id, self._dump_json(contract), deployment_id),
        )
        claimed = bool(result.rowcount)
        await self.execute(
            """
            INSERT IGNORE INTO strategy_one_shot_delivery_ledger
                (deployment_id, event_id, candidate_id, outcome, payload_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (deployment_id, event_id, candidate_id, "CLAIMED" if claimed else "IGNORED", self._dump_json(payload)),
        )
        return await self.get_deployment(deployment_id) if claimed else None

    async def waiting_one_shot_deployments(self, *, screener_id: str, screener_revision: int) -> list[dict[str, Any]]:
        rows = await self.fetch_all(
            """
            SELECT id FROM strategy_deployments
            WHERE deployment_type = 'SCREENER_ONE_SHOT'
              AND one_shot_state = 'WAITING_FOR_SYMBOL'
              AND screener_id = ? AND screener_revision = ?
              AND (deadline_at IS NULL OR deadline_at > CURRENT_TIMESTAMP)
            ORDER BY armed_at ASC, id ASC
            """,
            (screener_id, screener_revision),
        )
        result: list[dict[str, Any]] = []
        for item in rows:
            deployment = await self.get_deployment(int(item["id"]))
            if deployment is not None:
                result.append(deployment)
        return result

    async def latest_screener_candidate_snapshot(
        self, *, screener_id: str, screener_revision: int
    ) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT candidate.symbol_key, candidate.symbol_label, candidate.fields_json,
                   candidate.last_seen_at, candidate.run_id
            FROM screeners_candidates candidate
            INNER JOIN screeners_definitions definition ON definition.id = candidate.definition_id
            WHERE definition.screener_id = ? AND definition.revision = ?
              AND candidate.lifecycle = 'WATCHING'
              AND (candidate.expires_at IS NULL OR candidate.expires_at > CURRENT_TIMESTAMP)
            ORDER BY candidate.last_seen_at DESC, candidate.id ASC
            LIMIT 1
            """,
            (screener_id, screener_revision),
        )
        if row is None:
            return None
        return {
            "symbol_key": str(row["symbol_key"]),
            "symbol": str(row["symbol_label"]),
            "fields": self._load_json(row.get("fields_json")),
            "qualified_at": self._stringify_datetime(row.get("last_seen_at")),
            "run_id": str(row.get("run_id") or ""),
        }

    async def cancel_one_shot(self, deployment_id: int) -> dict[str, Any] | None:
        await self.execute(
            """
            UPDATE strategy_deployments
            SET one_shot_state = 'CANCELLED', status = 'stopped',
                completion_reason = 'USER_CANCELLED', stopped_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND deployment_type = 'SCREENER_ONE_SHOT'
              AND one_shot_state IN ('WAITING_FOR_SYMBOL', 'SYMBOL_ASSIGNED')
            """,
            (deployment_id,),
        )
        return await self.get_deployment(deployment_id)

    async def update_one_shot_state(
        self, deployment_id: int, state: str, *, completion_reason: str | None = None
    ) -> dict[str, Any] | None:
        await self._execute_change(
            """
            UPDATE strategy_deployments
            SET one_shot_state = ?, completion_reason = COALESCE(?, completion_reason),
                one_shot_version = one_shot_version + 1, updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND deployment_type = 'SCREENER_ONE_SHOT'
            """,
            (state, completion_reason, deployment_id),
            change_deployment_id=deployment_id,
        )
        return await self.get_deployment(deployment_id)

    async def set_deployment_entries_paused(
        self, deployment_id: int, *, paused: bool, expected_version: int,
    ) -> dict[str, Any] | None:
        affected = await self._execute_change(
            """
            UPDATE strategy_deployments
            SET entries_paused = ?, deployment_version = deployment_version + 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND deployment_version = ? AND status = 'running'
            """,
            (int(paused), deployment_id, expected_version),
            change_deployment_id=deployment_id,
        )
        if int(getattr(affected, "rowcount", 0) or 0) != 1:
            return None
        return await self.get_deployment(deployment_id)

    async def deployment_is_flat_for_version_switch(self, deployment_id: int) -> bool:
        """Read the local order journal and position projection without querying a broker."""
        row = await self.fetch_one(
            f"SELECT ({_DEPLOYMENT_FLAT}) AS is_flat FROM strategy_deployments WHERE id = ?",
            (deployment_id,),
        )
        return row is not None and bool(row["is_flat"])

    async def update_deployment(
        self,
        deployment_id: int,
        *,
        version_id: int,
        runtime_profile_key: str,
        symbol_override: str | None,
        runtime_override: dict[str, Any],
        runtime_state: dict[str, Any],
        subscription_bindings: list[dict[str, Any]],
        compatibility_snapshot: dict[str, Any],
        deployment_validation: dict[str, Any],
        expected_deployment_version: int | None = None,
        cutover_target_hash: str | None = None,
        cutover_source_status: str | None = None,
        pause_entries_on_cutover: bool = False,
    ) -> dict[str, Any] | None:
        where = "WHERE id = ?"
        parameters: list[Any] = [
            version_id,
            runtime_profile_key,
            symbol_override,
            self._dump_json(runtime_override),
            self._dump_json(runtime_state),
            self._dump_json(subscription_bindings),
            self._dump_json(compatibility_snapshot),
            self._dump_json(deployment_validation),
            int(pause_entries_on_cutover),
            deployment_id,
        ]
        if expected_deployment_version is not None:
            where += " AND deployment_version = ?"
            parameters.append(expected_deployment_version)
        if cutover_target_hash is not None:
            where += _DEPLOYMENT_CUTOVER_FILTER
            parameters.extend((cutover_source_status, version_id, cutover_target_hash))
        affected = await self._execute_change(
            f"""
            UPDATE strategy_deployments
            SET version_id = ?,
                runtime_profile_key = ?,
                symbol_override = ?,
                runtime_override_json = ?,
                runtime_state_json = ?,
                subscription_bindings_json = ?,
                compatibility_snapshot_json = ?,
                deployment_validation_json = ?,
                entries_paused = CASE WHEN ? = 1 THEN 1 ELSE entries_paused END,
                deployment_version = COALESCE(deployment_version, 1) + 1,
                updated_at = CURRENT_TIMESTAMP
            {where}
            """,
            tuple(parameters),
            change_deployment_id=deployment_id,
        )
        if int(getattr(affected, "rowcount", 0) or 0) != 1:
            return None
        return await self.get_deployment(deployment_id)

    async def update_ml_deployment_with_event(
        self,
        deployment_id: int,
        *,
        package_id: int,
        version_id: int,
        run_id: str | None,
        runtime_profile_key: str,
        symbol_override: str | None,
        runtime_override: dict[str, Any],
        runtime_state: dict[str, Any],
        subscription_bindings: list[dict[str, Any]],
        compatibility_snapshot: dict[str, Any],
        deployment_validation: dict[str, Any],
        expected_deployment_version: int,
        event_name: str,
        event_type: str,
        event_severity: str,
        event_payload: dict[str, Any],
        cutover_target_hash: str | None = None,
        cutover_source_status: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically move an ML version pointer and persist its audit receipt."""

        occurred_at = self._format_datetime(datetime.now(timezone.utc))
        where = "WHERE id = ? AND deployment_version = ?"
        cutover_parameters: tuple[Any, ...] = ()
        if cutover_target_hash is not None:
            where += _DEPLOYMENT_CUTOVER_FILTER
            cutover_parameters = (cutover_source_status, version_id, cutover_target_hash)
        async with self.session_factory() as session:
            affected = await session.execute(
                f"""
                UPDATE strategy_deployments
                SET version_id = ?,
                    runtime_profile_key = ?,
                    symbol_override = ?,
                    runtime_override_json = ?,
                    runtime_state_json = ?,
                    subscription_bindings_json = ?,
                    compatibility_snapshot_json = ?,
                    deployment_validation_json = ?,
                    deployment_version = COALESCE(deployment_version, 1) + 1,
                    updated_at = CURRENT_TIMESTAMP
                {where}
                """,
                (
                    version_id,
                    runtime_profile_key,
                    symbol_override,
                    self._dump_json(runtime_override),
                    self._dump_json(runtime_state),
                    self._dump_json(subscription_bindings),
                    self._dump_json(compatibility_snapshot),
                    self._dump_json(deployment_validation),
                    deployment_id,
                    expected_deployment_version,
                    *cutover_parameters,
                ),
            )
            if int(getattr(affected, "rowcount", 0) or 0) != 1:
                await session.rollback()
                return None
            await session.execute(
                """
                INSERT INTO spec_runtime_events (
                    package_id, version_id, deployment_id, simulation_run_id, run_id,
                    event_scope, event_type, event_name, trace_type, trace_id, node_id,
                    order_id, position_group_id, correlation_id, severity, payload_json,
                    occurred_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    package_id,
                    version_id,
                    deployment_id,
                    None,
                    run_id,
                    "deploy",
                    event_type,
                    event_name,
                    "deployment",
                    f"deployment:{deployment_id}:activation:{expected_deployment_version + 1}",
                    None,
                    None,
                    None,
                    None,
                    event_severity,
                    self._dump_json(event_payload),
                    occurred_at,
                ),
            )
            session.after_commit(lambda: self._deployment_changed(deployment_id))
            await session.commit()
        return await self.get_deployment(deployment_id)

    async def commit_feature_runtime(
        self, deployment_id: int, *, run_id: str, version_id: int,
        expected_revision: int, runtime_state: dict[str, Any],
    ) -> dict[str, Any]:
        """Atomically persist feature state and completion clocks in the existing slot."""
        from .runtime_state import retain_runtime_cursors, _time
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("feature_checkpoint_revision_invalid")
        feature = runtime_state.get("featureCheckpointState")
        if not isinstance(feature, dict) or feature.get("revision") != expected_revision + 1:
            raise ValueError("feature_checkpoint_revision_invalid")
        async with self.session_factory() as session:
            selected = await session.execute(
                "SELECT runtime_state_json, run_id, version_id, status FROM strategy_deployments WHERE id = ? FOR UPDATE",
                (deployment_id,),
            )
            row = selected.mappings().first()
            if (row is None or row.get("run_id") != run_id
                    or int(row.get("version_id") or 0) != version_id
                    or row.get("status") != "running"):
                raise RuntimeError("feature_checkpoint_deployment_changed")
            previous = row.get("runtime_state_json")
            previous = json.loads(previous) if isinstance(previous, str) and previous else previous or {}
            for key in ("lastProcessedBarTimestamps", "lastSucceededBarTimestamps"):
                proposal_clocks = runtime_state.get(key) or {}
                for subscription, clock in (previous.get(key) or {}).items():
                    if _time(clock) > _time(proposal_clocks.get(subscription)):
                        raise RuntimeError("feature_checkpoint_completion_cursor_changed")
            old_feature = previous.get("featureCheckpointState") or {}
            if old_feature.get("revision", 0) != expected_revision:
                raise RuntimeError("feature_checkpoint_write_conflict")
            incoming = dict(previous)
            for key in ("lastProcessedBarTimestamps", "lastSucceededBarTimestamps",
                        "lastRuntimeSuccessfulAt"):
                if key in runtime_state:
                    incoming[key] = runtime_state[key]
            merged = retain_runtime_cursors(previous, incoming)
            merged["featureCheckpointState"] = feature
            await session.execute(
                "UPDATE strategy_deployments SET runtime_state_json = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (self._dump_json(merged), deployment_id),
            )
            session.after_commit(lambda: self._deployment_changed(deployment_id))
            await session.commit()
        updated = await self.get_deployment(deployment_id)
        if updated is None:
            raise RuntimeError("feature_checkpoint_deployment_missing_after_commit")
        return updated

    async def update_deployment_runtime(
        self,
        deployment_id: int,
        *,
        status: str | None = None,
        run_id: str | None = None,
        runtime_state: dict[str, Any] | None = None,
        subscription_bindings: list[dict[str, Any]] | None = None,
        heartbeat_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        assignments: list[str] = ["updated_at = CURRENT_TIMESTAMP"]
        params: list[Any] = []
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
        if run_id is not None:
            assignments.append("run_id = ?")
            params.append(run_id)
        if runtime_state is not None:
            assignments.append("runtime_state_json = ?")
            state_parameter = len(params)
            params.append(self._dump_json(runtime_state))
        if subscription_bindings is not None:
            assignments.append("subscription_bindings_json = ?")
            params.append(self._dump_json(subscription_bindings))
        if heartbeat_at is not None:
            assignments.append("last_heartbeat_at = ?")
            params.append(self._format_datetime(heartbeat_at))
        if len(assignments) == 1:
            return await self.get_deployment(deployment_id)
        params.append(deployment_id)
        statement = f"UPDATE strategy_deployments SET {', '.join(assignments)} WHERE id = ?"
        if runtime_state is not None:
            from .runtime_state import retain_runtime_cursors
            # Recovery and heartbeat projections can have been read before an
            # evaluation completed. Lock the current row so their full-state
            # writes can never roll back its completion cursor.
            async with self.session_factory() as session:
                selected = await session.execute(
                    "SELECT runtime_state_json, run_id FROM strategy_deployments WHERE id = ? FOR UPDATE",
                    (deployment_id,),
                )
                current = selected.mappings().first()
                if current is None:
                    return None
                if run_id is None or run_id == current.get("run_id"):
                    previous = current.get("runtime_state_json")
                    previous = json.loads(previous) if isinstance(previous, str) and previous else previous or {}
                    params[state_parameter] = self._dump_json(retain_runtime_cursors(previous, runtime_state))
                await session.execute(statement, tuple(params))
                session.after_commit(lambda: self._deployment_changed(deployment_id))
                await session.commit()
        else:
            await self._execute_change(
                statement, tuple(params),
                change_deployment_id=deployment_id if status is not None or subscription_bindings is not None else None,
            )
        return await self.get_deployment(deployment_id)

    async def list_runtime_events(
        self,
        *,
        deployment_id: int | None = None,
        run_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        filters: list[str] = []
        params: list[Any] = []
        if deployment_id is not None:
            filters.append("deployment_id = ?")
            params.append(deployment_id)
        normalized_run_id = str(run_id or "").strip()
        if normalized_run_id:
            filters.append("run_id = ?")
            params.append(normalized_run_id)
        normalized_event_type = str(event_type or "").strip().lower()
        if normalized_event_type:
            filters.append("event_type = ?")
            params.append(normalized_event_type)
        where_clause = f"WHERE {' AND '.join(filters)}" if filters else ""
        params.append(limit)
        rows = await self.fetch_all(
            f"""
            SELECT
                id, package_id, version_id, deployment_id, simulation_run_id, run_id,
                event_scope, event_type, event_name, trace_type, trace_id, node_id,
                order_id, position_group_id, correlation_id, severity, payload_json, occurred_at
            FROM spec_runtime_events
            {where_clause}
            ORDER BY occurred_at DESC, id DESC
            LIMIT ?
            """,
            tuple(params),
        )
        return [self._hydrate_runtime_event_row(row) for row in rows]

    def _hydrate_deployment_row(self, row: dict[str, Any]) -> dict[str, Any]:
        runtime_state = self._load_json(row.get("runtime_state_json"))
        deployment_validation = self._load_json(row.get("deployment_validation_json"))
        return {
            "deployment_id": int(row["id"]),
            "package_id": int(row["package_id"]),
            "version_id": int(row["version_id"]),
            "deployment_version": int(row["deployment_version"]) if row.get("deployment_version") is not None else 1,
            "package_key": str(row["package_key"]),
            "package_name": str(row["package_name"]),
            "package_type": str(
                row.get("package_type") or "STRATEGY_DEFINITION_PACKAGE"
            ),
            "version_no": int(row["version_no"]),
            "version_label": str(row["version_label"]),
            "runtime_profile_key": str(row["runtime_profile_key"]),
            "status": str(row["status"]),
            "entries_paused": bool(row.get("entries_paused")),
            "run_id": row.get("run_id"),
            "symbol_override": row.get("symbol_override"),
            "runtime_override": self._load_json(row.get("runtime_override_json")),
            "runtime_state": runtime_state,
            "subscription_bindings": self._load_json_list(row.get("subscription_bindings_json")),
            "compatibility_snapshot": self._load_json(row.get("compatibility_snapshot_json")),
            "deployment_validation": deployment_validation,
            "requires_deployment_update": self._deployment_requires_update(
                row,
                runtime_state=runtime_state,
                deployment_validation=deployment_validation,
            ),
            "created_at": self._stringify_datetime(row.get("created_at")),
            "updated_at": self._stringify_datetime(row.get("updated_at")),
            "started_at": self._stringify_datetime(row.get("started_at")),
            "stopped_at": self._stringify_datetime(row.get("stopped_at")),
            "last_heartbeat_at": self._stringify_datetime(row.get("last_heartbeat_at")),
            "deployment_type": str(row.get("deployment_type") or "FIXED_SYMBOL"),
            "screener_id": row.get("screener_id"),
            "screener_revision": int(row["screener_revision"]) if row.get("screener_revision") is not None else None,
            "selection_policy": row.get("selection_policy"),
            "one_shot_state": row.get("one_shot_state"),
            "deadline_at": self._stringify_datetime(row.get("deadline_at")),
            "armed_at": self._stringify_datetime(row.get("armed_at")),
            "assigned_symbol": row.get("assigned_symbol"),
            "assigned_symbol_key": row.get("assigned_symbol_key"),
            "assigned_candidate_id": row.get("assigned_candidate_id"),
            "assigned_event_id": row.get("assigned_event_id"),
            "assigned_contract": self._load_json(row.get("assigned_contract_json")),
            "assigned_at": self._stringify_datetime(row.get("assigned_at")),
            "completion_reason": row.get("completion_reason"),
            "one_shot_version": int(row.get("one_shot_version") or 0),
        }

    def _hydrate_deployment_summary_row(self, row: dict[str, Any]) -> dict[str, Any]:
        runtime_override = self._load_json(row.get("runtime_override_json"))
        runtime_state = self._load_json(row.get("runtime_state_json"))
        deployment_validation = self._load_json(row.get("deployment_validation_json"))
        subscription_bindings = self._load_json_list(row.get("subscription_bindings_json"))
        symbol = row.get("assigned_symbol") or self._resolve_deployment_summary_symbol(
            symbol_override=row.get("symbol_override"),
            runtime_override=runtime_override,
            deployment_validation=deployment_validation,
            subscription_bindings=subscription_bindings,
        )
        return {
            "deployment_id": int(row["id"]),
            "package_id": int(row["package_id"]),
            "version_id": int(row["version_id"]),
            "deployment_version": int(row["deployment_version"]) if row.get("deployment_version") is not None else 1,
            "package_key": str(row["package_key"]),
            "package_name": str(row["package_name"]),
            "package_type": str(
                row.get("package_type") or "STRATEGY_DEFINITION_PACKAGE"
            ),
            "version_no": int(row["version_no"]),
            "version_label": str(row["version_label"]),
            "runtime_profile_key": str(row["runtime_profile_key"]),
            "status": str(row["status"]),
            "entries_paused": bool(row.get("entries_paused")),
            "run_id": row.get("run_id"),
            "symbol_override": row.get("symbol_override"),
            "symbol": symbol,
            "subscription_bindings": [
                {
                    key: binding[key]
                    for key in ("subscriptionId", "symbol", "stream", "timeframe")
                    if key in binding
                }
                for binding in subscription_bindings
            ],
            "runtime_state": runtime_state,
            "requires_deployment_update": self._deployment_requires_update(
                row,
                runtime_state=runtime_state,
                deployment_validation=deployment_validation,
            ),
            "created_at": self._stringify_datetime(row.get("created_at")),
            "updated_at": self._stringify_datetime(row.get("updated_at")),
            "started_at": self._stringify_datetime(row.get("started_at")),
            "stopped_at": self._stringify_datetime(row.get("stopped_at")),
            "last_heartbeat_at": self._stringify_datetime(row.get("last_heartbeat_at")),
            "deployment_type": str(row.get("deployment_type") or "FIXED_SYMBOL"),
            "one_shot_state": row.get("one_shot_state"),
            "screener_id": row.get("screener_id"),
            "assigned_symbol": row.get("assigned_symbol"),
        }

    @staticmethod
    def _deployment_requires_update(
        row: Mapping[str, Any],
        *,
        runtime_state: Mapping[str, Any],
        deployment_validation: Mapping[str, Any],
    ) -> bool:
        version_id = int(row.get("version_id") or 0)
        latest_version_id = int(row.get("latest_published_version_id") or 0)
        if latest_version_id and version_id != latest_version_id:
            return True
        latest_spec_hash = str(row.get("latest_spec_hash") or "").strip()
        applied_spec_hash = str(
            runtime_state.get("specHash")
            or deployment_validation.get("specHash")
            or ""
        ).strip()
        if latest_spec_hash and applied_spec_hash:
            return latest_spec_hash != applied_spec_hash
        blocking_error = runtime_state.get("runtimeBlockingError")
        return bool(
            isinstance(blocking_error, Mapping)
            and str(blocking_error.get("code") or "").strip()
            == "workflow_validation_failed"
        )

    @staticmethod
    def _resolve_deployment_summary_symbol(
        *,
        symbol_override: Any,
        runtime_override: Mapping[str, Any],
        deployment_validation: Mapping[str, Any],
        subscription_bindings: list[dict[str, Any]],
    ) -> str | None:
        candidates: list[Any] = [
            deployment_validation.get("assignedSymbol"),
            symbol_override,
            deployment_validation.get("symbolOverride"),
            runtime_override.get("symbol"),
            runtime_override.get("primary_symbol"),
        ]
        for binding in subscription_bindings:
            candidates.extend([binding.get("symbol"), binding.get("Symbol")])
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return None

    def _hydrate_runtime_event_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "package_id": int(row["package_id"]) if row.get("package_id") is not None else None,
            "version_id": int(row["version_id"]) if row.get("version_id") is not None else None,
            "deployment_id": int(row["deployment_id"]) if row.get("deployment_id") is not None else None,
            "run_id": row.get("run_id"),
            "event_scope": str(row["event_scope"]),
            "event_type": str(row["event_type"]),
            "event_name": str(row["event_name"]),
            "trace_type": row.get("trace_type"),
            "trace_id": row.get("trace_id"),
            "node_id": row.get("node_id"),
            "order_id": int(row["order_id"]) if row.get("order_id") is not None else None,
            "position_group_id": int(row["position_group_id"]) if row.get("position_group_id") is not None else None,
            "correlation_id": row.get("correlation_id"),
            "severity": str(row["severity"]),
            "payload": self._load_json(row.get("payload_json")),
            "occurred_at": self._stringify_datetime(row.get("occurred_at")),
        }

    def _hydrate_version_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "package_id": int(row["package_id"]),
            "package_key": str(row["package_key"]),
            "package_name": str(row["package_name"]),
            "version_no": int(row["version_no"]),
            "version_label": str(row["version_label"]),
            "state": str(row["state"]),
            "schema_version": str(row["schema_version"]),
            "spec_hash": str(row["spec_hash"]),
            "compiler_version": row.get("compiler_version"),
            "import_source": str(row["import_source"]),
            "import_bundle_hash": str(row["import_bundle_hash"]),
            "imported_at": self._stringify_datetime(row.get("imported_at")),
            "imported_by": row.get("imported_by"),
            "remote_workflow_id": row.get("remote_workflow_id"),
            "remote_package_key": row.get("remote_package_key"),
            "remote_version_label": row.get("remote_version_label"),
            "remote_published_at": self._stringify_datetime(row.get("remote_published_at")),
            "update_channel": row.get("update_channel"),
            "installed_from_release_uri": row.get("installed_from_release_uri"),
            "import_diagnostics": self._load_json(row.get("import_diagnostics_json")),
            "created_at": self._stringify_datetime(row.get("created_at")),
            "updated_at": self._stringify_datetime(row.get("updated_at")),
        }

    async def list_orders_for_spec(
        self,
        *,
        package_id: int | None = None,
        version_id: int | None = None,
        deployment_id: int | None = None,
        position_group_id: int | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        filled_only: bool = False,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not await self._table_exists("orders"):
            return []
        _available, conditions, params = await self._build_spec_order_filters(
            package_id=package_id,
            version_id=version_id,
            deployment_id=deployment_id,
            position_group_id=position_group_id,
            start_time=start_time,
            end_time=end_time,
            filled_only=filled_only,
        )
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = await self.fetch_all(
            f"""
            SELECT *
            FROM orders
            {where_sql}
            ORDER BY COALESCE(executed_at, updated_at, created_at) DESC, id DESC
            LIMIT ?
            OFFSET ?
            """,
            (*params, limit, offset),
        )
        return [dict(row) for row in rows]

    async def list_fills_for_order_ids(
        self,
        order_ids: list[int],
    ) -> list[dict[str, Any]]:
        """Read authoritative fills for an already-scoped set of order rows."""

        if not await self._table_exists("order_fills"):
            return []
        normalized_ids = sorted({int(order_id) for order_id in order_ids if int(order_id) > 0})
        if not normalized_ids:
            return []

        rows: list[dict[str, Any]] = []
        # Keep the query below conservative database placeholder limits.  Scope is
        # inherited from list_orders_for_spec; no unscoped fill scan is performed.
        for start in range(0, len(normalized_ids), 500):
            batch = normalized_ids[start : start + 500]
            placeholders = ", ".join("?" for _ in batch)
            batch_rows = await self.fetch_all(
                f"""
                SELECT *
                FROM order_fills
                WHERE order_id IN ({placeholders})
                ORDER BY fill_time ASC, id ASC
                """,
                tuple(batch),
            )
            rows.extend(dict(row) for row in batch_rows)
        return sorted(
            rows,
            key=lambda row: (
                self._stringify_datetime(row.get("fill_time")) or "",
                int(row.get("id") or 0),
            ),
        )

    async def find_latest_attributed_exit_order_for_spec(
        self,
        *,
        package_id: int | None,
        version_id: int | None,
        deployment_id: int | None,
        symbol: str,
        realized_loss_only: bool = False,
    ) -> dict[str, Any] | None:
        if not await self._table_exists("orders"):
            return None
        available, conditions, params = await self._build_spec_order_filters(
            package_id=package_id,
            version_id=version_id,
            deployment_id=deployment_id,
            filled_only=True,
        )
        normalized_symbol = str(symbol or "").strip().upper()
        if normalized_symbol:
            symbol_matches: list[str] = []
            if "symbol" in available:
                symbol_matches.append("UPPER(symbol) = ?")
                params.append(normalized_symbol)
            if "raw_payload" in available:
                symbol_matches.append("UPPER(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.symbol'))) = ?")
                params.append(normalized_symbol)
            if symbol_matches:
                conditions.append(f"({' OR '.join(symbol_matches)})")

        exit_matches: list[str] = []
        if "position_effect" in available:
            exit_matches.append("UPPER(COALESCE(position_effect, '')) IN ('CLOSE', 'REDUCE', 'REVERSE')")
        if "raw_payload" in available:
            exit_matches.extend(
                [
                    "UPPER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.position_effect')), '')) IN ('CLOSE', 'REDUCE', 'REVERSE')",
                    "UPPER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.positionEffect')), '')) IN ('CLOSE', 'REDUCE', 'REVERSE')",
                    "LOWER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.execution_kind')), '')) = 'exit'",
                    "LOWER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.metadata.execution_kind')), '')) = 'exit'",
                    "LOWER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.reduce_only')), '')) IN ('1', 'true', 'yes')",
                    "LOWER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.reduceOnly')), '')) IN ('1', 'true', 'yes')",
                    "LOWER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.close_position')), '')) IN ('1', 'true', 'yes')",
                    "LOWER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.closePosition')), '')) IN ('1', 'true', 'yes')",
                    "JSON_EXTRACT(raw_payload, '$.exit_id') IS NOT NULL",
                    "JSON_EXTRACT(raw_payload, '$.exitId') IS NOT NULL",
                ]
            )
        if exit_matches:
            conditions.append(f"({' OR '.join(exit_matches)})")
        if realized_loss_only:
            loss_matches: list[str] = []
            if "realized_pnl" in available:
                loss_matches.append("realized_pnl < 0")
            if "pnl" in available:
                loss_matches.append("pnl < 0")
            if "raw_payload" in available:
                loss_matches.extend(
                    [
                        "CAST(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.realized_pnl')) AS DECIMAL(24,8)) < 0",
                        "CAST(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.realizedPnl')) AS DECIMAL(24,8)) < 0",
                    ]
                )
            if not loss_matches:
                return None
            conditions.append(f"({' OR '.join(loss_matches)})")

        order_time_expr = "COALESCE(executed_at, updated_at, created_at)"
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        row = await self.fetch_one(
            f"""
            SELECT *
            FROM orders
            {where_sql}
            ORDER BY {order_time_expr} DESC, id DESC
            LIMIT 1
            """,
            tuple(params),
        )
        return dict(row) if row is not None else None

    async def count_orders_for_spec(
        self,
        *,
        package_id: int | None = None,
        version_id: int | None = None,
        deployment_id: int | None = None,
        position_group_id: int | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        filled_only: bool = False,
    ) -> int:
        if not await self._table_exists("orders"):
            return 0
        _available, conditions, params = await self._build_spec_order_filters(
            package_id=package_id,
            version_id=version_id,
            deployment_id=deployment_id,
            position_group_id=position_group_id,
            start_time=start_time,
            end_time=end_time,
            filled_only=filled_only,
        )
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        row = await self.fetch_one(
            f"""
            SELECT COUNT(*) AS total
            FROM orders
            {where_sql}
            """,
            tuple(params),
        )
        return int((row or {}).get("total") or 0)

    async def count_completed_trades_for_spec(
        self,
        *,
        package_id: int | None = None,
        version_id: int | None = None,
        deployment_id: int | None = None,
    ) -> int:
        if not await self._table_exists("position_groups"):
            return 0
        conditions = [
            "status = 'closed'",
            "closed_at IS NOT NULL",
            "entry_order_id IS NOT NULL",
            "exit_order_id IS NOT NULL",
        ]
        params: list[Any] = []
        if package_id is not None:
            conditions.append("package_id = ?")
            params.append(package_id)
        if version_id is not None:
            conditions.append("version_id = ?")
            params.append(version_id)
        if deployment_id is not None:
            conditions.append("deployment_id = ?")
            params.append(deployment_id)
        row = await self.fetch_one(
            f"""
            SELECT COUNT(*) AS total
            FROM position_groups
            WHERE {' AND '.join(conditions)}
            """,
            tuple(params),
        )
        return int((row or {}).get("total") or 0)

    async def count_entry_orders_for_spec(
        self,
        *,
        package_id: int | None = None,
        version_id: int | None = None,
        deployment_id: int | None = None,
        position_group_id: int | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        filled_only: bool = True,
    ) -> int:
        if not await self._table_exists("orders"):
            return 0
        available, conditions, params = await self._build_spec_order_filters(
            package_id=package_id,
            version_id=version_id,
            deployment_id=deployment_id,
            position_group_id=position_group_id,
            start_time=start_time,
            end_time=end_time,
            filled_only=filled_only,
        )
        entry_matches: list[str] = []
        if "intent_type" in available:
            entry_matches.append("UPPER(COALESCE(intent_type, '')) = 'ENTRY'")
        if "raw_payload" in available:
            entry_matches.append(
                "UPPER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.intentType')), '')) = 'ENTRY'"
            )
            entry_matches.append(
                "UPPER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.metadata.intentType')), '')) = 'ENTRY'"
            )
        if entry_matches:
            conditions.append(f"({' OR '.join(entry_matches)})")
        source_matches: list[str] = []
        if "order_source" in available:
            source_matches.append("LOWER(COALESCE(order_source, '')) = 'strategy'")
        if "source" in available:
            source_matches.append("LOWER(COALESCE(source, '')) = 'studio'")
        if "raw_payload" in available:
            source_matches.append(
                "LOWER(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.source')), '')) = 'studio'"
            )
        if source_matches:
            conditions.append(f"({' OR '.join(source_matches)})")
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        row = await self.fetch_one(
            f"""
            SELECT COUNT(*) AS total
            FROM orders
            {where_sql}
            """,
            tuple(params),
        )
        return int((row or {}).get("total") or 0)

    def _order_numeric_expr(self, available: set[str], column_name: str, *json_keys: str) -> str:
        expressions: list[str] = []
        if column_name in available:
            expressions.append(column_name)
        if "raw_payload" in available:
            expressions.extend(
                f"CAST(JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.{json_key}')) AS DECIMAL(24,8))"
                for json_key in json_keys
            )
        return f"COALESCE({', '.join(expressions)}, 0)" if expressions else "0"

    def _order_text_expr(self, available: set[str], column_name: str, *json_keys: str) -> str:
        expressions: list[str] = []
        if column_name in available:
            expressions.append(column_name)
        if "raw_payload" in available:
            expressions.extend(
                f"JSON_UNQUOTE(JSON_EXTRACT(raw_payload, '$.{json_key}'))"
                for json_key in json_keys
            )
        return f"COALESCE({', '.join(expressions)}, '')" if expressions else "''"

    async def summarize_orders_for_spec(
        self,
        *,
        package_id: int | None = None,
        version_id: int | None = None,
        deployment_id: int | None = None,
        position_group_id: int | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> dict[str, Any]:
        if not await self._table_exists("orders"):
            return {}
        available, conditions, params = await self._build_spec_order_filters(
            package_id=package_id,
            version_id=version_id,
            deployment_id=deployment_id,
            position_group_id=position_group_id,
            start_time=start_time,
            end_time=end_time,
        )
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        realized_expr = self._order_numeric_expr(available, "realized_pnl", "realized_pnl", "pnl")
        unrealized_expr = self._order_numeric_expr(available, "unrealized_pnl", "unrealized_pnl")
        commission_expr = self._order_numeric_expr(available, "commission", "commission")
        filled_quantity_expr = self._order_numeric_expr(available, "filled_quantity", "filled_quantity", "filledQuantity")
        status_expr = f"LOWER({self._order_text_expr(available, 'status', 'status')})"
        filled_condition = (
            f"({status_expr} IN ('filled', 'partially_filled', 'inactive') "
            f"OR {filled_quantity_expr} > 0)"
        )
        row = await self.fetch_one(
            f"""
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM({realized_expr}), 0) AS realized_pnl,
                COALESCE(SUM({unrealized_expr}), 0) AS unrealized_pnl,
                COALESCE(SUM({commission_expr}), 0) AS commission,
                COALESCE(SUM(CASE WHEN {filled_quantity_expr} > 0 THEN 1 ELSE 0 END), 0) AS trade_count,
                COALESCE(SUM(CASE WHEN {filled_condition} THEN 1 ELSE 0 END), 0) AS filled_order_count,
                COALESCE(SUM(CASE WHEN {realized_expr} > 0 THEN 1 ELSE 0 END), 0) AS winning_order_count,
                COALESCE(SUM(CASE WHEN {realized_expr} < 0 THEN 1 ELSE 0 END), 0) AS losing_order_count,
                COALESCE(SUM(CASE WHEN {realized_expr} > 0 THEN {realized_expr} ELSE 0 END), 0) AS gross_profit,
                COALESCE(SUM(CASE WHEN {realized_expr} < 0 THEN ABS({realized_expr}) ELSE 0 END), 0) AS gross_loss
            FROM orders
            {where_sql}
            """,
            tuple(params),
        )
        return dict(row or {})

    async def list_order_performance_days(
        self,
        *,
        package_id: int | None = None,
        version_id: int | None = None,
        deployment_id: int | None = None,
        position_group_id: int | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> list[dict[str, Any]]:
        if not await self._table_exists("orders"):
            return []
        available, conditions, params = await self._build_spec_order_filters(
            package_id=package_id,
            version_id=version_id,
            deployment_id=deployment_id,
            position_group_id=position_group_id,
            start_time=start_time,
            end_time=end_time,
        )
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        realized_expr = self._order_numeric_expr(available, "realized_pnl", "realized_pnl", "pnl")
        unrealized_expr = self._order_numeric_expr(available, "unrealized_pnl", "unrealized_pnl")
        commission_expr = self._order_numeric_expr(available, "commission", "commission")
        filled_quantity_expr = self._order_numeric_expr(available, "filled_quantity", "filled_quantity", "filledQuantity")
        order_time_expr = "COALESCE(executed_at, updated_at, created_at)"
        rows = await self.fetch_all(
            f"""
            SELECT
                DATE({order_time_expr}) AS day_key,
                COALESCE(SUM({realized_expr}), 0) AS realized_pnl,
                COALESCE(SUM({unrealized_expr}), 0) AS unrealized_pnl,
                COALESCE(SUM({commission_expr}), 0) AS commission,
                COALESCE(SUM(CASE WHEN {filled_quantity_expr} > 0 THEN 1 ELSE 0 END), 0) AS trade_count
            FROM orders
            {where_sql}
            GROUP BY DATE({order_time_expr})
            ORDER BY DATE({order_time_expr}) ASC
            """,
            tuple(params),
        )
        return [dict(row) for row in rows]

    async def list_position_groups(
        self,
        *,
        package_id: int | None = None,
        version_id: int | None = None,
        deployment_id: int | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        if not await self._table_exists("position_groups"):
            return []
        conditions: list[str] = []
        params: list[Any] = []
        if package_id is not None:
            conditions.append("package_id = ?")
            params.append(package_id)
        if version_id is not None:
            conditions.append("version_id = ?")
            params.append(version_id)
        if deployment_id is not None:
            conditions.append("deployment_id = ?")
            params.append(deployment_id)
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = await self.fetch_all(
            f"""
            SELECT *
            FROM position_groups
            {where_sql}
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
            (*params, limit),
        )
        return [self._hydrate_position_group_row(row) for row in rows]

    async def get_position_group_by_key(self, group_key: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT *
            FROM position_groups
            WHERE group_key = ?
            LIMIT 1
            """,
            (group_key,),
        )
        return None if row is None else self._hydrate_position_group_row(row)

    async def get_active_position_group_for_deployment_symbol(
        self,
        *,
        deployment_id: int,
        symbol: str,
    ) -> dict[str, Any] | None:
        row = await self.fetch_one(
            """
            SELECT *
            FROM position_groups
            WHERE deployment_id = ?
              AND UPPER(underlying_symbol) = UPPER(?)
              AND status IN ('pending', 'open')
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (deployment_id, symbol),
        )
        return None if row is None else self._hydrate_position_group_row(row)

    async def create_position_group(
        self,
        *,
        group_key: str,
        package_id: int,
        version_id: int,
        deployment_id: int,
        symbol: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = await self._execute_change(
            """
            INSERT INTO position_groups (
                group_key,
                package_id,
                version_id,
                deployment_id,
                underlying_symbol,
                metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                group_key,
                package_id,
                version_id,
                deployment_id,
                symbol,
                self._dump_json(metadata or {}),
            ),
            change_deployment_id=deployment_id,
        )
        position_group_id = int(result.lastrowid or 0)
        row = await self.fetch_one(
            "SELECT * FROM position_groups WHERE id = ?",
            (position_group_id,),
        )
        if row is None:
            raise RuntimeError("position group disappeared after create")
        return self._hydrate_position_group_row(row)

    async def update_position_group_snapshot(
        self,
        position_group_id: int,
        *,
        status: str,
        net_quantity: float | None,
        realized_pnl: float | None,
        unrealized_pnl: float | None,
        entry_order_id: int | None = None,
        exit_order_id: int | None = None,
        metadata: dict[str, Any] | None = None,
        close_group: bool = False,
    ) -> dict[str, Any] | None:
        identity = await self.fetch_one("SELECT deployment_id FROM position_groups WHERE id = ?", (position_group_id,))
        changed_deployment_id = None if identity is None else int(identity["deployment_id"])
        await self._execute_change(
            """
            UPDATE position_groups
            SET status = ?,
                net_quantity = ?,
                realized_pnl = ?,
                unrealized_pnl = ?,
                entry_order_id = COALESCE(?, entry_order_id),
                exit_order_id = COALESCE(?, exit_order_id),
                metadata_json = ?,
                closed_at = CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE closed_at END,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                status,
                net_quantity,
                realized_pnl,
                unrealized_pnl,
                entry_order_id,
                exit_order_id,
                self._dump_json(metadata or {}),
                1 if close_group else 0,
                position_group_id,
            ),
            change_deployment_id=changed_deployment_id,
        )
        row = await self.fetch_one(
            "SELECT * FROM position_groups WHERE id = ?",
            (position_group_id,),
        )
        return None if row is None else self._hydrate_position_group_row(row)

    def _hydrate_position_group_row(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "position_group_id": int(row["id"]),
            "package_id": int(row["package_id"]),
            "version_id": int(row["version_id"]),
            "deployment_id": int(row["deployment_id"]),
            "group_key": row.get("group_key"),
            "symbol": str(row.get("underlying_symbol") or ""),
            "status": str(row.get("status") or "open"),
            "net_quantity": self._coerce_float(row.get("net_quantity")),
            "realized_pnl": self._coerce_float(row.get("realized_pnl")),
            "unrealized_pnl": self._coerce_float(row.get("unrealized_pnl")),
            "entry_order_id": (
                int(row["entry_order_id"])
                if row.get("entry_order_id") is not None
                else None
            ),
            "exit_order_id": (
                int(row["exit_order_id"])
                if row.get("exit_order_id") is not None
                else None
            ),
            "opened_at": self._stringify_datetime(row.get("opened_at")),
            "closed_at": self._stringify_datetime(row.get("closed_at")),
            "metadata": self._load_json(row.get("metadata_json")) or {},
        }

    @staticmethod
    def _clean_text(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _dump_json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _load_json(value: Any) -> dict[str, Any]:
        if value is None:
            return {}
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except ValueError:
                return {}
            return dict(parsed) if isinstance(parsed, dict) else {}
        return {}

    @staticmethod
    def _load_json_object(value: Any) -> dict[str, Any]:
        return StrategySpecRepository._load_json(value)

    @staticmethod
    def _load_json_list(value: Any) -> list[dict[str, Any]]:
        if value is None:
            return []
        if isinstance(value, list):
            return [dict(item) for item in value if isinstance(item, dict)]
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except ValueError:
                return []
            if isinstance(parsed, list):
                return [dict(item) for item in parsed if isinstance(item, dict)]
        return []

    @staticmethod
    def _parse_utc_datetime(value: str | None) -> str | None:
        if not value:
            return None
        normalized = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _stringify_datetime(value: Any) -> str | None:
        if value is None:
            return None
        parsed: datetime | None = None
        if isinstance(value, datetime):
            parsed = value
        else:
            text = str(value).strip()
            if not text:
                return None
            normalized = text.replace(" ", "T")
            try:
                parsed = datetime.fromisoformat(normalized)
            except ValueError:
                return text
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.astimezone(timezone.utc)
        return parsed.isoformat()

    @staticmethod
    def _format_datetime(value: datetime) -> str:
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _coerce_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
