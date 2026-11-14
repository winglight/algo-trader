"""Database-backed broker account profile domain models.

The public broker contract intentionally keeps ``adapter_id`` as the software
type.  ``profile_id`` is the control-plane identity of one configured account.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any, Mapping


class ManagementMode(StrEnum):
    API_MULTI_ACCOUNT = "api_multi_account"
    DEPLOYMENT_SINGLETON = "deployment_singleton"


class ReleaseTier(StrEnum):
    PUBLIC = "public"
    CONTROLLED = "controlled"


class ProfileLifecycle(StrEnum):
    DRAFT = "draft"
    READY = "ready"
    DEGRADED = "degraded"
    DISABLED = "disabled"
    ERROR = "error"
    DELETED = "deleted"


class SnapshotQuality(StrEnum):
    GOOD = "good"
    DEGRADED = "degraded"
    STALE = "stale"
    INVALID = "invalid"


class EquitySource(StrEnum):
    BROKER = "broker"
    SIMULATED = "simulated"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def decimal_or_none(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    return Decimal(str(value))


@dataclass(frozen=True, slots=True)
class AdapterType:
    adapter_type: str
    display_name: str
    installed_version: str
    protocol_version: str
    management_mode: ManagementMode
    release_tier: ReleaseTier
    config_schema_version: str
    config_schema: Mapping[str, Any] = field(default_factory=dict)
    ui_schema: Mapping[str, Any] = field(default_factory=dict)
    capabilities: Mapping[str, Any] = field(default_factory=dict)
    available: bool = True

    def to_view(self) -> dict[str, Any]:
        result = asdict(self)
        result["management_mode"] = self.management_mode.value
        result["release_tier"] = self.release_tier.value
        result["config_schema_json"] = dict(self.config_schema)
        result["ui_schema_json"] = dict(self.ui_schema)
        result["capabilities_json"] = dict(self.capabilities)
        result.pop("config_schema")
        result.pop("ui_schema")
        result.pop("capabilities")
        return result


@dataclass(frozen=True, slots=True)
class BrokerProfile:
    id: str
    profile_id: str
    adapter_type: str
    display_name: str
    environment: str
    management_mode: ManagementMode
    enabled: bool
    lifecycle_status: ProfileLifecycle
    configuration_status: str
    diagnostic_codes: tuple[str, ...]
    config_schema_version: str
    config: Mapping[str, Any]
    config_fingerprint: str
    current_broker_account_id: str | None
    revision: int
    created_by: str
    updated_by: str
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None
    connection_revision: int | None = None

    @property
    def effective_connection_revision(self) -> int:
        return self.revision if self.connection_revision is None else self.connection_revision

    @property
    def configured(self) -> bool:
        # ``configuration_status`` predates the separation between local
        # configuration and remote connectivity. Only a locally invalid
        # configuration is unavailable for selection.
        return self.configuration_status != "invalid"

    def to_view(self, *, active: bool = False, secrets_configured: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "profile_id": self.profile_id,
            "adapter_type": self.adapter_type,
            "display_name": self.display_name,
            "environment": self.environment,
            "management_mode": self.management_mode.value,
            "enabled": self.enabled,
            "lifecycle_status": self.lifecycle_status.value,
            "configuration_status": self.configuration_status,
            "configured": self.configured,
            "installed": True,
            "active": active,
            "diagnostic_codes": list(self.diagnostic_codes),
            "config_schema_version": self.config_schema_version,
            "config": dict(self.config),
            "credentials": {"configured": secrets_configured},
            "current_broker_account_id": self.current_broker_account_id,
            "revision": self.revision,
            "connection_revision": self.effective_connection_revision,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class FundSnapshot:
    broker_account_ref: str
    equity: Decimal
    currency: str
    broker_observed_at: datetime
    equity_source: EquitySource
    source_revision: int
    cash_balance: Decimal | None = None
    buying_power: Decimal | None = None
    available_funds: Decimal | None = None
    maintenance_margin: Decimal | None = None
    initial_margin: Decimal | None = None
    unrealized_pnl: Decimal | None = None
    broker_daily_pnl: Decimal | None = None
    net_cash_flow: Decimal | None = None
    quality: SnapshotQuality = SnapshotQuality.GOOD
    raw_schema_version: str = "broker-account-snapshot.v1"
    received_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.broker_account_ref.strip():
            raise ValueError("broker_account_ref is required")
        if not self.currency.strip():
            raise ValueError("currency is required")
        if self.broker_observed_at.tzinfo is None:
            raise ValueError("broker_observed_at must be timezone-aware")
        if self.received_at.tzinfo is None:
            raise ValueError("received_at must be timezone-aware")
        if self.source_revision < 1:
            raise ValueError("source_revision must be positive")
        if self.quality not in {SnapshotQuality.GOOD, SnapshotQuality.DEGRADED}:
            raise ValueError("only good or degraded snapshots may be persisted")


@dataclass(frozen=True, slots=True)
class DailyEquity:
    broker_account_id: str
    trading_date_ny: date
    opening_equity: Decimal
    peak_equity: Decimal
    low_equity: Decimal
    latest_equity: Decimal
    closing_equity: Decimal | None
    net_cash_flow: Decimal | None
    adjusted_equity_change: Decimal | None
    actual_daily_loss: Decimal | None
    broker_daily_pnl: Decimal | None
    currency: str
    equity_source: EquitySource
    metric_quality: str
    first_observed_at: datetime
    last_observed_at: datetime
    sample_count: int
    source_revision: int
