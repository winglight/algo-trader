"""Configuration dataclasses for the :mod:`ib_async` integration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


@dataclass(slots=True)
class IBGatewaySettings:
    """Connection configuration for the IB Gateway or Trader Workstation."""

    host: str = "127.0.0.1"
    port: int = 4001
    client_id: int = 1
    client_id_fallbacks: tuple[int, ...] = ()
    connect_timeout: float = 15.0
    read_only: bool = False
    account: str | None = None
    market_data_depth_rows: int = 10
    market_data_queue_size: int = 64
    # Timeout for historical data requests (bars/ticks) in seconds
    historical_timeout: float = 60.0

    def validate(self) -> None:
        """Validate settings to guard against invalid configuration."""

        if not self.host:
            raise ValueError("IB gateway host must be provided")
        if self.port <= 0:
            raise ValueError("IB gateway port must be positive")
        if self.client_id < 0:
            raise ValueError("IB client id must be non-negative")
        seen_ids: set[int] = set()
        for fallback in self.client_id_fallbacks:
            if fallback < 0:
                raise ValueError("IB client id fallbacks must be non-negative")
            if fallback in seen_ids or fallback == self.client_id:
                raise ValueError("IB client id fallbacks must be unique and differ from the primary client id")
            seen_ids.add(fallback)
        if self.connect_timeout <= 0:
            raise ValueError("Connection timeout must be positive")
        if self.market_data_depth_rows <= 0:
            raise ValueError("Market depth rows must be positive")
        if self.market_data_queue_size <= 0:
            raise ValueError("Market data queue size must be positive")
        if self.historical_timeout <= 0:
            raise ValueError("Historical request timeout must be positive")

    @classmethod
    def from_env(
        cls,
        prefix: str = "IB_",
        env: Mapping[str, str] | None = None,
    ) -> "IBGatewaySettings":
        """Construct settings from environment variables."""

        source = env or os.environ
        mapping = {
            "host": str,
            "port": int,
            "client_id": int,
            "connect_timeout": float,
            "read_only": _parse_bool,
            "account": str,
            "market_data_depth_rows": int,
            "market_data_queue_size": int,
            "historical_timeout": float,
        }

        kwargs: dict[str, object] = {}
        for field, caster in mapping.items():
            env_key = f"{prefix}{field.upper()}"
            value = source.get(env_key)
            if not value:
                gateway_key = f"{prefix}GATEWAY_{field.upper()}"
                value = source.get(gateway_key)
            if value is None or value == "":
                continue
            kwargs[field] = caster(value)

        fallback_key = f"{prefix}CLIENT_ID_FALLBACKS"
        fallback_value = source.get(fallback_key)
        if not fallback_value:
            gateway_key = f"{prefix}GATEWAY_CLIENT_ID_FALLBACKS"
            fallback_value = source.get(gateway_key)
        if fallback_value:
            kwargs["client_id_fallbacks"] = _parse_client_id_fallbacks(fallback_value)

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


def _parse_client_id_fallbacks(value: str) -> tuple[int, ...]:
    items = []
    for token in value.split(","):
        candidate = token.strip()
        if not candidate:
            continue
        try:
            parsed = int(candidate)
        except ValueError:
            continue
        if parsed < 0:
            continue
        if parsed in items:
            continue
        items.append(parsed)
    return tuple(items)
