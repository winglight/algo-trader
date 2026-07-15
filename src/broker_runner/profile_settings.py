"""Strict, profile-scoped Broker Runner configuration parsing."""

from __future__ import annotations

from typing import Mapping

from src.broker_runner.profile_models import AdapterProfileError


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def parse_strict_bool(value: str | None, *, name: str, default: bool) -> bool:
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in _TRUE:
        return True
    if normalized in _FALSE:
        return False
    raise AdapterProfileError(
        "broker_profile_configuration_invalid",
        f"{name} must be an explicit boolean value",
    )


def parse_enabled_profiles(value: str | None) -> tuple[str, ...]:
    if value is None or not str(value).strip():
        raise AdapterProfileError(
            "broker_enabled_profiles_missing",
            "BROKER_RUNNER_ENABLED_ADAPTERS is required in registry mode",
        )
    values = tuple(item.strip() for item in str(value).split(",") if item.strip())
    if not values:
        raise AdapterProfileError(
            "broker_enabled_profiles_missing",
            "BROKER_RUNNER_ENABLED_ADAPTERS cannot be empty",
        )
    if len(set(values)) != len(values):
        raise AdapterProfileError(
            "broker_enabled_profiles_duplicate",
            "BROKER_RUNNER_ENABLED_ADAPTERS contains duplicate profile IDs",
        )
    return values


def profile_settings(profile_id: str, source: Mapping[str, str]) -> dict[str, object]:
    if profile_id == "sim":
        return {
            "account": source.get("BROKER_RUNNER_SIM_ACCOUNT", "SIM-001"),
            "currency": source.get("BROKER_RUNNER_SIM_CURRENCY", "USD"),
            "initial_cash": _strict_float(
                source.get("BROKER_RUNNER_SIM_INITIAL_CASH"),
                name="BROKER_RUNNER_SIM_INITIAL_CASH",
                default=1_000_000.0,
                minimum=0.0,
            ),
            "commission_per_order": _strict_float(
                source.get("BROKER_RUNNER_SIM_COMMISSION_PER_ORDER"),
                name="BROKER_RUNNER_SIM_COMMISSION_PER_ORDER",
                default=1.0,
                minimum=0.0,
            ),
            "slippage_bps": _strict_float(
                source.get("BROKER_RUNNER_SIM_SLIPPAGE_BPS"),
                name="BROKER_RUNNER_SIM_SLIPPAGE_BPS",
                default=1.0,
                minimum=0.0,
            ),
            "seed": _strict_int(
                source.get("BROKER_RUNNER_SIM_SEED"),
                name="BROKER_RUNNER_SIM_SEED",
                default=20260701,
            ),
        }
    if profile_id == "ibkr_paper":
        prefix = "BROKER_RUNNER_IB_"
        host = str(source.get(f"{prefix}GATEWAY_HOST", "127.0.0.1")).strip()
        if not host:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{prefix}GATEWAY_HOST cannot be empty",
            )
        settings: dict[str, object] = {
            "ib_gateway_host": host,
            "ib_gateway_port": _strict_int(
                source.get(f"{prefix}GATEWAY_PORT"),
                name=f"{prefix}GATEWAY_PORT",
                default=4004,
                minimum=1,
                maximum=65535,
            ),
            "ib_client_id": _strict_int(
                source.get(f"{prefix}CLIENT_ID"),
                name=f"{prefix}CLIENT_ID",
                default=40,
                minimum=0,
            ),
            "ib_read_only": parse_strict_bool(
                source.get(f"{prefix}READ_ONLY"),
                name=f"{prefix}READ_ONLY",
                default=False,
            ),
        }
        for key, value in source.items():
            if key.startswith(prefix):
                settings.setdefault(key.removeprefix("BROKER_RUNNER_").lower(), value)
        return settings

    prefix = f"BROKER_RUNNER_{profile_id.upper()}_"
    return {
        key.removeprefix("BROKER_RUNNER_").lower(): value
        for key, value in source.items()
        if key.startswith(prefix)
    }


def _strict_int(
    value: str | None,
    *,
    name: str,
    default: int,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if value is None or str(value).strip() == "":
        parsed = default
    else:
        try:
            parsed = int(str(value).strip())
        except ValueError as exc:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{name} must be an integer",
            ) from exc
    if minimum is not None and parsed < minimum:
        raise AdapterProfileError("broker_profile_configuration_invalid", f"{name} is too small")
    if maximum is not None and parsed > maximum:
        raise AdapterProfileError("broker_profile_configuration_invalid", f"{name} is too large")
    return parsed


def _strict_float(
    value: str | None,
    *,
    name: str,
    default: float,
    minimum: float | None = None,
) -> float:
    if value is None or str(value).strip() == "":
        parsed = default
    else:
        try:
            parsed = float(str(value).strip())
        except ValueError as exc:
            raise AdapterProfileError(
                "broker_profile_configuration_invalid",
                f"{name} must be numeric",
            ) from exc
    if minimum is not None and parsed < minimum:
        raise AdapterProfileError("broker_profile_configuration_invalid", f"{name} is too small")
    return parsed
