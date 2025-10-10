"""Interactive Brokers connection management package."""

from .config import (
    GatewayEndpoint,
    GatewaySettings,
    IBAccountSettings,
    IBLoggingSettings,
    IBMetricsSettings,
    IBReconnectPolicy,
    IBSchedulingSettings,
    IBSettings,
    IBThrottlingSettings,
    TradingSession,
)
from .errors import (
    IBConnectionError,
    GatewayUnavailableError,
    SessionAcquisitionError,
)
from .manager import IBConnectionManager
from .registry import ConnectionEvent, SessionLease, SessionRegistry
from .factory import IBConnectionFactory
from .states import ConnectionState
from .service import IBServiceClient, IBServiceSession

__all__ = [
    "GatewayEndpoint",
    "GatewaySettings",
    "IBAccountSettings",
    "IBLoggingSettings",
    "IBMetricsSettings",
    "IBReconnectPolicy",
    "IBSchedulingSettings",
    "IBSettings",
    "IBThrottlingSettings",
    "TradingSession",
    "IBConnectionError",
    "GatewayUnavailableError",
    "SessionAcquisitionError",
    "IBConnectionManager",
    "ConnectionEvent",
    "SessionLease",
    "SessionRegistry",
    "IBConnectionFactory",
    "ConnectionState",
    "IBServiceClient",
    "IBServiceSession",
]
