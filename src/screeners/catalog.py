"""Safe IB scanner catalog parsing and immutable version primitives."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from xml.etree import ElementTree


MAX_CATALOG_XML_BYTES = 4 * 1024 * 1024


class CatalogError(RuntimeError):
    def __init__(
        self, message: str, *, code: str = "screener_catalog_invalid"
    ) -> None:
        super().__init__(message)
        self.code = code


@dataclass(slots=True, frozen=True)
class CatalogItem:
    kind: str
    key: str
    name: str
    description: str
    value_type: str | None = None
    operators: tuple[str, ...] = ()
    enum_values: tuple[str, ...] = ()
    compatibility: dict[str, Any] = field(default_factory=dict)

    @property
    def search_text(self) -> str:
        return " ".join((self.key, self.name, self.description)).strip()


@dataclass(slots=True, frozen=True)
class CatalogDocument:
    provider: str
    source_sha256: str
    items: tuple[CatalogItem, ...]
    source_counts: dict[str, int]

    def items_for(self, kind: str) -> tuple[CatalogItem, ...]:
        return tuple(item for item in self.items if item.kind == kind)


@dataclass(slots=True, frozen=True)
class CatalogState:
    status: str = "NOT_SYNCED"
    active_version: str | None = None
    last_checked_at: datetime | None = None
    last_successful_sync_at: datetime | None = None
    error_code: str | None = None


class ScreenersCatalog:
    def __init__(self) -> None:
        self.state = CatalogState()


def parse_ib_scanner_catalog(
    payload: str | bytes, *, max_bytes: int = MAX_CATALOG_XML_BYTES
) -> CatalogDocument:
    raw = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    if not raw or len(raw) > max_bytes:
        raise CatalogError("Scanner catalog XML is empty or exceeds the size limit")
    upper_prefix = raw[: min(len(raw), 65_536)].upper()
    if b"<!DOCTYPE" in upper_prefix or b"<!ENTITY" in upper_prefix:
        raise CatalogError("Scanner catalog XML declarations are not allowed")
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise CatalogError("Scanner catalog XML is malformed") from exc
    if _local_name(root.tag) != "ScanParameterResponse":
        raise CatalogError("Scanner catalog XML root is invalid")

    items: list[CatalogItem] = []
    seen: dict[tuple[str, str], CatalogItem] = {}
    for node in root.iter():
        tag = _local_name(node.tag)
        item: CatalogItem | None = None
        if tag == "ScanType":
            key = _child_text(node, "scanCode")
            if key:
                name = _child_text(node, "displayName") or key
                description = _child_text(node, "searchName") or name
                instruments = _split_values(_child_text(node, "instruments"))
                item = CatalogItem(
                    kind="discovery_source",
                    key=key,
                    name=name,
                    description=description,
                    compatibility={
                        "nativeKind": "ib_scan_code",
                        "instruments": list(instruments),
                        "delayedAvailable": _yes_no(
                            _child_text(node, "delayedAvail")
                        ),
                    },
                )
        elif tag == "AbstractField":
            key = _child_text(node, "code")
            if key:
                name = _child_text(node, "displayName") or key
                value_type = _field_value_type(node)
                item = CatalogItem(
                    kind="native_field",
                    key=key,
                    name=name,
                    description=name,
                    value_type=value_type,
                    operators=_operators_for_field(key, value_type),
                    compatibility={"nativeKind": "ib_scanner_field"},
                )
        elif tag in {"Instrument", "Location"}:
            key = (
                _child_text(node, "type")
                or _child_text(node, "code")
                or _child_text(node, "locationCode")
            )
            if key:
                name = _child_text(node, "displayName") or _child_text(node, "name") or key
                kind = "instrument" if tag == "Instrument" else "location"
                item = CatalogItem(
                    kind=kind,
                    key=key,
                    name=name,
                    description=_child_text(node, "description") or name,
                    compatibility={"nativeKind": f"ib_{kind}"},
                )
        if item is None:
            continue
        identity = (item.kind, item.key)
        previous = seen.get(identity)
        if previous is not None:
            # IB repeats Instrument/Location reference nodes in several
            # compatibility branches. Their stable code is the canonical
            # identity; keep the first deterministic label. Discovery source
            # and field duplicates remain a hard activation error.
            if item.kind in {"instrument", "location"}:
                continue
            if item.kind == "native_field" and (
                previous.name == item.name
                and previous.value_type == item.value_type
                and previous.operators == item.operators
                and previous.enum_values == item.enum_values
            ):
                continue
            raise CatalogError(
                f"Scanner catalog contains duplicate item {item.kind}:{item.key}",
                code="screener_catalog_duplicate_key",
            )
        seen[identity] = item
        items.append(item)

    discovery_count = sum(item.kind == "discovery_source" for item in items)
    field_count = sum(item.kind == "native_field" for item in items)
    if discovery_count == 0 or field_count == 0:
        raise CatalogError("Scanner catalog is missing discovery sources or fields")
    items.sort(key=lambda item: (item.kind, item.key))
    return CatalogDocument(
        provider="ib",
        source_sha256=hashlib.sha256(raw).hexdigest(),
        items=tuple(items),
        source_counts={
            "discovery_source": discovery_count,
            "native_field": field_count,
            "instrument": sum(item.kind == "instrument" for item in items),
            "location": sum(item.kind == "location" for item in items),
        },
    )


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(node: ElementTree.Element, tag: str) -> str:
    for child in node:
        if _local_name(child.tag) == tag:
            return str(child.text or "").strip()
    return ""


def _split_values(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip())


def _yes_no(value: str) -> bool | None:
    normalized = value.strip().lower()
    if normalized in {"yes", "true", "1"}:
        return True
    if normalized in {"no", "false", "0"}:
        return False
    return None


def _field_value_type(node: ElementTree.Element) -> str:
    declared = _child_text(node, "type").lower()
    if declared in {"boolean", "bool"}:
        return "boolean"
    if declared in {"string", "text", "enum"}:
        return "string"
    if _child_text(node, "precision") or _child_text(node, "fraction"):
        return "number"
    return "number"


def _operators_for(value_type: str) -> tuple[str, ...]:
    if value_type == "number":
        return ("EQ", "NE", "GT", "GTE", "LT", "LTE", "BETWEEN")
    if value_type == "boolean":
        return ("EQ", "NE")
    return ("EQ", "NE", "IN")


def _operators_for_field(key: str, value_type: str) -> tuple[str, ...]:
    normalized = key.casefold()
    if normalized.endswith("above"):
        return ("GTE",)
    if normalized.endswith("below"):
        return ("LTE",)
    return _operators_for(value_type)


__all__ = [
    "MAX_CATALOG_XML_BYTES",
    "CatalogDocument",
    "CatalogError",
    "CatalogItem",
    "CatalogState",
    "ScreenersCatalog",
    "parse_ib_scanner_catalog",
]
