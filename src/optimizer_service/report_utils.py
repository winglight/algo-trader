"""Utilities for compacting and sanitizing optimizer plan reports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

__all__ = [
    "TOP_COMBINATION_LIMIT",
    "REPORT_TEXT_LIMIT",
    "REPORT_URI_LIMIT",
    "REPORT_ITEM_LIMIT",
    "REPORT_MAX_DEPTH",
    "truncate_text",
    "sanitize_report_value",
    "normalise_mapping",
    "normalise_summary",
    "normalise_top_combinations",
    "normalise_fail_reasons",
    "ensure_uri",
]

TOP_COMBINATION_LIMIT = 20
"""Maximum number of top combination entries retained in in-memory summaries."""

REPORT_TEXT_LIMIT = 1_024
"""Maximum length for textual fields in report payloads."""

REPORT_URI_LIMIT = 512
"""Maximum length for URI values stored in report payloads."""

REPORT_ITEM_LIMIT = 50
"""Maximum number of items retained when normalising collections."""

REPORT_MAX_DEPTH = 4
"""Maximum recursion depth when sanitising nested report structures."""


def truncate_text(value: str, *, limit: int = REPORT_TEXT_LIMIT) -> str:
    """Return ``value`` truncated to ``limit`` characters with ellipsis when required."""

    text = value.strip()
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return f"{text[: limit - 1]}…"


def sanitize_report_value(
    value: Any,
    *,
    depth: int = 0,
    max_depth: int = REPORT_MAX_DEPTH,
    item_limit: int = REPORT_ITEM_LIMIT,
) -> Any:
    """Normalise ``value`` into a JSON-serialisable structure with bounded size."""

    if depth >= max_depth:
        if isinstance(value, (Mapping, Sequence)) and not isinstance(value, (str, bytes, bytearray)):
            return None
        return _coerce_primitive(value)

    if isinstance(value, str):
        return truncate_text(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        numeric = float(value)
        return numeric if numeric == numeric else None  # NaN guard
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for index, (key, entry) in enumerate(value.items()):
            if index >= item_limit:
                break
            cleaned[str(key)] = sanitize_report_value(
                entry,
                depth=depth + 1,
                max_depth=max_depth,
                item_limit=item_limit,
            )
        return cleaned
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        cleaned_list: list[Any] = []
        for index, entry in enumerate(value):
            if index >= item_limit:
                break
            cleaned_list.append(
                sanitize_report_value(
                    entry,
                    depth=depth + 1,
                    max_depth=max_depth,
                    item_limit=item_limit,
                )
            )
        return cleaned_list
    if isinstance(value, bytes):
        try:
            return truncate_text(value.decode("utf-8", errors="ignore"))
        except Exception:  # pragma: no cover - defensive
            return None
    return _coerce_primitive(value)


def normalise_mapping(value: Any) -> dict[str, Any]:
    """Normalise an arbitrary mapping value to a sanitized dictionary."""

    if not isinstance(value, Mapping):
        return {}
    cleaned: dict[str, Any] = {}
    for index, (key, entry) in enumerate(value.items()):
        if index >= REPORT_ITEM_LIMIT:
            break
        cleaned[str(key)] = sanitize_report_value(entry, depth=1)
    return cleaned


def normalise_summary(value: Any) -> dict[str, Any]:
    """Normalise summary mappings while removing embedded combination payloads."""

    summary = normalise_mapping(value)
    summary.pop("combinations", None)
    summary.pop("top_combinations", None)
    return summary


def normalise_top_combinations(value: Any, *, limit: int = TOP_COMBINATION_LIMIT) -> list[dict[str, Any]]:
    """Normalise a sequence of combination entries, retaining up to ``limit`` items."""

    if isinstance(value, Mapping):
        # Some payloads wrap combinations within a dictionary
        if "top_combinations" in value:
            value = value.get("top_combinations")
        elif "combinations" in value:
            value = value.get("combinations")

    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []

    cleaned: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, Mapping):
            continue
        normalized_entry = normalise_mapping(entry)
        cleaned.append(normalized_entry)
        if len(cleaned) >= limit:
            break
    return cleaned


def normalise_fail_reasons(value: Any, *, limit: int = REPORT_ITEM_LIMIT) -> list[str]:
    """Return a deduplicated list of truncated failure reasons."""

    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, Sequence) or isinstance(value, (bytes, bytearray)):
        return []

    seen: set[str] = set()
    results: list[str] = []
    for entry in value:
        if entry is None:
            continue
        text = truncate_text(str(entry))
        if not text:
            continue
        if text in seen:
            continue
        seen.add(text)
        results.append(text)
        if len(results) >= limit:
            break
    return results


def ensure_uri(value: Any) -> str | None:
    """Return a truncated URI string if ``value`` is a non-empty textual value."""

    if isinstance(value, str):
        candidate = value.strip()
        if not candidate:
            return None
        return truncate_text(candidate, limit=REPORT_URI_LIMIT)
    return None


def _coerce_primitive(value: Any) -> Any:
    if isinstance(value, float):
        if value != value or value in {float("inf"), float("-inf")}:
            return None
        return value
    if isinstance(value, (int, bool)):
        return value
    return value
