"""Settings loader for the OKX-specific services.

This module centralises how the OKX sub-project loads environment variables.
It ensures the shared root ``.env`` helpers are evaluated before collecting
OKX specific configuration values so that services can reuse credentials or
connection details defined for the main project.  Values are resolved in the
following order (lowest precedence first):

1. Shared defaults exposed via :mod:`_env_shared` (root ``.env`` + examples).
2. ``algo-okx/config/core.env.example`` to provide discoverable placeholders.
3. ``algo-okx/config/core.env`` or a custom ``env_file`` passed to
   :class:`Settings`.
4. The active process environment (including variables populated by
   ``load_dotenv``).

All resolved strings are trimmed before being stored on the dataclasses.  The
helper keeps the raw mapping accessible through :attr:`Settings.raw` so that
advanced use-cases can inspect the final values if required.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from dotenv import dotenv_values, load_dotenv

from scripts.env._env_shared import load_shared_env_values

__all__ = [
    "Settings",
    "OkxApiSettings",
    "OkxWebSocketSettings",
    "OkxRateLimitSettings",
    "OkxSandboxSettings",
    "AuthSettings",
]


_CONFIG_ROOT = Path(__file__).resolve().parent
_PROJECT_ROOT = _CONFIG_ROOT.parent
_REPO_ROOT = _PROJECT_ROOT.parent
_ENV_FILE_NAME = "core.env"
_ENV_EXAMPLE_NAME = "core.env.example"
_ENV_KEYS: tuple[str, ...] = (
    "OKX_API_KEY",
    "OKX_API_SECRET",
    "OKX_API_PASSPHRASE",
    "OKX_API_BASE_URL",
    "OKX_API_TIMEOUT",
    "OKX_API_SIMULATED",
    "OKX_WS_PUBLIC_URL",
    "OKX_WS_PRIVATE_URL",
    "OKX_WS_BUSINESS_URL",
    "OKX_REST_RATE_LIMIT_RPS",
    "OKX_REST_RATE_LIMIT_BURST",
    "OKX_WS_RATE_LIMIT_RPS",
    "OKX_WS_RATE_LIMIT_BURST",
    "OKX_WS_LOGIN_RATE_LIMIT_RPM",
    "OKX_USE_SANDBOX",
    "OKX_SANDBOX_API_BASE_URL",
    "OKX_SANDBOX_WS_PUBLIC_URL",
    "OKX_SANDBOX_WS_PRIVATE_URL",
    "OKX_SANDBOX_WS_BUSINESS_URL",
    "CORE_JWT_SECRET",
    "CORE_AUTH_ALLOW_ANONYMOUS",
    "CORE_AUTH_ANONYMOUS_USERNAME",
    "CORE_AUTH_ANONYMOUS_ROLES",
)


def _load_dotenv_files(env_file: Path | None, *, override: bool) -> None:
    """Load the root and OKX specific dotenv files if they exist."""

    for candidate in (
        _REPO_ROOT / ".env",
        _PROJECT_ROOT / ".env",
    ):
        if candidate.exists():
            load_dotenv(candidate, override=override)

    if env_file is None:
        env_file = _CONFIG_ROOT / _ENV_FILE_NAME

    if env_file.exists():
        load_dotenv(env_file, override=override)


def _normalise(value: str | None) -> str:
    return value.strip() if value else ""


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    lowered = value.strip().lower()
    return lowered in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    try:
        return int(value) if value is not None and value != "" else default
    except ValueError:
        return default


def _as_float(value: str | None, default: float) -> float:
    try:
        return float(value) if value is not None and value != "" else default
    except ValueError:
        return default


def _split_csv(value: str | None) -> tuple[str, ...]:
    if not value:
        return tuple()
    parts = [item.strip() for item in value.split(",")]
    return tuple(part for part in parts if part)


def _resolve_env_values(env_file: Path | None) -> dict[str, str]:
    """Resolve the configured values following the precedence rules."""

    resolved: dict[str, str] = {key: "" for key in _ENV_KEYS}

    shared_values = load_shared_env_values(keys=_ENV_KEYS, prefer_env=False)
    for key, value in shared_values.items():
        resolved[key] = _normalise(value)

    example_path = _CONFIG_ROOT / _ENV_EXAMPLE_NAME
    example_values = (
        dotenv_values(example_path) if example_path.exists() else {}
    )
    for key, value in example_values.items():
        if key in resolved and not resolved[key]:
            resolved[key] = _normalise(value)

    if env_file is None:
        env_file = _CONFIG_ROOT / _ENV_FILE_NAME

    if env_file.exists():
        env_values = dotenv_values(env_file)
        for key, value in env_values.items():
            if key in resolved:
                resolved[key] = _normalise(value)

    for key in _ENV_KEYS:
        env_value = os.environ.get(key)
        if env_value is not None:
            resolved[key] = _normalise(env_value)

    return resolved


@dataclass(frozen=True)
class OkxApiSettings:
    """API credentials and HTTP configuration for OKX."""

    api_key: str
    api_secret: str
    passphrase: str
    base_url: str
    timeout_seconds: float
    simulated_trading: bool

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> "OkxApiSettings":
        return cls(
            api_key=values.get("OKX_API_KEY", ""),
            api_secret=values.get("OKX_API_SECRET", ""),
            passphrase=values.get("OKX_API_PASSPHRASE", ""),
            base_url=values.get("OKX_API_BASE_URL", "https://www.okx.com"),
            timeout_seconds=_as_float(values.get("OKX_API_TIMEOUT"), 30.0),
            simulated_trading=_as_bool(values.get("OKX_API_SIMULATED"), False),
        )


@dataclass(frozen=True)
class OkxWebSocketSettings:
    """WebSocket endpoints exposed by OKX."""

    public_url: str
    private_url: str
    business_url: str

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> "OkxWebSocketSettings":
        return cls(
            public_url=values.get(
                "OKX_WS_PUBLIC_URL",
                "wss://ws.okx.com:8443/ws/v5/public",
            ),
            private_url=values.get(
                "OKX_WS_PRIVATE_URL",
                "wss://ws.okx.com:8443/ws/v5/private",
            ),
            business_url=values.get(
                "OKX_WS_BUSINESS_URL",
                "wss://ws.okx.com:8443/ws/v5/business",
            ),
        )


@dataclass(frozen=True)
class OkxRateLimitSettings:
    """Throttle configuration for REST and WebSocket interactions."""

    rest_requests_per_second: float
    rest_burst_size: int
    websocket_requests_per_second: float
    websocket_burst_size: int
    websocket_login_per_minute: float

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> "OkxRateLimitSettings":
        return cls(
            rest_requests_per_second=_as_float(
                values.get("OKX_REST_RATE_LIMIT_RPS"),
                20.0,
            ),
            rest_burst_size=_as_int(
                values.get("OKX_REST_RATE_LIMIT_BURST"),
                40,
            ),
            websocket_requests_per_second=_as_float(
                values.get("OKX_WS_RATE_LIMIT_RPS"),
                5.0,
            ),
            websocket_burst_size=_as_int(
                values.get("OKX_WS_RATE_LIMIT_BURST"),
                10,
            ),
            websocket_login_per_minute=_as_float(
                values.get("OKX_WS_LOGIN_RATE_LIMIT_RPM"),
                30.0,
            ),
        )


@dataclass(frozen=True)
class OkxSandboxSettings:
    """Sandbox/SIM endpoints for OKX."""

    enabled: bool
    api_base_url: str
    public_ws_url: str
    private_ws_url: str
    business_ws_url: str

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> "OkxSandboxSettings":
        return cls(
            enabled=_as_bool(values.get("OKX_USE_SANDBOX"), False),
            api_base_url=values.get(
                "OKX_SANDBOX_API_BASE_URL",
                "https://www.okx.com",
            ),
            public_ws_url=values.get(
                "OKX_SANDBOX_WS_PUBLIC_URL",
                "wss://wspap.okx.com:8443/ws/v5/public?brokerId=9999",
            ),
            private_ws_url=values.get(
                "OKX_SANDBOX_WS_PRIVATE_URL",
                "wss://wspap.okx.com:8443/ws/v5/private?brokerId=9999",
            ),
            business_ws_url=values.get(
                "OKX_SANDBOX_WS_BUSINESS_URL",
                "wss://wspap.okx.com:8443/ws/v5/business?brokerId=9999",
            ),
        )


@dataclass(frozen=True)
class AuthSettings:
    """JWT authentication configuration for the OKX core gateway."""

    jwt_secret: str
    allow_anonymous: bool
    anonymous_username: str
    anonymous_roles: tuple[str, ...]

    @classmethod
    def from_mapping(cls, values: Mapping[str, str]) -> "AuthSettings":
        return cls(
            jwt_secret=values.get("CORE_JWT_SECRET", "change-me"),
            allow_anonymous=_as_bool(
                values.get("CORE_AUTH_ALLOW_ANONYMOUS"), False
            ),
            anonymous_username=values.get(
                "CORE_AUTH_ANONYMOUS_USERNAME", "guest"
            ),
            anonymous_roles=_split_csv(values.get("CORE_AUTH_ANONYMOUS_ROLES")),
        )


class Settings:
    """Aggregate access to the OKX configuration sections."""

    def __init__(
        self,
        *,
        env_file: str | Path | None = None,
        override: bool = False,
    ) -> None:
        env_path = Path(env_file) if env_file is not None else None
        _load_dotenv_files(env_path, override=override)
        self._values = _resolve_env_values(env_path)
        self.api = OkxApiSettings.from_mapping(self._values)
        self.websocket = OkxWebSocketSettings.from_mapping(self._values)
        self.rate_limit = OkxRateLimitSettings.from_mapping(self._values)
        self.sandbox = OkxSandboxSettings.from_mapping(self._values)
        self.auth = AuthSettings.from_mapping(self._values)

    @property
    def raw(self) -> Mapping[str, str]:
        """Return the resolved key/value pairs."""

        return dict(self._values)
