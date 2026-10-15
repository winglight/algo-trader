"""Adapter manifest and capability declarations."""

from dataclasses import dataclass, field
import re
from datetime import datetime
from typing import Any, Literal

from .errors import BrokerContractError


@dataclass(slots=True)
class BrokerCapabilities:
    adapter_name: str
    environment: Literal["SIMULATED", "PAPER", "LIVE"]
    asset_classes: set[str] = field(default_factory=set)
    order_types: set[str] = field(default_factory=set)
    time_in_force: set[str] = field(default_factory=set)
    market_data_streams: set[str] = field(default_factory=set)
    account_features: set[str] = field(default_factory=set)
    supports_fractional: bool = False
    supports_shorting: bool = False
    supports_replace: bool = False
    supports_partial_fills: bool = False
    supports_screener: bool = False
    supports_options: bool = False
    supports_futures: bool = False
    default_asset_class: str | None = None
    symbol_examples: dict[str, list[str]] = field(default_factory=dict)
    native: dict[str, Any] = field(default_factory=dict)
    default_time_in_force: str | None = None
    options_protocol_version: Literal["options/1.0"] | None = field(default=None, metadata={"omit_if_none": True})
    requires_explicit_asset_class: bool | None = field(default=None, metadata={"omit_if_none": True})
    latest_price_snapshot_assets: list[str] | None = field(default=None, metadata={"omit_if_none": True})
    market_data_sources: dict[str, str] | None = field(default=None, metadata={"omit_if_none": True})


@dataclass(slots=True)
class BrokerAdapterManifest:
    adapter_id: str
    display_name: str
    adapter_version: str
    protocol_version: str
    environment: Literal["SIMULATED", "PAPER", "LIVE"]
    entrypoint: str
    capabilities: BrokerCapabilities
    provider_id: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self) -> None:
        self.adapter_id = str(self.adapter_id or "").strip()
        self.display_name = str(self.display_name or "").strip()
        self.adapter_version = str(self.adapter_version or "").strip()
        self.protocol_version = str(self.protocol_version or "").strip()
        self.entrypoint = str(self.entrypoint or "").strip()
        if not all(
            (
                self.adapter_id,
                self.display_name,
                self.adapter_version,
                self.protocol_version,
                self.entrypoint,
            )
        ):
            raise BrokerContractError("broker adapter manifest identity fields are required")
        if self.provider_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", self.provider_id):
            raise BrokerContractError("adapter provider identity is invalid")
        if self.environment not in {"SIMULATED", "PAPER", "LIVE"}:
            raise BrokerContractError("broker adapter manifest environment is invalid")
        if self.capabilities.environment != self.environment:
            raise BrokerContractError("manifest and capabilities environments must match")


@dataclass(slots=True)
class BrokerConnectionState:
    connected: bool
    adapter: str
    state: str | None = None
    connected_since: datetime | None = None
    reconnect_reason: str | None = None
    host: str | None = None
    port: int | None = None
    client_id: int | None = None
