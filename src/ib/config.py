"""Configuration primitives for Interactive Brokers connectivity."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence


@dataclass(slots=True)
class GatewayEndpoint:
    """A single IB Gateway or TWS endpoint."""

    host: str
    port: int
    priority: int = 1


@dataclass(slots=True)
class GatewaySettings:
    """Settings controlling gateway discovery and socket behaviour."""

    hosts: Sequence[GatewayEndpoint]
    client_id_base: int = 1
    connect_timeout: float = 10.0
    read_timeout: float = 30.0

    def sorted_hosts(self) -> list[GatewayEndpoint]:
        """Return the configured hosts ordered by priority and declaration order."""

        enumerated = enumerate(self.hosts)
        return [endpoint for _, endpoint in sorted(enumerated, key=lambda item: (item[1].priority, item[0]))]


@dataclass(slots=True)
class IBAccountSettings:
    """Account credentials and metadata required for authentication."""

    username: str
    password: str
    region: str = "US"


@dataclass(slots=True)
class IBReconnectPolicy:
    """Retry and backoff policy for connection recovery."""

    enabled: bool = True
    max_attempts: int = 12
    backoff_initial: float = 5.0
    backoff_max: float = 300.0


@dataclass(slots=True)
class TradingSession:
    """A trading session definition for scheduling aware behaviours."""

    days: Sequence[str]
    start: str
    end: str


@dataclass(slots=True)
class MaintenanceWindow:
    start: str
    end: str


@dataclass(slots=True)
class IBSchedulingSettings:
    """Trading hours and maintenance window definitions."""

    trading_sessions: Sequence[TradingSession] = field(default_factory=tuple)
    maintenance_window: MaintenanceWindow | None = None


@dataclass(slots=True)
class IBThrottlingSettings:
    """Limits for outbound requests and subscriptions."""

    max_requests_per_second: int = 40
    max_subscriptions: int = 100


@dataclass(slots=True)
class IBLoggingSettings:
    level: str = "INFO"
    log_dir: str = "logs/ib_connection"


@dataclass(slots=True)
class IBMetricsSettings:
    enable_prometheus: bool = True
    scrape_port: int = 9315


@dataclass(slots=True)
class IBSettings:
    """Top-level configuration aggregate for the connection service."""

    environment: str
    gateway: GatewaySettings
    account: IBAccountSettings
    reconnect: IBReconnectPolicy = field(default_factory=IBReconnectPolicy)
    scheduling: IBSchedulingSettings = field(default_factory=IBSchedulingSettings)
    throttling: IBThrottlingSettings = field(default_factory=IBThrottlingSettings)
    logging: IBLoggingSettings = field(default_factory=IBLoggingSettings)
    metrics: IBMetricsSettings = field(default_factory=IBMetricsSettings)

    def iter_hosts(self) -> Iterable[GatewayEndpoint]:
        """Yield hosts ordered by priority."""

        yield from self.gateway.sorted_hosts()
