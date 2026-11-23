"""MariaDB repository for installed adapter types and broker account profiles."""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Mapping, Sequence

from ati_shared_sdk.database import BaseRepository
from sqlalchemy.exc import OperationalError

from .account_models import (
    AdapterType,
    BrokerProfile,
    DailyEquity,
    EquitySource,
    FundSnapshot,
    ManagementMode,
    ProfileLifecycle,
    ReleaseTier,
)
from .equity_ledger import apply_snapshot, first_daily_equity


def _json(value: Any, default: Any) -> Any:
    if value in (None, "", b""):
        return default
    if isinstance(value, (dict, list)):
        return value
    parsed = json.loads(value)
    return parsed


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return (
            value.replace(tzinfo=timezone.utc)
            if value.tzinfo is None
            else value.astimezone(timezone.utc)
        )
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (
        parsed.replace(tzinfo=timezone.utc)
        if parsed.tzinfo is None
        else parsed.astimezone(timezone.utc)
    )


def _db_time(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


class BrokerAccountRepository(BaseRepository):
    _TRANSIENT_MYSQL_ERROR_CODES = {
        1047,  # server is shutting down
        1158,
        1159,
        1160,
        1161,  # network read/write failures
        1205,  # lock wait timeout
        1213,  # deadlock
        2006,  # server has gone away
        2013,  # lost connection during query
    }

    def __init__(self, session_factory: Any, retry_policy: Any | None = None) -> None:
        super().__init__(session_factory, retry_policy)
        # IB account callbacks may overlap after a reconnect or explicit refresh.
        # Keep the three-table snapshot transaction single-writer within this
        # runner so those callbacks cannot deadlock each other.
        self._fund_snapshot_lock = asyncio.Lock()

    async def mark_uninstalled_adapter_types_unavailable(
        self, installed_adapter_types: Sequence[str]
    ) -> None:
        installed = tuple(dict.fromkeys(str(value) for value in installed_adapter_types))
        if not installed:
            await self.execute(
                "UPDATE broker_adapter_types SET available = 0, updated_at = UTC_TIMESTAMP(6)"
            )
            return
        placeholders = ", ".join("?" for _ in installed)
        await self.execute(
            "UPDATE broker_adapter_types SET available = 0, updated_at = UTC_TIMESTAMP(6) "
            f"WHERE adapter_type NOT IN ({placeholders})",
            installed,
        )

    async def list_adapter_types(self, *, available_only: bool = False) -> list[AdapterType]:
        sql = "SELECT * FROM broker_adapter_types"
        if available_only:
            sql += " WHERE available = 1"
        sql += " ORDER BY display_name, adapter_type"
        return [self._adapter_type(row) for row in await self.fetch_all(sql)]

    async def get_adapter_type(self, adapter_type: str) -> AdapterType | None:
        row = await self.fetch_one(
            "SELECT * FROM broker_adapter_types WHERE adapter_type = ?", (adapter_type,)
        )
        return self._adapter_type(row) if row else None

    async def seed_adapter_type(self, value: AdapterType) -> None:
        await self.execute(
            """
            INSERT INTO broker_adapter_types (
                adapter_type, display_name, installed_version, protocol_version,
                management_mode, release_tier, config_schema_version,
                config_schema_json, ui_schema_json, capabilities_json, available,
                installed_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))
            ON DUPLICATE KEY UPDATE
                display_name = VALUES(display_name),
                installed_version = VALUES(installed_version),
                protocol_version = VALUES(protocol_version),
                management_mode = VALUES(management_mode),
                release_tier = VALUES(release_tier),
                config_schema_version = VALUES(config_schema_version),
                config_schema_json = VALUES(config_schema_json),
                ui_schema_json = VALUES(ui_schema_json),
                capabilities_json = VALUES(capabilities_json),
                available = VALUES(available), updated_at = UTC_TIMESTAMP(6)
            """,
            (
                value.adapter_type,
                value.display_name,
                value.installed_version,
                value.protocol_version,
                value.management_mode.value,
                value.release_tier.value,
                value.config_schema_version,
                _dump(dict(value.config_schema)),
                _dump(dict(value.ui_schema)),
                _dump(dict(value.capabilities)),
                value.available,
            ),
        )

    async def list_profiles(self, *, include_deleted: bool = False) -> list[BrokerProfile]:
        sql = "SELECT * FROM broker_adapter_profiles"
        if not include_deleted:
            sql += " WHERE deleted_at IS NULL"
        sql += " ORDER BY created_at, profile_id"
        return [self._profile(row) for row in await self.fetch_all(sql)]

    async def get_profile(self, profile_id: str, *, for_update: bool = False) -> BrokerProfile | None:
        sql = "SELECT * FROM broker_adapter_profiles WHERE profile_id = ? AND deleted_at IS NULL"
        if for_update:
            sql += " FOR UPDATE"
        row = await self.fetch_one(sql, (profile_id,))
        return self._profile(row) if row else None

    async def get_profile_by_uuid(self, profile_uuid: str) -> BrokerProfile | None:
        row = await self.fetch_one(
            "SELECT * FROM broker_adapter_profiles WHERE id = ?", (profile_uuid,)
        )
        return self._profile(row) if row else None

    async def claim_operation(
        self,
        *,
        operation_type: str,
        profile_uuid: str | None,
        idempotency_key: str,
        actor: str,
        correlation_id: str | None,
        previous_revision: int | None = None,
        target_revision: int | None = None,
        request_hash: str | None = None,
    ) -> tuple[Mapping[str, Any], bool]:
        operation_id = str(uuid4())
        result = await self.execute(
            """
            INSERT IGNORE INTO broker_profile_operations (
                operation_id, operation_type, profile_id, status, step,
                idempotency_key, actor, correlation_id, previous_revision,
                target_revision, recovery_json, created_at, updated_at
            ) VALUES (?, ?, ?, 'running', 'accepted', ?, ?, ?, ?, ?, ?, UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))
            """,
            (
                operation_id,
                operation_type,
                profile_uuid,
                idempotency_key,
                actor,
                correlation_id,
                previous_revision,
                target_revision,
                _dump({"request_hash": request_hash}) if request_hash else None,
            ),
        )
        row = await self.fetch_one(
            "SELECT * FROM broker_profile_operations WHERE idempotency_key = ?",
            (idempotency_key,),
        )
        if row is None:
            raise RuntimeError("failed to persist broker profile operation")
        return row, bool(result.rowcount)

    async def commit_option_fee_configuration(
        self, *, operation_id: str, profile_id: str, expected_revision: int,
        config: Mapping[str, Any], config_fingerprint: str, updated_by: str,
    ) -> bool:
        """The fee CAS and its completion receipt share one durable transaction.

        The already-persisted exact request may resume after a crash before this
        transaction. A rollback leaves it running, never a guessed success.
        """
        async with self.session_factory() as session:
            try:
                operation = (await session.execute(
                    "SELECT status FROM broker_profile_operations WHERE operation_id = ? FOR UPDATE",
                    (operation_id,),
                )).mappings().first()
                if operation is None:
                    raise RuntimeError("Fee operation is unavailable")
                if operation["status"] == "completed":
                    await session.commit()
                    return True
                if operation["status"] != "running":
                    await session.rollback()
                    return False
                result = await session.execute("""UPDATE broker_adapter_profiles SET
                    config_json = ?, config_fingerprint = ?, updated_by = ?,
                    connection_revision = COALESCE(connection_revision, revision),
                    revision = revision + 1, updated_at = UTC_TIMESTAMP(6)
                    WHERE profile_id = ? AND revision = ? AND deleted_at IS NULL""",
                    (_dump(dict(config)), config_fingerprint, updated_by, profile_id, expected_revision))
                if not result.rowcount:
                    await session.rollback()
                    return False
                await session.execute("""UPDATE broker_profile_operations SET
                    status = 'completed', step = 'completed', target_revision = ?,
                    completed_at = UTC_TIMESTAMP(6), updated_at = UTC_TIMESTAMP(6)
                    WHERE operation_id = ? AND status = 'running'""",
                    (expected_revision + 1, operation_id))
                await session.commit()
                return True
            except BaseException:
                await session.rollback()
                raise

    async def complete_operation(self, operation_id: str, *, target_revision: int | None) -> None:
        await self.execute(
            """
            UPDATE broker_profile_operations SET status = 'completed', step = 'completed',
                target_revision = ?, completed_at = UTC_TIMESTAMP(6), updated_at = UTC_TIMESTAMP(6)
            WHERE operation_id = ?
            """,
            (target_revision, operation_id),
        )

    async def attach_operation_profile(self, operation_id: str, profile_uuid: str) -> None:
        await self.execute(
            "UPDATE broker_profile_operations SET profile_id = ?, updated_at = UTC_TIMESTAMP(6) WHERE operation_id = ?",
            (profile_uuid, operation_id),
        )

    async def fail_operation(self, operation_id: str, *, code: str, message: str, only_running: bool = False) -> None:
        await self.execute(
            """
            UPDATE broker_profile_operations SET status = 'failed', step = 'failed',
                error_code = ?, secret_free_error_message = ?, completed_at = UTC_TIMESTAMP(6),
                updated_at = UTC_TIMESTAMP(6) WHERE operation_id = ?
                AND (? = 0 OR status = 'running')
            """,
            (code, message, operation_id, only_running),
        )

    async def get_operation(self, operation_id: str) -> Mapping[str, Any] | None:
        return await self.fetch_one(
            "SELECT * FROM broker_profile_operations WHERE operation_id = ?", (operation_id,)
        )

    async def get_operation_by_idempotency_key(
        self, idempotency_key: str
    ) -> Mapping[str, Any] | None:
        return await self.fetch_one(
            "SELECT * FROM broker_profile_operations WHERE idempotency_key = ?",
            (idempotency_key,),
        )

    async def insert_profile(self, profile: BrokerProfile) -> None:
        async with self.session_factory() as session:
            # A transaction lock plus the singleton guard column in
            # the schema protects deployment-managed adapter types.
            await session.execute(
                "SELECT adapter_type FROM broker_adapter_types WHERE adapter_type = ? FOR UPDATE",
                (profile.adapter_type,),
            )
            await session.execute(
                """
                INSERT INTO broker_adapter_profiles (
                    id, profile_id, adapter_type, display_name, environment,
                    management_mode, enabled, lifecycle_status, configuration_status,
                    diagnostic_codes_json, config_schema_version, config_json,
                    config_fingerprint, current_broker_account_id, revision, connection_revision,
                    created_by, updated_by, created_at, updated_at, deleted_at,
                    singleton_adapter_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile.id,
                    profile.profile_id,
                    profile.adapter_type,
                    profile.display_name,
                    profile.environment,
                    profile.management_mode.value,
                    profile.enabled,
                    profile.lifecycle_status.value,
                    profile.configuration_status,
                    _dump(list(profile.diagnostic_codes)),
                    profile.config_schema_version,
                    _dump(dict(profile.config)),
                    profile.config_fingerprint,
                    profile.current_broker_account_id,
                    profile.revision,
                    profile.effective_connection_revision,
                    profile.created_by,
                    profile.updated_by,
                    _db_time(profile.created_at),
                    _db_time(profile.updated_at),
                    _db_time(profile.deleted_at) if profile.deleted_at else None,
                    (
                        profile.adapter_type
                        if profile.management_mode is ManagementMode.DEPLOYMENT_SINGLETON
                        and profile.deleted_at is None
                        else None
                    ),
                ),
            )
            await session.commit()

    async def update_profile(
        self,
        profile_id: str,
        *,
        expected_revision: int,
        display_name: str,
        enabled: bool,
        lifecycle_status: ProfileLifecycle,
        configuration_status: str,
        diagnostic_codes: Sequence[str],
        config: Mapping[str, Any],
        config_fingerprint: str,
        updated_by: str,
        connection_changed: bool = True,
    ) -> bool:
        result = await self.execute(
            """
            UPDATE broker_adapter_profiles SET
                display_name = ?, enabled = ?, lifecycle_status = ?,
                configuration_status = ?, diagnostic_codes_json = ?, config_json = ?,
                config_fingerprint = ?, updated_by = ?,
                connection_revision = CASE WHEN ? THEN revision + 1 ELSE COALESCE(connection_revision, revision) END,
                revision = revision + 1,
                updated_at = UTC_TIMESTAMP(6)
            WHERE profile_id = ? AND revision = ? AND deleted_at IS NULL
            """,
            (
                display_name,
                enabled,
                lifecycle_status.value,
                configuration_status,
                _dump(list(diagnostic_codes)),
                _dump(dict(config)),
                config_fingerprint,
                updated_by,
                connection_changed,
                profile_id,
                expected_revision,
            ),
        )
        return bool(result.rowcount)

    async def soft_delete_profile(
        self, profile_id: str, *, expected_revision: int, updated_by: str
    ) -> bool:
        result = await self.execute(
            """
            UPDATE broker_adapter_profiles SET enabled = 0, lifecycle_status = 'deleted',
                deleted_at = UTC_TIMESTAMP(6), updated_at = UTC_TIMESTAMP(6),
                singleton_adapter_type = NULL, updated_by = ?, revision = revision + 1
            WHERE profile_id = ? AND revision = ? AND deleted_at IS NULL
            """,
            (updated_by, profile_id, expected_revision),
        )
        return bool(result.rowcount)

    async def ensure_profile_connection_storage(self) -> None:
        """Add the native connection fence without changing any historical revision."""
        await self.execute("""ALTER TABLE broker_adapter_profiles
            ADD COLUMN IF NOT EXISTS connection_revision BIGINT NULL""")
        # Backfill the authentic pre-fee revision once; later metadata edits retain it.
        await self.execute("""UPDATE broker_adapter_profiles
            SET connection_revision = revision WHERE connection_revision IS NULL""")

    async def ensure_account_storage(self) -> None:
        """Upgrade existing installations without keys or destructive history edits."""
        await self.ensure_profile_connection_storage()
        await self.execute("""ALTER TABLE broker_accounts
            ADD COLUMN IF NOT EXISTS broker_account_ref VARCHAR(191) NULL""")
        # Existing profile environment is only a connection configuration hint.
        # Never relabel historical ledgers from that hint during migration.
        await self.execute("""ALTER TABLE broker_accounts
            ADD COLUMN IF NOT EXISTS environment VARCHAR(16) NOT NULL DEFAULT 'UNKNOWN',
            ADD COLUMN IF NOT EXISTS environment_source VARCHAR(32) NOT NULL DEFAULT 'UNKNOWN'""")
        await self.execute("""CREATE TABLE IF NOT EXISTS broker_adapter_profile_credentials (
            profile_id CHAR(36) NOT NULL PRIMARY KEY,
            secrets_json JSON NOT NULL,
            updated_by VARCHAR(191) NOT NULL,
            updated_at DATETIME(6) NOT NULL,
            CONSTRAINT fk_broker_profile_credentials_profile FOREIGN KEY (profile_id)
                REFERENCES broker_adapter_profiles(id) ON DELETE CASCADE ON UPDATE CASCADE
        )""")

    async def get_profile_secrets(self, profile_uuid: str) -> dict[str, Any] | None:
        row = await self.fetch_one(
            "SELECT secrets_json FROM broker_adapter_profile_credentials WHERE profile_id = ?",
            (profile_uuid,),
        )
        return dict(_json(row["secrets_json"], {})) if row else None

    async def put_profile_secrets(
        self, profile_uuid: str, secrets: Mapping[str, Any], *, updated_by: str
    ) -> None:
        await self.execute(
            """INSERT INTO broker_adapter_profile_credentials
                (profile_id, secrets_json, updated_by, updated_at)
                VALUES (?, ?, ?, UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE secrets_json = VALUES(secrets_json),
                    updated_by = VALUES(updated_by), updated_at = UTC_TIMESTAMP(6)""",
            (profile_uuid, _dump(dict(secrets)), updated_by),
        )

    async def clear_profile_secrets(self, profile_uuid: str) -> None:
        await self.execute(
            "DELETE FROM broker_adapter_profile_credentials WHERE profile_id = ?", (profile_uuid,)
        )

    async def bind_broker_account(
        self,
        *,
        account_id: str,
        profile: BrokerProfile,
        account_ref: str,
        account_hash: str,
        masked: str,
        currency: str,
        updated_by: str,
    ) -> bool:
        async with self.session_factory() as session:
            current = (await session.execute(
                "SELECT revision FROM broker_adapter_profiles WHERE id = ? AND deleted_at IS NULL FOR UPDATE",
                (profile.id,),
            )).mappings().first()
            if current is None or current["revision"] != profile.revision:
                await session.rollback()
                return False
            existing = (await session.execute(
                "SELECT id, deleted_at FROM broker_accounts WHERE profile_id = ? "
                "AND (broker_account_ref_hash = ? OR broker_account_ref = ?) FOR UPDATE",
                (profile.id, account_hash, account_ref),
            )).mappings().first()
            if existing is not None:
                if existing["deleted_at"] is not None:
                    raise ValueError("Cannot register a deleted broker account")
                account_id = str(existing["id"])
            await session.execute(
                """INSERT INTO broker_accounts (
                    id, profile_id, broker_account_ref, broker_account_ref_hash,
                    broker_account_masked, base_currency, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE broker_account_ref = VALUES(broker_account_ref),
                    broker_account_masked = VALUES(broker_account_masked),
                    base_currency = VALUES(base_currency), status = 'active', updated_at = UTC_TIMESTAMP(6)""",
                (account_id, profile.id, account_ref, account_hash, masked, currency),
            )
            result = await session.execute(
                """
                UPDATE broker_adapter_profiles SET current_broker_account_id = ?,
                    lifecycle_status = 'ready', configuration_status = 'valid',
                    diagnostic_codes_json = JSON_ARRAY(), connection_revision = revision + 1, revision = revision + 1,
                    updated_by = ?, updated_at = UTC_TIMESTAMP(6)
                WHERE id = ? AND revision = ? AND deleted_at IS NULL
                """,
                (account_id, updated_by, profile.id, profile.revision),
            )
            if not result.rowcount:
                await session.rollback()
                return False
            await session.commit()
            return True

    async def replace_deployment_binding(
        self,
        *,
        account_id: str,
        profile: BrokerProfile,
        account_ref: str,
        account_hash: str,
        masked: str,
        currency: str,
        updated_by: str,
    ) -> str:
        async with self.session_factory() as session:
            existing_result = await session.execute(
                "SELECT id FROM broker_accounts WHERE profile_id = ? "
                "AND broker_account_ref_hash = ? AND deleted_at IS NULL FOR UPDATE",
                (profile.id, account_hash),
            )
            existing = existing_result.mappings().first()
            effective_account_id = str(existing["id"]) if existing else account_id
            await session.execute(
                """
                UPDATE broker_accounts SET status = 'disabled', updated_at = UTC_TIMESTAMP(6)
                WHERE profile_id = ? AND deleted_at IS NULL
                """,
                (profile.id,),
            )
            await session.execute(
                """
                INSERT INTO broker_accounts (
                    id, profile_id, broker_account_ref, broker_account_ref_hash,
                    broker_account_masked, base_currency, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))
                ON DUPLICATE KEY UPDATE broker_account_ref = VALUES(broker_account_ref),
                    broker_account_masked = VALUES(broker_account_masked),
                    base_currency = VALUES(base_currency), status = 'active',
                    updated_at = UTC_TIMESTAMP(6)
                """,
                (
                    effective_account_id,
                    profile.id,
                    account_ref,
                    account_hash,
                    masked,
                    currency,
                ),
            )
            await session.execute(
                """
                UPDATE broker_adapter_profiles SET current_broker_account_id = ?,
                    lifecycle_status = 'ready', configuration_status = 'valid',
                    diagnostic_codes_json = JSON_ARRAY(), connection_revision = revision + 1, revision = revision + 1,
                    updated_by = ?, updated_at = UTC_TIMESTAMP(6)
                WHERE id = ? AND management_mode = 'deployment_singleton' AND deleted_at IS NULL
                """,
                (effective_account_id, updated_by, profile.id),
            )
            await session.commit()
            return effective_account_id

    async def mark_profile_ready(self, profile_id: str, *, expected_revision: int, updated_by: str) -> bool:
        result = await self.execute(
            """
            UPDATE broker_adapter_profiles SET lifecycle_status = 'ready',
                configuration_status = 'valid', diagnostic_codes_json = JSON_ARRAY(),
                revision = revision + 1, updated_by = ?, updated_at = UTC_TIMESTAMP(6)
            WHERE profile_id = ? AND revision = ? AND deleted_at IS NULL
            """,
            (updated_by, profile_id, expected_revision),
        )
        return bool(result.rowcount)

    async def account_view(self, account_id: str) -> Mapping[str, Any] | None:
        return await self.fetch_one(
            "SELECT * FROM broker_accounts WHERE id = ? AND deleted_at IS NULL", (account_id,)
        )

    async def performance_account_view(self, account_id: str) -> Mapping[str, Any] | None:
        """Raw execution history is keyed by adapter/native ref, not logical ID."""
        return await self.fetch_one(
            """SELECT a.*, NOT EXISTS (
                SELECT 1 FROM broker_accounts other
                JOIN broker_adapter_profiles other_profile ON other_profile.id = other.profile_id
                WHERE other_profile.adapter_type = p.adapter_type AND other.id <> a.id
                  AND (other.broker_account_ref_hash = a.broker_account_ref_hash
                       OR other.broker_account_ref = a.broker_account_ref)
            ) AS performance_ref_unique
            FROM broker_accounts a JOIN broker_adapter_profiles p ON p.id = a.profile_id
            WHERE a.id = ? AND a.deleted_at IS NULL AND p.deleted_at IS NULL""", (account_id,)
        )

    async def list_profile_accounts(self, profile_uuid: str) -> list[Mapping[str, Any]]:
        return list(await self.fetch_all(
            "SELECT * FROM broker_accounts WHERE profile_id = ? AND deleted_at IS NULL ORDER BY created_at, id",
            (profile_uuid,),
        ))

    async def register_observed_account(
        self, *, profile: BrokerProfile, account_ref: str, account_hash: str,
        masked: str, environment: str, actor: str,
    ) -> str:
        """Register a confirmed mapping without switching execution or moving funds."""
        if environment not in {"PAPER", "LIVE"}:
            raise ValueError("Account environment must be explicitly PAPER or LIVE")
        async with self.session_factory() as session:
            current = (await session.execute(
                "SELECT revision FROM broker_adapter_profiles WHERE id = ? AND deleted_at IS NULL FOR UPDATE",
                (profile.id,),
            )).mappings().first()
            if current is None or current["revision"] != profile.revision:
                raise ValueError("Broker profile revision changed")
            existing = (await session.execute(
                "SELECT * FROM broker_accounts WHERE profile_id = ? AND broker_account_ref_hash = ? FOR UPDATE",
                (profile.id, account_hash),
            )).mappings().first()
            if existing and existing.get("deleted_at") is not None:
                raise ValueError("Deleted account history cannot be restored by registration")
            if (existing and existing.get("environment_source") == "USER_CONFIRMED"
                    and existing.get("environment") != environment):
                raise ValueError("A confirmed account environment cannot be relabelled")
            account_id = str(existing["id"]) if existing else str(uuid4())
            if existing:
                await session.execute(
                    "UPDATE broker_accounts SET environment = ?, environment_source = 'USER_CONFIRMED', "
                    "updated_at = UTC_TIMESTAMP(6) WHERE id = ?",
                    (environment, account_id),
                )
            else:
                await session.execute(
                    "INSERT INTO broker_accounts (id, profile_id, broker_account_ref, broker_account_ref_hash, "
                    "broker_account_masked, environment, environment_source, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'USER_CONFIRMED', 'disabled', UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))",
                    (account_id, profile.id, account_ref, account_hash, masked, environment),
                )
            await session.execute(
                "UPDATE broker_adapter_profiles SET revision = revision + 1, updated_by = ?, "
                "updated_at = UTC_TIMESTAMP(6) WHERE id = ? AND revision = ?",
                (actor, profile.id, profile.revision),
            )
            await session.commit()
            return account_id

    async def account_with_profile(self, account_id: str) -> Mapping[str, Any] | None:
        return await self.fetch_one(
            """
            SELECT a.*, p.profile_id, p.adapter_type, p.display_name AS profile_display_name
            FROM broker_accounts a
            JOIN broker_adapter_profiles p ON p.id = a.profile_id
            WHERE a.id = ? AND a.deleted_at IS NULL AND p.deleted_at IS NULL
            """,
            (account_id,),
        )

    async def fund_state(self, account_id: str) -> Mapping[str, Any] | None:
        return await self.fetch_one(
            "SELECT * FROM broker_account_fund_state WHERE broker_account_id = ?", (account_id,)
        )

    async def mark_fund_state_stale(self, account_id: str) -> None:
        await self.execute(
            """
            UPDATE broker_account_fund_state SET quality = 'stale', updated_at = UTC_TIMESTAMP(6)
            WHERE broker_account_id = ? AND quality NOT IN ('invalid', 'stale')
            """,
            (account_id,),
        )

    async def list_equity(
        self, account_id: str, *, start_at: datetime | None = None, end_at: datetime | None = None
    ) -> list[Mapping[str, Any]]:
        clauses = ["broker_account_id = ?"]
        params: list[Any] = [account_id]
        if start_at is not None:
            clauses.append("broker_observed_at >= ?")
            params.append(_db_time(start_at))
        if end_at is not None:
            clauses.append("broker_observed_at < ?")
            params.append(_db_time(end_at))
        return await self.fetch_all(
            "SELECT * FROM broker_account_equity_snapshots WHERE "
            + " AND ".join(clauses)
            + " ORDER BY broker_observed_at, source_revision",
            params,
        )

    async def list_daily_equity(
        self,
        account_id: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[Mapping[str, Any]]:
        clauses = ["broker_account_id = ?"]
        params: list[Any] = [account_id]
        if start_date is not None:
            clauses.append("trading_date_ny >= ?")
            params.append(start_date)
        if end_date is not None:
            clauses.append("trading_date_ny <= ?")
            params.append(end_date)
        return await self.fetch_all(
            "SELECT * FROM broker_account_equity_daily WHERE "
            + " AND ".join(clauses)
            + " ORDER BY trading_date_ny",
            params,
        )

    async def record_fund_snapshot(self, account_id: str, snapshot: FundSnapshot) -> bool:
        """Persist a unique raw snapshot, latest state, and daily aggregate atomically."""

        async with self._fund_snapshot_lock:
            delays = self._retry_policy.delays()
            for attempt in range(len(delays) + 1):
                try:
                    return await self._record_fund_snapshot_once(account_id, snapshot)
                except OperationalError as exc:
                    error_code = self._mysql_error_code(exc)
                    if error_code not in self._TRANSIENT_MYSQL_ERROR_CODES or attempt >= len(delays):
                        raise
                    await asyncio.sleep(delays[attempt])
        raise AssertionError("fund snapshot retry loop exited unexpectedly")

    async def _record_fund_snapshot_once(
        self, account_id: str, snapshot: FundSnapshot
    ) -> bool:
        """Run one atomic persistence attempt; the caller owns retry policy."""

        async with self.session_factory() as session:
            result = await session.execute(
                """
                INSERT IGNORE INTO broker_account_equity_snapshots (
                    broker_account_id, equity, cash_balance, buying_power, available_funds,
                    maintenance_margin, initial_margin, unrealized_pnl, broker_daily_pnl,
                    net_cash_flow, currency, equity_source, broker_observed_at, received_at,
                    source_revision, quality, raw_schema_version, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, UTC_TIMESTAMP(6))
                """,
                (
                    account_id,
                    snapshot.equity,
                    snapshot.cash_balance,
                    snapshot.buying_power,
                    snapshot.available_funds,
                    snapshot.maintenance_margin,
                    snapshot.initial_margin,
                    snapshot.unrealized_pnl,
                    snapshot.broker_daily_pnl,
                    snapshot.net_cash_flow,
                    snapshot.currency,
                    snapshot.equity_source.value,
                    _db_time(snapshot.broker_observed_at),
                    _db_time(snapshot.received_at),
                    snapshot.source_revision,
                    snapshot.quality.value,
                    snapshot.raw_schema_version,
                ),
            )
            if not result.rowcount:
                await session.rollback()
                return False

            current_result = await session.execute(
                "SELECT * FROM broker_account_fund_state WHERE broker_account_id = ? FOR UPDATE",
                (account_id,),
            )
            current = current_result.mappings().first()
            if current is None or snapshot.source_revision > int(current["source_revision"]):
                await session.execute(
                    """
                    INSERT INTO broker_account_fund_state (
                        broker_account_id, equity, cash_balance, buying_power, available_funds,
                        maintenance_margin, initial_margin, unrealized_pnl, broker_daily_pnl,
                        currency, equity_source, broker_observed_at, received_at, source_revision,
                        quality, raw_schema_version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, UTC_TIMESTAMP(6))
                    ON DUPLICATE KEY UPDATE equity = VALUES(equity),
                        cash_balance = VALUES(cash_balance), buying_power = VALUES(buying_power),
                        available_funds = VALUES(available_funds),
                        maintenance_margin = VALUES(maintenance_margin),
                        initial_margin = VALUES(initial_margin), unrealized_pnl = VALUES(unrealized_pnl),
                        broker_daily_pnl = VALUES(broker_daily_pnl), currency = VALUES(currency),
                        equity_source = VALUES(equity_source), broker_observed_at = VALUES(broker_observed_at),
                        received_at = VALUES(received_at), source_revision = VALUES(source_revision),
                        quality = VALUES(quality), raw_schema_version = VALUES(raw_schema_version),
                        updated_at = UTC_TIMESTAMP(6)
                    """,
                    (
                        account_id,
                        snapshot.equity,
                        snapshot.cash_balance,
                        snapshot.buying_power,
                        snapshot.available_funds,
                        snapshot.maintenance_margin,
                        snapshot.initial_margin,
                        snapshot.unrealized_pnl,
                        snapshot.broker_daily_pnl,
                        snapshot.currency,
                        snapshot.equity_source.value,
                        _db_time(snapshot.broker_observed_at),
                        _db_time(snapshot.received_at),
                        snapshot.source_revision,
                        snapshot.quality.value,
                        snapshot.raw_schema_version,
                    ),
                )

            day = first_daily_equity(account_id, snapshot)
            daily_result = await session.execute(
                "SELECT * FROM broker_account_equity_daily WHERE broker_account_id = ? AND trading_date_ny = ? FOR UPDATE",
                (account_id, day.trading_date_ny),
            )
            existing = daily_result.mappings().first()
            if existing is not None:
                day = apply_snapshot(self._daily(existing), snapshot)
            await session.execute(self._daily_upsert_sql(), self._daily_params(day))
            await session.execute(
                "UPDATE broker_accounts SET last_snapshot_at = ?, updated_at = UTC_TIMESTAMP(6) WHERE id = ?",
                (_db_time(snapshot.broker_observed_at), account_id),
            )
            await session.commit()
            return True

    @staticmethod
    def _mysql_error_code(exc: OperationalError) -> int | None:
        original = getattr(exc, "orig", None)
        args = getattr(original, "args", ())
        if not args:
            return None
        try:
            return int(args[0])
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _adapter_type(row: Mapping[str, Any]) -> AdapterType:
        return AdapterType(
            adapter_type=str(row["adapter_type"]),
            display_name=str(row["display_name"]),
            installed_version=str(row["installed_version"]),
            protocol_version=str(row["protocol_version"]),
            management_mode=ManagementMode(str(row["management_mode"])),
            release_tier=ReleaseTier(str(row["release_tier"])),
            config_schema_version=str(row["config_schema_version"]),
            config_schema=_json(row.get("config_schema_json"), {}),
            ui_schema=_json(row.get("ui_schema_json"), {}),
            capabilities=_json(row.get("capabilities_json"), {}),
            available=bool(row["available"]),
        )

    @staticmethod
    def _profile(row: Mapping[str, Any]) -> BrokerProfile:
        return BrokerProfile(
            id=str(row["id"]),
            profile_id=str(row["profile_id"]),
            adapter_type=str(row["adapter_type"]),
            display_name=str(row["display_name"]),
            environment=str(row["environment"]),
            management_mode=ManagementMode(str(row["management_mode"])),
            enabled=bool(row["enabled"]),
            lifecycle_status=(ProfileLifecycle.READY if row["lifecycle_status"] == "validating"
                              else ProfileLifecycle(str(row["lifecycle_status"]))),
            configuration_status=str(row["configuration_status"]),
            diagnostic_codes=tuple(_json(row.get("diagnostic_codes_json"), [])),
            config_schema_version=str(row["config_schema_version"]),
            config=_json(row.get("config_json"), {}),
            config_fingerprint=str(row["config_fingerprint"]),
            current_broker_account_id=(
                str(row["current_broker_account_id"])
                if row.get("current_broker_account_id")
                else None
            ),
            revision=int(row["revision"]),
            connection_revision=(int(row["connection_revision"]) if row.get("connection_revision") is not None else None),
            created_by=str(row["created_by"]),
            updated_by=str(row["updated_by"]),
            created_at=_utc(row["created_at"]),
            updated_at=_utc(row["updated_at"]),
            deleted_at=_utc(row["deleted_at"]) if row.get("deleted_at") else None,
        )

    @staticmethod
    def _daily(row: Mapping[str, Any]) -> DailyEquity:
        return DailyEquity(
            broker_account_id=str(row["broker_account_id"]),
            trading_date_ny=(
                row["trading_date_ny"]
                if isinstance(row["trading_date_ny"], date)
                else date.fromisoformat(str(row["trading_date_ny"]))
            ),
            opening_equity=Decimal(str(row["opening_equity"])),
            peak_equity=Decimal(str(row["peak_equity"])),
            low_equity=Decimal(str(row["low_equity"])),
            latest_equity=Decimal(str(row["latest_equity"])),
            closing_equity=_decimal(row.get("closing_equity")),
            net_cash_flow=_decimal(row.get("net_cash_flow")),
            adjusted_equity_change=_decimal(row.get("adjusted_equity_change")),
            actual_daily_loss=_decimal(row.get("actual_daily_loss")),
            broker_daily_pnl=_decimal(row.get("broker_daily_pnl")),
            currency=str(row["currency"]),
            equity_source=EquitySource(str(row["equity_source"])),
            metric_quality=str(row["metric_quality"]),
            first_observed_at=_utc(row["first_observed_at"]),
            last_observed_at=_utc(row["last_observed_at"]),
            sample_count=int(row["sample_count"]),
            source_revision=int(row["source_revision"]),
        )

    @staticmethod
    def _daily_upsert_sql() -> str:
        return """
        INSERT INTO broker_account_equity_daily (
            broker_account_id, trading_date_ny, timezone, opening_equity, peak_equity,
            low_equity, latest_equity, closing_equity, net_cash_flow,
            adjusted_equity_change, actual_daily_loss, broker_daily_pnl, currency,
            equity_source, metric_quality, first_observed_at, last_observed_at,
            sample_count, source_revision, created_at, updated_at
        ) VALUES (?, ?, 'America/New_York', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))
        ON DUPLICATE KEY UPDATE opening_equity = VALUES(opening_equity),
            peak_equity = VALUES(peak_equity), low_equity = VALUES(low_equity),
            latest_equity = VALUES(latest_equity), closing_equity = VALUES(closing_equity),
            net_cash_flow = VALUES(net_cash_flow), adjusted_equity_change = VALUES(adjusted_equity_change),
            actual_daily_loss = VALUES(actual_daily_loss), broker_daily_pnl = VALUES(broker_daily_pnl),
            metric_quality = VALUES(metric_quality), first_observed_at = VALUES(first_observed_at),
            last_observed_at = VALUES(last_observed_at), sample_count = VALUES(sample_count),
            source_revision = VALUES(source_revision), updated_at = UTC_TIMESTAMP(6)
        """

    @staticmethod
    def _daily_params(day: DailyEquity) -> tuple[Any, ...]:
        return (
            day.broker_account_id,
            day.trading_date_ny,
            day.opening_equity,
            day.peak_equity,
            day.low_equity,
            day.latest_equity,
            day.closing_equity,
            day.net_cash_flow,
            day.adjusted_equity_change,
            day.actual_daily_loss,
            day.broker_daily_pnl,
            day.currency,
            day.equity_source.value,
            day.metric_quality,
            _db_time(day.first_observed_at),
            _db_time(day.last_observed_at),
            day.sample_count,
            day.source_revision,
        )

