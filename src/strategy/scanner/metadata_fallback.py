"""Scanner metadata fallback loader.

Provides a cached fallback payload that contains a baseline set of
instruments, scan codes and filter definitions so the UI remains usable even
when the upstream IB metadata endpoint is unavailable.
"""

from __future__ import annotations

from copy import deepcopy
import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping

from .engine import parse_scanner_metadata_xml

LOGGER = logging.getLogger(__name__)

_FALLBACK_METADATA_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "scanner_metadata_fallback.json"
)
_FALLBACK_XML_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "scanner_metadata.xml"
)

_DEFAULT_METADATA: dict[str, Any] = {
    "instruments": [
        "STK",
        "FUT",
        "OPT",
        "FOP",
        "IND",
        "CFD",
        "BOND",
    ],
    "locations": [
        "STK.US.MAJOR",
        "STK.US.MINOR",
        "STK.HK.MAJOR",
        "FUT.GLOBEX",
        "FUT.EUREX",
        "IND.US.MAJOR",
        "OPT.US.MAJOR",
    ],
    "scanCodes": [
        "TOP_PERC_GAIN",
        "TOP_PERC_LOSE",
        "HOT_BY_VOLUME",
        "MOST_ACTIVE",
        "MOST_VOLATILE",
        "HIGH_OPEN_GAP",
        "LOW_OPEN_GAP",
    ],
    "filterDefinitions": [
        {
            "key": "percentChangeAbove",
            "label": "Percent Change Above",
            "type": "double",
            "description": "Require the percent change to be at least this amount.",
            "min": 0,
            "max": 100,
            "step": 0.1,
        },
        {
            "key": "percentChangeBelow",
            "label": "Percent Change Below",
            "type": "double",
            "description": "Require the percent change to stay below this amount.",
            "min": -100,
            "max": 100,
            "step": 0.1,
        },
        {
            "key": "changePercAbove",
            "label": "Change Percent Above",
            "type": "double",
            "description": "Require the absolute change percent to exceed this value.",
            "min": 0,
            "max": 100,
            "step": 0.1,
        },
        {
            "key": "changePercBelow",
            "label": "Change Percent Below",
            "type": "double",
            "description": "Require the absolute change percent to stay below this value.",
            "min": -100,
            "max": 100,
            "step": 0.1,
        },
        {
            "key": "afterHoursChangePercAbove",
            "label": "After Hours Change Percent Above",
            "type": "double",
            "description": "Require the after-hours percent change to be at least this value.",
            "min": -100,
            "max": 100,
            "step": 0.1,
        },
        {
            "key": "afterHoursChangePercBelow",
            "label": "After Hours Change Percent Below",
            "type": "double",
            "description": "Require the after-hours percent change to stay below this value.",
            "min": -100,
            "max": 100,
            "step": 0.1,
        },
        {
            "key": "floatSharesBelow",
            "label": "Float Shares Below",
            "type": "integer",
            "description": "Require the float share count to stay below this amount.",
            "min": 0,
            "max": 1_000_000_000,
            "step": 100_000,
        },
        {
            "key": "priceAbove",
            "label": "Price Above",
            "type": "double",
            "description": "Require the last price to be at least this amount.",
            "min": 0,
            "max": 100_000,
            "step": 0.01,
        },
        {
            "key": "priceBelow",
            "label": "Price Below",
            "type": "double",
            "description": "Require the last price to remain below this amount.",
            "min": 0,
            "max": 100_000,
            "step": 0.01,
        },
        {
            "key": "volumeAbove",
            "label": "Volume Above",
            "type": "integer",
            "description": "Require the latest traded volume to exceed this amount.",
            "min": 0,
            "max": 1_000_000_000,
            "step": 1_000,
        },
    ],
}


def _coerce_string_list(values: object, *, fallback: Iterable[str]) -> list[str]:
    if isinstance(values, str) or values is None:
        return list(fallback)
    result: list[str] = []
    try:
        iterator = iter(values)  # type: ignore[arg-type]
    except TypeError:
        return list(fallback)
    seen: set[str] = set()
    for value in iterator:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result or list(fallback)


def _coerce_filter_definitions(values: object, *, fallback: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if values is None:
        return [dict(entry) for entry in fallback]

    def _iter_candidates(candidate: object) -> Iterable[object]:
        if isinstance(candidate, Mapping):
            return candidate.values()
        if isinstance(candidate, Iterable) and not isinstance(candidate, (str, bytes)):
            return candidate
        return []

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in _iter_candidates(values):
        if not isinstance(entry, Mapping):
            continue
        key_raw = entry.get("key") or entry.get("name") or entry.get("field")
        if not isinstance(key_raw, str):
            continue
        key = key_raw.strip()
        if not key or key in seen:
            continue
        payload: dict[str, Any] = {"key": key}
        for field in ("label", "description", "placeholder", "type"):
            value = entry.get(field)
            if isinstance(value, str):
                payload[field] = value.strip() if field != "type" else value.strip().lower()
        for field in ("defaultValue", "default_value", "default"):
            if field in entry and entry[field] is not None:
                payload["defaultValue"] = entry[field]
                break
        for field in ("min", "min_value", "minimum"):
            value = entry.get(field)
            if isinstance(value, (int, float)):
                payload["min"] = value
                break
        for field in ("max", "max_value", "maximum"):
            value = entry.get(field)
            if isinstance(value, (int, float)):
                payload["max"] = value
                break
        for field in ("step", "step_value", "interval"):
            value = entry.get(field)
            if isinstance(value, (int, float)):
                payload["step"] = value
                break
        required = entry.get("required")
        if isinstance(required, bool):
            payload["required"] = required
        options = entry.get("options") or entry.get("choices")
        if isinstance(options, Iterable) and not isinstance(options, (str, bytes)):
            parsed_options: list[dict[str, Any]] = []
            for option in options:
                if not isinstance(option, Mapping):
                    continue
                option_value = option.get("value")
                if option_value is None:
                    continue
                option_entry: dict[str, Any] = {"value": option_value}
                label = option.get("label")
                if isinstance(label, str):
                    option_entry["label"] = label
                parsed_options.append(option_entry)
            if parsed_options:
                payload["options"] = parsed_options
        seen.add(key)
        result.append(payload)
    if result:
        return result
    return [dict(entry) for entry in fallback]


@lru_cache(maxsize=1)
def _load_fallback_metadata_cached() -> dict[str, Any]:
    """Load and cache the scanner fallback metadata."""

    metadata = deepcopy(_DEFAULT_METADATA)
    xml_payload: str | None = None
    if _FALLBACK_XML_PATH.exists():
        try:
            xml_payload = _FALLBACK_XML_PATH.read_text(encoding="utf-8")
        except OSError:
            LOGGER.warning(
                "Failed to read scanner metadata XML fallback at %s",
                _FALLBACK_XML_PATH,
                exc_info=True,
            )

    try:
        raw_text = _FALLBACK_METADATA_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        LOGGER.debug(
            "Scanner metadata fallback file missing at %s; using defaults",
            _FALLBACK_METADATA_PATH,
        )
    except OSError:
        LOGGER.warning(
            "Unable to read scanner metadata fallback file at %s; using defaults",
            _FALLBACK_METADATA_PATH,
            exc_info=True,
        )
    else:
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            LOGGER.warning(
                "Invalid JSON in scanner metadata fallback file at %s; using defaults",
                _FALLBACK_METADATA_PATH,
                exc_info=True,
            )
        else:
            if isinstance(payload, Mapping):
                metadata["instruments"] = _coerce_string_list(
                    payload.get("instruments"),
                    fallback=metadata["instruments"],
                )
                metadata["locations"] = _coerce_string_list(
                    payload.get("locations"),
                    fallback=metadata["locations"],
                )
                metadata["scanCodes"] = _coerce_string_list(
                    payload.get("scanCodes"),
                    fallback=metadata["scanCodes"],
                )
                metadata["filterDefinitions"] = _coerce_filter_definitions(
                    payload.get("filterDefinitions"),
                    fallback=metadata["filterDefinitions"],
                )
            else:
                LOGGER.warning(
                    "Scanner metadata fallback file did not contain a mapping; using defaults"
                )

    if xml_payload:
        try:
            parsed = parse_scanner_metadata_xml(xml_payload, logger=LOGGER)
        except Exception:  # pragma: no cover - defensive fallback
            LOGGER.warning(
                "Failed to parse scanner metadata XML fallback at %s; ignoring file",
                _FALLBACK_XML_PATH,
                exc_info=True,
            )
        else:
            metadata["instruments"] = parsed.get("instruments") or metadata["instruments"]
            metadata["locations"] = parsed.get("locations") or metadata["locations"]
            metadata["scanCodes"] = parsed.get("scanCodes") or metadata["scanCodes"]
            metadata["filterDefinitions"] = parsed.get("filterDefinitions") or metadata["filterDefinitions"]

    # Ensure deterministic ordering for consumer UX.
    metadata["instruments"] = sorted(set(metadata["instruments"]))
    metadata["locations"] = sorted(set(metadata["locations"]))
    metadata["scanCodes"] = sorted(set(metadata["scanCodes"]))
    metadata["filterDefinitions"] = sorted(
        metadata["filterDefinitions"],
        key=lambda entry: entry.get("key", ""),
    )
    return metadata


def load_fallback_metadata() -> dict[str, Any]:
    """Return a defensive copy of the cached fallback metadata."""

    return deepcopy(_load_fallback_metadata_cached())


def get_fallback_metadata_path() -> Path:
    """Expose the on-disk path used for cached scanner metadata."""

    return _FALLBACK_METADATA_PATH


def persist_fallback_metadata(metadata: Mapping[str, Any]) -> Path:
    """Persist ``metadata`` to the shared fallback cache on disk."""

    payload = {
        "instruments": _coerce_string_list(
            metadata.get("instruments"), fallback=_DEFAULT_METADATA["instruments"]
        ),
        "locations": _coerce_string_list(
            metadata.get("locations"), fallback=_DEFAULT_METADATA["locations"]
        ),
        "scanCodes": _coerce_string_list(
            metadata.get("scanCodes"), fallback=_DEFAULT_METADATA["scanCodes"]
        ),
        "filterDefinitions": _coerce_filter_definitions(
            metadata.get("filterDefinitions"),
            fallback=_DEFAULT_METADATA["filterDefinitions"],
        ),
    }

    path = get_fallback_metadata_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(f"{path.suffix}.tmp")
        tmp_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        tmp_path.replace(path)
    except OSError:
        LOGGER.warning("Failed to persist scanner metadata fallback", exc_info=True)
    else:
        try:
            _load_fallback_metadata_cached.cache_clear()
        except AttributeError:  # pragma: no cover - Python <3.9 guard
            pass
    return path


__all__ = ["get_fallback_metadata_path", "load_fallback_metadata", "persist_fallback_metadata"]
