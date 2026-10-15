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
    from src.broker_adapters.profile_configuration import profile_settings as native_settings
    return native_settings(profile_id, source)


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
    maximum: float | None = None,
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
    if maximum is not None and parsed > maximum:
        raise AdapterProfileError("broker_profile_configuration_invalid", f"{name} is too large")
    return parsed
