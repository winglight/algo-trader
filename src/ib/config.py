"""Configuration dataclasses for the :mod:`ib_async` integration."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(slots=True)
class IBGatewaySettings:
    """Connection configuration for the IB Gateway or Trader Workstation."""

    host: str = "127.0.0.1"
    port: int = 4001
    client_id: int = 1
    connect_timeout: float | None = None
    read_only: bool = False
    account: str | None = None
    market_data_depth_rows: int = 10
    market_data_queue_size: int = 64

    def validate(self) -> None:
        """Validate settings to guard against invalid configuration."""

        if not self.host:
            raise ValueError("IB gateway host must be provided")
        if self.port <= 0:
            raise ValueError("IB gateway port must be positive")
        if self.client_id < 0:
            raise ValueError("IB client id must be non-negative")
        if self.connect_timeout is not None and self.connect_timeout <= 0:
            raise ValueError("Connection timeout must be positive")
        if self.market_data_depth_rows <= 0:
            raise ValueError("Market depth rows must be positive")
        if self.market_data_queue_size <= 0:
            raise ValueError("Market data queue size must be positive")

    @classmethod
    def from_env(cls, prefix: str = "IB_") -> "IBGatewaySettings":
        """Construct settings from environment variables."""

        mapping = {
            "host": str,
            "port": int,
            "client_id": int,
            "connect_timeout": _parse_optional_float,
            "read_only": _parse_bool,
            "account": str,
            "market_data_depth_rows": int,
            "market_data_queue_size": int,
        }

        kwargs: dict[str, object] = {}
        for field, caster in mapping.items():
            env_key = f"{prefix}{field.upper()}"
            value = os.getenv(env_key)
            if not value:
                gateway_key = f"{prefix}GATEWAY_{field.upper()}"
                value = os.getenv(gateway_key)
            if value is None or value == "":
                continue
            kwargs[field] = caster(value)

        settings = cls(**kwargs)  # type: ignore[arg-type]
        settings.validate()
        return settings


def _parse_bool(value: str) -> bool:
    truthy = {"1", "true", "yes", "on", "y", "t"}
    falsy = {"0", "false", "no", "off", "n", "f"}
    lowered = value.strip().lower()
    if lowered in truthy:
        return True
    if lowered in falsy:
        return False
    raise ValueError(f"Unable to parse boolean value from '{value}'")


def _parse_optional_float(value: str) -> float | None:
    lowered = value.strip().lower()
    if lowered in {"", "none", "null", "nan"}:
        return None
    return float(value)
