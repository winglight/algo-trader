"""State machine definitions for the IB connection manager."""

from __future__ import annotations

from enum import Enum


class ConnectionState(str, Enum):
    """Lifecycle states for the gateway connection."""

    IDLE = "idle"
    CONNECTING = "connecting"
    AUTHENTICATING = "authenticating"
    READY = "ready"
    RECONNECTING = "reconnecting"
    FAILED = "failed"
    STOPPED = "stopped"
