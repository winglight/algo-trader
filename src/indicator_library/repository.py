from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from cryptography.fernet import Fernet
from ati_shared_sdk.database import BaseRepository

from .models import IndicatorDefinition, IndicatorSummary, IndicatorWrite


class IndicatorSourceDuplicate(RuntimeError):
    def __init__(self, indicator_id: str | None) -> None:
        super().__init__("indicator_source_duplicate")
        self.indicator_id = indicator_id


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class IndicatorLibraryRepository(BaseRepository):
    """Persist each user's encrypted indicator library in the MariaDB config table."""

    CONFIG_PREFIX = "indicators.library."
    SCHEMA_VERSION = 1
    DESCRIPTION = "Encrypted Pine indicator library"

    def __init__(self, session_factory: Callable[[], Any], *, encryption_secret: str) -> None:
        super().__init__(session_factory)
        key = base64.urlsafe_b64encode(
            hashlib.sha256(f"ati-indicator-library:{encryption_secret}".encode()).digest()
        )
        self._fernet = Fernet(key)
        self._lock = asyncio.Lock()

    @classmethod
    def config_key(cls, owner: str) -> str:
        owner_hash = hashlib.sha256(owner.encode("utf-8")).hexdigest()
        return f"{cls.CONFIG_PREFIX}{owner_hash}"

    async def _load_records(self, owner: str) -> list[dict[str, Any]]:
        row = await self.fetch_one(
            "SELECT config_value FROM config WHERE config_key = ?",
            (self.config_key(owner),),
        )
        if row is None:
            return []
        raw_value = row.get("config_value") if isinstance(row, Mapping) else None
        if isinstance(raw_value, (bytes, bytearray)):
            raw_value = raw_value.decode("utf-8")
        if not raw_value:
            return []
        payload = json.loads(str(raw_value))
        if not isinstance(payload, Mapping) or payload.get("schemaVersion") != self.SCHEMA_VERSION:
            raise ValueError("indicator_library_config_invalid")
        if payload.get("owner") != owner:
            raise ValueError("indicator_library_owner_mismatch")
        records = payload.get("indicators")
        return [dict(item) for item in records if isinstance(item, Mapping)] if isinstance(records, list) else []

    async def _save_records(self, owner: str, records: list[dict[str, Any]]) -> None:
        serialized = json.dumps(
            {"schemaVersion": self.SCHEMA_VERSION, "owner": owner, "indicators": records},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        key = self.config_key(owner)
        result = await self.execute(
            "UPDATE config SET config_value = ?, description = ? WHERE config_key = ?",
            (serialized, self.DESCRIPTION, key),
        )
        if getattr(result, "rowcount", 0) == 0:
            await self.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (key, serialized, self.DESCRIPTION),
            )

    @staticmethod
    def _source_hash(source: str) -> str:
        return hashlib.sha256(source.encode("utf-8")).hexdigest()

    def _to_model(self, record: Mapping[str, Any], *, include_source: bool) -> IndicatorDefinition | IndicatorSummary:
        payload = dict(record)
        ciphertext = payload.pop("sourceCiphertext", None)
        if include_source:
            if not isinstance(ciphertext, str):
                raise ValueError("indicator_source_missing")
            payload["sourceCode"] = self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
            return IndicatorDefinition.model_validate(payload)
        payload.pop("defaultInputs", None)
        return IndicatorSummary.model_validate(payload)

    async def list(self, owner: str, *, query: str, status: str | None, offset: int, limit: int) -> tuple[list[IndicatorSummary], bool]:
        records = await self._load_records(owner)
        needle = query.casefold()
        filtered = [
            record for record in records
            if (not needle or needle in str(record.get("name", "")).casefold() or needle in json.dumps(record.get("tags", []), ensure_ascii=False).casefold())
            and (not status or record.get("validationStatus") == status)
        ]
        filtered.sort(key=lambda item: str(item.get("lastLoadedAt") or item.get("updatedAt") or ""), reverse=True)
        page = filtered[offset:offset + limit]
        return [self._to_model(item, include_source=False) for item in page], offset + limit < len(filtered)  # type: ignore[list-item]

    async def get(self, owner: str, indicator_id: str, *, mark_loaded: bool = False) -> IndicatorDefinition:
        async with self._lock:
            records = await self._load_records(owner)
            record = next((item for item in records if item.get("id") == indicator_id), None)
            if record is None:
                raise KeyError("indicator_not_found")
            if mark_loaded:
                record["lastLoadedAt"] = _utc_now()
                await self._save_records(owner, records)
            return self._to_model(record, include_source=True)  # type: ignore[return-value]

    async def create(self, owner: str, value: IndicatorWrite) -> IndicatorDefinition:
        async with self._lock:
            records = await self._load_records(owner)
            source_hash = self._source_hash(value.source_code)
            duplicate = next((item for item in records if item.get("sourceHash") == source_hash), None)
            if duplicate is not None:
                raise IndicatorSourceDuplicate(str(duplicate.get("id")))
            indicator_id, now = str(uuid4()), _utc_now()
            record = {
                "id": indicator_id,
                "revision": 1,
                "name": value.name,
                "description": value.description,
                "tags": value.tags,
                "sourceCiphertext": self._fernet.encrypt(value.source_code.encode()).decode("ascii"),
                "sourceHash": source_hash,
                "pineVersion": value.pine_version,
                "runtimeId": "pinets",
                "defaultInputs": value.default_inputs,
                "validationStatus": value.validation_status,
                "diagnostics": value.diagnostics,
                "sourceMetadata": value.source_metadata,
                "createdAt": now,
                "updatedAt": now,
                "lastLoadedAt": None,
            }
            records.append(record)
            await self._save_records(owner, records)
            return self._to_model(record, include_source=True)  # type: ignore[return-value]

    async def update(self, owner: str, indicator_id: str, value: IndicatorWrite, expected_revision: int) -> IndicatorDefinition:
        async with self._lock:
            records = await self._load_records(owner)
            record = next((item for item in records if item.get("id") == indicator_id), None)
            if record is None:
                raise KeyError("indicator_not_found")
            if record.get("revision") != expected_revision:
                raise RuntimeError("indicator_revision_conflict")
            source_hash = self._source_hash(value.source_code)
            duplicate = next((item for item in records if item is not record and item.get("sourceHash") == source_hash), None)
            if duplicate is not None:
                raise IndicatorSourceDuplicate(str(duplicate.get("id")))
            record.update({
                "revision": expected_revision + 1,
                "name": value.name,
                "description": value.description,
                "tags": value.tags,
                "sourceCiphertext": self._fernet.encrypt(value.source_code.encode()).decode("ascii"),
                "sourceHash": source_hash,
                "pineVersion": value.pine_version,
                "defaultInputs": value.default_inputs,
                "validationStatus": value.validation_status,
                "diagnostics": value.diagnostics,
                "sourceMetadata": value.source_metadata,
                "updatedAt": _utc_now(),
            })
            await self._save_records(owner, records)
            return self._to_model(record, include_source=True)  # type: ignore[return-value]

    async def delete(self, owner: str, indicator_id: str) -> None:
        async with self._lock:
            records = await self._load_records(owner)
            remaining = [item for item in records if item.get("id") != indicator_id]
            if len(remaining) == len(records):
                raise KeyError("indicator_not_found")
            await self._save_records(owner, remaining)
