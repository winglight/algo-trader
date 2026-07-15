"""Validation for bounded, JSON-only adapter extension envelopes."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, TypeAlias

from .errors import BrokerContractError

JSONScalar: TypeAlias = str | int | float | bool | None
JSONValue: TypeAlias = JSONScalar | list["JSONValue"] | dict[str, "JSONValue"]

MAX_ADAPTER_METADATA_BYTES = 65_536
ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {"schemaVersion", "native", "diagnostics", "extensions"}
)
_SECRET_KEYS = frozenset(
    {
        "apikey",
        "apisecret",
        "secret",
        "password",
        "authorization",
        "accesstoken",
        "refreshtoken",
        "sessiontoken",
        "privatekey",
    }
)


def empty_adapter_metadata() -> dict[str, JSONValue]:
    return {
        "schemaVersion": 1,
        "native": {},
        "diagnostics": {},
        "extensions": {},
    }


def _normalise_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _validate_json_value(value: Any, *, path: str) -> JSONValue:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Mapping):
        result: dict[str, JSONValue] = {}
        for raw_key, item in value.items():
            if not isinstance(raw_key, str) or not raw_key:
                raise BrokerContractError(
                    "adapter metadata keys must be non-empty strings", details={"path": path}
                )
            if _normalise_key(raw_key) in _SECRET_KEYS:
                raise BrokerContractError(
                    "adapter metadata contains a forbidden secret key",
                    details={"path": f"{path}.{raw_key}"},
                )
            result[raw_key] = _validate_json_value(item, path=f"{path}.{raw_key}")
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [
            _validate_json_value(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    raise BrokerContractError(
        "adapter metadata must contain JSON values only",
        details={"path": path, "type": type(value).__name__},
    )


def validate_adapter_metadata(
    value: Mapping[str, Any] | None,
    *,
    max_bytes: int = MAX_ADAPTER_METADATA_BYTES,
) -> dict[str, JSONValue]:
    payload = empty_adapter_metadata() if value is None else _validate_json_value(value, path="$")
    if not isinstance(payload, dict):
        raise BrokerContractError("adapter metadata must be an object")
    unknown = set(payload).difference(ALLOWED_TOP_LEVEL_KEYS)
    if unknown:
        raise BrokerContractError(
            "adapter metadata contains unsupported top-level keys",
            details={"keys": sorted(unknown)},
        )
    schema_version = payload.get("schemaVersion")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version < 1:
        raise BrokerContractError("adapter metadata schemaVersion must be a positive integer")
    for key in ("native", "diagnostics", "extensions"):
        if key in payload and not isinstance(payload[key], dict):
            raise BrokerContractError(
                f"adapter metadata {key} must be an object", details={"path": f"$.{key}"}
            )
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > max_bytes:
        raise BrokerContractError(
            "adapter metadata exceeds maximum size",
            details={"size": len(encoded), "max_size": max_bytes},
        )
    return payload


def validate_adapter_parameters(
    value: Mapping[str, Any] | None,
    *,
    max_bytes: int = MAX_ADAPTER_METADATA_BYTES,
) -> dict[str, JSONValue]:
    payload = {} if value is None else _validate_json_value(value, path="$.adapterParameters")
    if not isinstance(payload, dict):
        raise BrokerContractError("adapter parameters must be an object")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > max_bytes:
        raise BrokerContractError(
            "adapter parameters exceed maximum size",
            details={"size": len(encoded), "max_size": max_bytes},
        )
    return payload
