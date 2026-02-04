"""Dataset registry for AI Model Ops dataset definitions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Iterable, Mapping, Sequence
from uuid import uuid4

from . import schemas

DEFAULT_DATASET_REGISTRY_PATH = Path("data/ai_model_ops/datasets.json")


@dataclass(frozen=True)
class DatasetRegistrySettings:
    path: Path = DEFAULT_DATASET_REGISTRY_PATH


class DatasetRegistry:
    """JSON-backed registry for dataset definitions."""

    def __init__(self, settings: DatasetRegistrySettings | None = None) -> None:
        self._settings = settings or DatasetRegistrySettings()
        self._lock = RLock()

    @property
    def path(self) -> Path:
        return self._settings.path

    def list(self) -> Sequence[schemas.DatasetDefinition]:
        with self._lock:
            payload = self._read_all()
            definitions = [self._to_definition(item) for item in payload]
            definitions.sort(key=lambda item: item.created_at, reverse=True)
            return tuple(definitions)

    def get(self, dataset_id: str) -> schemas.DatasetDefinition | None:
        with self._lock:
            payload = self._read_all()
            for item in payload:
                if item.get("id") == dataset_id:
                    return self._to_definition(item)
        return None

    def create(self, request: schemas.DatasetSplitCreateRequest) -> schemas.DatasetDefinition:
        with self._lock:
            payload = self._read_all()
            now = datetime.now(UTC)
            canonical_start = self._ensure_utc(request.start_at)
            canonical_end = self._ensure_utc(request.end_at)
            base_id = _build_dataset_id(
                request.symbol,
                request.interval,
                request.split,
                canonical_start,
                canonical_end,
            )
            existing = _find_definition(payload, request, canonical_start, canonical_end)
            if existing is not None:
                definition = self._to_definition(existing)
                updated = definition.model_copy(update={"updated_at": now})
                self._upsert(payload, updated)
                self._write_all(payload)
                return updated

            dataset_id = base_id
            if any(entry.get("id") == dataset_id for entry in payload):
                dataset_id = f"{base_id}__{uuid4().hex[:6]}"

            definition = schemas.DatasetDefinition(
                id=dataset_id,
                symbol=request.symbol,
                interval=request.interval,
                split=request.split,
                start_at=canonical_start,
                end_at=canonical_end,
                created_at=now,
                updated_at=now,
            )
            payload.append(definition.model_dump(mode="json", by_alias=True))
            self._write_all(payload)
            return definition

    def delete(self, dataset_id: str) -> bool:
        with self._lock:
            payload = self._read_all()
            initial = len(payload)
            payload = [item for item in payload if item.get("id") != dataset_id]
            if len(payload) == initial:
                return False
            self._write_all(payload)
            return True

    def _read_all(self) -> list[dict[str, object]]:
        if not self.path.exists():
            return []
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError, TypeError):
            return []
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        return []

    def _write_all(self, payload: list[dict[str, object]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
        tmp_path.replace(self.path)

    def _to_definition(self, payload: Mapping[str, object]) -> schemas.DatasetDefinition:
        return schemas.DatasetDefinition.model_validate(payload)

    def _upsert(self, payload: list[dict[str, object]], definition: schemas.DatasetDefinition) -> None:
        for idx, item in enumerate(payload):
            if item.get("id") == definition.id:
                payload[idx] = definition.model_dump(mode="json", by_alias=True)
                return
        payload.append(definition.model_dump(mode="json", by_alias=True))

    @staticmethod
    def _ensure_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class DatasetDefinitionResolver:
    """Load dataset records from the market-data store based on dataset definitions."""

    def __init__(
        self,
        registry: DatasetRegistry,
        *,
        provider,
    ) -> None:
        self._registry = registry
        self._provider = provider

    def get(self, dataset_id: str) -> schemas.DatasetDefinition | None:
        return self._registry.get(dataset_id)

    def resolve(self, dataset_id: str) -> tuple[schemas.DatasetDefinition, Sequence[Mapping[str, object]]]:
        definition = self._registry.get(dataset_id)
        if definition is None:
            raise KeyError(f"Dataset definition not found: {dataset_id}")
        records = _fetch_records(
            self._provider,
            definition.symbol,
            definition.interval,
            definition.start_at,
            definition.end_at,
        )
        return definition, records


def _find_definition(
    payload: Iterable[Mapping[str, object]],
    request: schemas.DatasetSplitCreateRequest,
    start_at: datetime,
    end_at: datetime,
) -> Mapping[str, object] | None:
    for item in payload:
        if str(item.get("symbol")) != request.symbol:
            continue
        if str(item.get("interval")) != request.interval:
            continue
        if str(item.get("split")) != request.split:
            continue
        if _parse_datetime(item.get("startAt") or item.get("start_at")) != start_at:
            continue
        if _parse_datetime(item.get("endAt") or item.get("end_at")) != end_at:
            continue
        return item
    return None


def _parse_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def _build_dataset_id(
    symbol: str, interval: str, split: str, start_at: datetime, end_at: datetime
) -> str:
    start_ts = int(start_at.timestamp())
    end_ts = int(end_at.timestamp())
    safe_symbol = symbol.strip().lower()
    safe_interval = interval.strip().lower()
    safe_split = split.strip().lower()
    return f"{safe_symbol}__{safe_interval}__{safe_split}__{start_ts}-{end_ts}"


def _fetch_records(provider, symbol: str, interval: str, start_at: datetime, end_at: datetime):
    import asyncio

    return asyncio.run(
        provider.fetch_bars(
            symbol,
            interval,
            start=start_at,
            end=end_at,
        )
    )


__all__ = [
    "DatasetRegistry",
    "DatasetRegistrySettings",
    "DatasetDefinitionResolver",
    "DEFAULT_DATASET_REGISTRY_PATH",
]
