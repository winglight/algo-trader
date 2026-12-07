"""Stable payload serialization for SDK dataclasses."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping

from .dto import ScreenerSnapshot, ScreenerSymbolRow, TradeUpdate


def dataclass_to_payload(value: Any) -> Any:
    if is_dataclass(value):
        return {
            item.name: dataclass_to_payload(getattr(value, item.name))
            for item in fields(value)
            if not (item.metadata.get("omit_if_none") and getattr(value, item.name) is None)
        }
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return moment.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, tuple):
        return [dataclass_to_payload(item) for item in value]
    if isinstance(value, set):
        return [dataclass_to_payload(item) for item in sorted(value, key=str)]
    if isinstance(value, list):
        return [dataclass_to_payload(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): dataclass_to_payload(item) for key, item in value.items()}
    return value


def parse_datetime(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def dataclass_from_payload(cls: type[Any], payload: Mapping[str, Any]) -> Any:
    values: dict[str, Any] = {}
    for item in fields(cls):
        if item.name not in payload:
            continue
        value = payload[item.name]
        if item.name in {"time", "timestamp", "event_time"}:
            value = parse_datetime(value)
        values[item.name] = value
    return cls(**values)


def trade_update_to_payload(update: TradeUpdate) -> dict[str, Any]:
    return dataclass_to_payload(update)


def trade_update_from_payload(payload: Mapping[str, Any]) -> TradeUpdate:
    data = dict(payload)
    if "event_time" in data:
        data["event_time"] = parse_datetime(data["event_time"])
    return TradeUpdate(**{key: data.get(key) for key in TradeUpdate.__dataclass_fields__})


def screener_snapshot_from_payload(payload: Mapping[str, Any]) -> ScreenerSnapshot:
    received_at = parse_datetime(payload.get("received_at"))
    if received_at is None:
        raise ValueError("screener snapshot received_at is invalid")
    rows = tuple(
        dataclass_from_payload(ScreenerSymbolRow, item)
        for item in payload.get("rows", ())
        if isinstance(item, Mapping)
    )
    return ScreenerSnapshot(
        source_key=str(payload.get("source_key") or ""),
        rows=rows,
        received_at=received_at,
        replace=bool(payload.get("replace", True)),
        native_request_id=payload.get("native_request_id"),
    )
