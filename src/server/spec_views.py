"""Explicit visible-list projections; never change upstream runtime semantics."""
from collections.abc import Mapping
from typing import Any


def runtime_event_workspace_view(payload: Mapping[str, Any]) -> dict[str, Any]:
    fields = ("id", "deploymentId", "eventName", "severity", "occurredAt")
    return {"items": [{key: item.get(key) for key in fields}
                      for item in payload.get("items", []) if isinstance(item, Mapping)]}
