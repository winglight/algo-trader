"""Utilities for normalising optimizer chunk metadata."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

__all__ = ["normalise_chunk_payload", "extract_chunk_combinations"]


def normalise_chunk_payload(value: Any) -> dict[str, Any] | None:
    """Return a JSON-serialisable chunk metadata mapping."""
    if not isinstance(value, Mapping):
        return None

    def _convert(entry: Any) -> Any:
        if isinstance(entry, Mapping):
            return {str(key): _convert(val) for key, val in entry.items()}
        if isinstance(entry, Sequence) and not isinstance(entry, (str, bytes, bytearray)):
            return [_convert(item) for item in entry]
        if isinstance(entry, datetime):
            return entry.isoformat()
        return entry

    return {str(key): _convert(val) for key, val in value.items()}


def extract_chunk_combinations(chunk_payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Extract evaluated combinations from chunk metadata."""
    combos: list[Mapping[str, Any]] = []
    staging = chunk_payload.get("staging")
    if isinstance(staging, Mapping):
        staging_combos = staging.get("combinations")
        if isinstance(staging_combos, Sequence):
            combos.extend(
                dict(entry)
                for entry in staging_combos
                if isinstance(entry, Mapping)
            )
    if combos:
        return combos
    results = chunk_payload.get("results")
    if isinstance(results, Mapping):
        for entry in results.values():
            if not isinstance(entry, Mapping):
                continue
            chunk_combos = entry.get("combinations")
            if isinstance(chunk_combos, Sequence):
                combos.extend(
                    dict(item) for item in chunk_combos if isinstance(item, Mapping)
                )
    return combos
