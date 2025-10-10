"""Helper utilities to encode and decode Redis pub/sub messages."""

from __future__ import annotations

import json
from typing import Any, Mapping


class MessageEncodingError(RuntimeError):
    """Raised when a message cannot be encoded into JSON."""


def serialize_message(message: Mapping[str, Any]) -> str:
    """Serialize a message mapping into a JSON string."""

    try:
        return json.dumps(message, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as exc:  # pragma: no cover - rarely triggered
        raise MessageEncodingError("Message is not JSON serializable") from exc


def deserialize_message(payload: Any) -> Any:
    """Decode the given payload into a Python object."""

    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        return json.loads(payload)
    return payload
