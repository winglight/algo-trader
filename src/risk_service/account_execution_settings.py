"""Versioned per-account execution policy; no account records are seeded by reads."""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import WatchError

POLICY_SCHEMA = "account-risk-execution.v1"
KEYSPACE_MARKER = "risk:account-execution-settings:v1:keyspace"
BASELINE_REVISION_KEY = "risk:account-execution-settings:v1:expected-baseline-revision"
_FIELDS = ("trailing_cooldown_seconds", "exit_cooldown_seconds", "default_reduce_fraction")


class ExecutionSettingsError(Exception):
    """Store is invalid, unavailable or was changed since the user's read."""


class ExecutionSettingsConflict(ExecutionSettingsError):
    pass


class ExecutionValues(BaseModel):
    """Legacy values are displayed without silently clamping effective inputs."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    trailing_cooldown_seconds: float
    exit_cooldown_seconds: float
    default_reduce_fraction: float

    @classmethod
    def from_engine(cls, settings):
        return cls(**{field: getattr(settings, field) for field in _FIELDS})


class EditableExecutionValues(ExecutionValues):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    trailing_cooldown_seconds: float = Field(ge=0, le=86400)
    exit_cooldown_seconds: float = Field(ge=0, le=86400)
    default_reduce_fraction: float = Field(gt=0, le=1)


class ExecutionSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0, lt=2**53 - 1)
    expected_baseline_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    settings: EditableExecutionValues


class ExecutionSettingsRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["account-risk-execution.v1"] = POLICY_SCHEMA
    resource_version: int = Field(ge=1, lt=2**53)
    settings: EditableExecutionValues


class ExecutionSettingsView(BaseModel):
    broker_account_id: str
    schema_version: Literal["account-risk-execution.v1"] = POLICY_SCHEMA
    resource_version: int
    source: Literal["LEGACY_ENV", "ACCOUNT"]
    baseline_revision: str
    binding_status: Literal["VERIFIED", "UNAVAILABLE"] = "UNAVAILABLE"
    settings: ExecutionValues


class RiskExecutionBaseline(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    keyspace_marker: str = Field(pattern=r"^[0-9a-f]{32}$")
    settings: ExecutionValues

    @property
    def revision(self) -> str:
        data = json.dumps(
            {"schema_version": POLICY_SCHEMA, "settings": self.settings.model_dump()},
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()
        return hashlib.sha256(data).hexdigest()


def _record(raw):
    if raw is None:
        return None
    try:
        json_data = json.loads(raw)
        # Never accept documents with absent provenance through Pydantic defaults.
        if not isinstance(json_data, dict) or json_data.get("schema_version") != POLICY_SCHEMA:
            raise ValueError("invalid schema")
        return ExecutionSettingsRecord.model_validate(json_data)
    except (ValidationError, TypeError, ValueError) as exc:
        raise ExecutionSettingsError("ACCOUNT_RISK_EXECUTION_SETTINGS_INVALID") from exc


def execution_settings_key(broker_account_id: str) -> str:
    if not broker_account_id or broker_account_id != broker_account_id.strip() or len(broker_account_id) > 128:
        raise ExecutionSettingsError("ACCOUNT_RISK_EXECUTION_SCOPE_INVALID")
    return f"risk:broker_account:execution_settings:v1:{broker_account_id}"


def _marker_matches(raw, expected: str) -> bool:
    return raw == expected or raw == expected.encode()


class AccountExecutionSettingsStore:
    def __init__(self, redis):
        self.redis = redis

    async def read_record(self, broker_account_id: str):
        return _record(await self.redis.get(execution_settings_key(broker_account_id)))

    async def read_view(self, broker_account_id: str, baseline: RiskExecutionBaseline):
        marker, revision = await self.redis.mget(KEYSPACE_MARKER, BASELINE_REVISION_KEY)
        if not _marker_matches(marker, baseline.keyspace_marker) or not _marker_matches(revision, baseline.revision):
            raise ExecutionSettingsError("ACCOUNT_RISK_EXECUTION_STORE_UNAVAILABLE")
        record = await self.read_record(broker_account_id)
        return ExecutionSettingsView(
            broker_account_id=broker_account_id,
            resource_version=record.resource_version if record else 0,
            source="ACCOUNT" if record else "LEGACY_ENV",
            baseline_revision=baseline.revision,
            settings=record.settings if record else baseline.settings,
        )

    async def save(self, broker_account_id: str, update: ExecutionSettingsUpdate, baseline: RiskExecutionBaseline):
        key = execution_settings_key(broker_account_id)
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                await pipe.watch(key, KEYSPACE_MARKER, BASELINE_REVISION_KEY)
                marker, revision = await pipe.mget(KEYSPACE_MARKER, BASELINE_REVISION_KEY)
                if not _marker_matches(marker, baseline.keyspace_marker):
                    raise ExecutionSettingsError("ACCOUNT_RISK_EXECUTION_STORE_UNAVAILABLE")
                if not _marker_matches(revision, baseline.revision):
                    raise ExecutionSettingsConflict("VERSION_CONFLICT")
                if update.expected_version == 0 and update.expected_baseline_revision != baseline.revision:
                    raise ExecutionSettingsConflict("VERSION_CONFLICT")
                current = _record(await pipe.get(key))
                version = current.resource_version if current else 0
                if version != update.expected_version:
                    raise ExecutionSettingsConflict("VERSION_CONFLICT")
                record = ExecutionSettingsRecord(resource_version=version + 1, settings=update.settings)
                pipe.multi()
                pipe.set(key, record.model_dump_json())
                await pipe.execute()
        except WatchError as exc:
            raise ExecutionSettingsConflict("VERSION_CONFLICT") from exc
        return ExecutionSettingsView(broker_account_id=broker_account_id, resource_version=record.resource_version,
                                     source="ACCOUNT", baseline_revision=baseline.revision, settings=record.settings)
