"""Dataset management utilities for the trend probability models."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, List, Mapping, MutableMapping, Optional, Sequence

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from src.ai_model_ops.dependencies import AiModelOpsSettings
from src.ai_model_ops.schemas import FusionConfig
from ati_shared_sdk.common.news_client import NewsSignalExportClient

from .feature_extractor import (
    FeatureExtractor,
    LOBEncodedDataset,
    PatchDataset,
    TFTFeatureSet,
)


class DatasetSplit(str, Enum):
    """Supported dataset splits."""

    TRAIN = "train"
    VALIDATION = "validation"
    TEST = "test"


class DatasetOutputMode(str, Enum):
    """Supported output encodings for prepared datasets."""

    TABLE = "table"
    PATCH = "patch"
    LOB = "lob"
    TFT = "tft"


@dataclass
class DatasetArtifact:
    """Describes an artifact generated for a dataset split."""

    split: DatasetSplit
    path: Path


@dataclass
class NewsSignalCacheState:
    """Tracks the latest news signal export cached within the dataset manager."""

    start_at: datetime
    end_at: datetime
    model_version: Optional[str]
    updated_at: datetime


def _load_news_cache(path: Path) -> Mapping[int, Sequence[Mapping[str, object]]]:
    """Load pre-generated news signals used to enrich the feature pipeline."""

    if not path.exists():
        return {}

    try:
        with path.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, ValueError, TypeError):  # pragma: no cover - defensive.
        return {}

    if isinstance(payload, Mapping):
        payload = payload.get("signals", [])

    cache: dict[int, list[Mapping[str, object]]] = {}
    if not isinstance(payload, Sequence):
        return cache

    for entry in payload:
        if not isinstance(entry, Mapping):
            continue
        timestamp = entry.get("timestamp")
        if not isinstance(timestamp, int):
            continue
        cache.setdefault(timestamp, []).append(dict(entry))
    return cache


def _resolve_news_service_url() -> Optional[str]:
    candidates = (
        os.getenv("AI_MODEL_OPS_NEWS_SERVICE_URL"),
        os.getenv("NEWS_SERVICE_URL"),
    )
    for candidate in candidates:
        if candidate:
            return candidate.strip()
    return "http://127.0.0.1:8107"


def _parse_datetime(value: object) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _normalize_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class DatasetManager:
    """Coordinates dataset preparation, caching, and artifact materialization."""

    def __init__(
        self,
        *,
        cache_path: Path,
        artifact_base_path: Path,
        default_symbol: str,
        default_interval: str,
        sequence_length: int,
        feature_extractor: Optional[FeatureExtractor] = None,
        fusion_defaults: Optional[FusionConfig] = None,
        news_signal_cache: Optional[Mapping[int, Sequence[Mapping[str, object]]]] = None,
        news_signal_provider: Optional[
            Callable[[str, str, Optional[int]], Sequence[Mapping[str, object]]]
        ] = None,
        news_signal_client: Optional[NewsSignalExportClient] = None,
        news_signal_cache_ttl_seconds: int = 300,
    ) -> None:
        self._cache_path = cache_path
        self._artifact_base_path = artifact_base_path
        self._default_symbol = default_symbol
        self._default_interval = default_interval
        self._sequence_length = sequence_length
        self._fusion_defaults = fusion_defaults.model_copy() if fusion_defaults else FusionConfig()
        self._news_signal_client = news_signal_client
        self._news_signal_cache_state: Optional[NewsSignalCacheState] = None
        self._news_signal_cache_ttl_seconds = max(int(news_signal_cache_ttl_seconds), 60)
        provider = news_signal_provider or self._provide_news_signals
        self._feature_extractor = feature_extractor or FeatureExtractor(
            sequence_length=sequence_length,
            fusion_defaults=self._fusion_defaults,
            news_signal_provider=provider,
        )
        self._datasets: MutableMapping[str, Any] = {}
        self._news_signal_cache = dict(news_signal_cache or {})

        self._cache_path.mkdir(parents=True, exist_ok=True)
        self._artifact_base_path.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_settings(
        cls,
        settings: AiModelOpsSettings,
        *,
        feature_extractor: Optional[FeatureExtractor] = None,
        cache_path: Optional[Path] = None,
        artifact_base_path: Optional[Path] = None,
        news_signal_loader: Optional[
            Callable[[str, str, Optional[int]], Sequence[Mapping[str, object]]]
        ] = None,
    ) -> "DatasetManager":
        """Build a dataset manager using the shared AI Model Ops settings."""

        data_settings = settings.data
        resolved_cache_path = Path(cache_path or data_settings.cache_path)
        resolved_artifact_path = Path(artifact_base_path or settings.artifact_base_path)
        fusion_defaults = settings.integration.fusion
        news_cache = _load_news_cache(Path(fusion_defaults.signal_cache_path))
        news_service_url = _resolve_news_service_url()
        news_signal_client = (
            NewsSignalExportClient(news_service_url) if news_service_url else None
        )
        cache_ttl_env = os.getenv("AI_MODEL_OPS_NEWS_SIGNAL_CACHE_TTL_SECONDS")
        if cache_ttl_env and cache_ttl_env.isdigit():
            cache_ttl_seconds = int(cache_ttl_env)
        else:
            cache_ttl_seconds = 300

        return cls(
            cache_path=resolved_cache_path,
            artifact_base_path=resolved_artifact_path,
            default_symbol=data_settings.default_symbol,
            default_interval=data_settings.default_interval,
            sequence_length=data_settings.sequence_length,
            feature_extractor=feature_extractor,
            fusion_defaults=FusionConfig(
                enable_news_features=fusion_defaults.enabled,
                strategy=fusion_defaults.strategy,
                confidence_threshold=fusion_defaults.confidence_threshold,
                news_weight=fusion_defaults.news_weight,
                news_model_version=fusion_defaults.news_model_version,
            ),
            news_signal_cache=news_cache,
            news_signal_provider=news_signal_loader,
            news_signal_client=news_signal_client,
            news_signal_cache_ttl_seconds=cache_ttl_seconds,
        )

    @property
    def cache_path(self) -> Path:
        return self._cache_path

    @property
    def artifact_base_path(self) -> Path:
        return self._artifact_base_path

    @property
    def default_symbol(self) -> str:
        return self._default_symbol

    @property
    def default_interval(self) -> str:
        return self._default_interval

    @property
    def sequence_length(self) -> int:
        return self._sequence_length

    def prepare_split(
        self,
        raw_records: Sequence[Mapping[str, object]],
        split: DatasetSplit,
        *,
        symbol: Optional[str] = None,
        interval: Optional[str] = None,
        fusion: Optional[FusionConfig | Mapping[str, object]] = None,
        output_mode: DatasetOutputMode = DatasetOutputMode.TABLE,
        patch_params: Optional[Mapping[str, object]] = None,
        lob_records: Optional[Sequence[Mapping[str, object]]] = None,
        lob_depth: int = 10,
        lob_time_steps: Optional[int] = None,
        calendar_tz: str = "UTC",
        news_signal_window: Optional[Mapping[str, object]] = None,
    ) -> Any:
        """Extract features for a dataset split and cache the result in memory."""

        target_symbol = symbol or self._default_symbol
        target_interval = interval or self._default_interval
        mode_value = output_mode.value if isinstance(output_mode, DatasetOutputMode) else str(output_mode)
        fusion_config = self._coerce_fusion_config(fusion)
        if fusion_config.enable_news_features:
            self._refresh_news_signal_cache(
                raw_records=raw_records,
                window_payload=news_signal_window,
                model_version=fusion_config.news_model_version,
            )

        features = self._feature_extractor.transform(
            raw_records,
            symbol=target_symbol,
            interval=target_interval,
            fusion=fusion_config,
            news_signals=self._news_signal_cache,
            output_mode=mode_value,
            patch_params=patch_params,
            lob_records=lob_records,
            lob_depth_levels=lob_depth,
            lob_time_steps=lob_time_steps,
            calendar_tz=calendar_tz,
        )
        self._datasets[split.value] = features
        return features

    def get_split(self, split: DatasetSplit) -> Any:
        """Retrieve a prepared dataset split."""

        data = self._datasets.get(split.value)
        if data is None:
            raise KeyError(f"split '{split.value}' has not been prepared")
        if isinstance(data, list):
            return tuple(data)
        return data

    def list_splits(self) -> Sequence[DatasetSplit]:
        """Return a tuple of available splits."""

        return tuple(DatasetSplit(split) for split in self._datasets.keys())

    def to_artifact(self, job_id: str, split: DatasetSplit) -> DatasetArtifact:
        """Persist a prepared dataset split under the job artifacts directory."""

        dataset = self._datasets.get(split.value)
        if dataset is None:
            raise KeyError(f"split '{split.value}' has not been prepared")

        target_dir = self._artifact_base_path / job_id / "datasets"
        target_dir.mkdir(parents=True, exist_ok=True)

        if isinstance(dataset, (PatchDataset, LOBEncodedDataset, TFTFeatureSet)) or hasattr(
            dataset, "tensor"
        ):
            export_format = "npz"
        else:
            export_format = "json"

        path = self.export_split(job_id, split, export_format, target_dir)
        return DatasetArtifact(split=split, path=path)

    def cache_split(
        self,
        split: DatasetSplit,
        *,
        format: str = "json",
        cache_id: str | None = None,
    ) -> Path:
        """Persist a prepared split into the dataset cache."""

        dataset = self._datasets.get(split.value)
        if dataset is None:
            raise KeyError(f"split '{split.value}' has not been prepared")

        fmt = format.lower()
        if fmt not in {"json", "parquet", "npz"}:
            raise ValueError(f"unsupported cache format: {format}")

        if cache_id:
            target_path = self._cache_path / f"{cache_id}.{fmt}"
            return self.export_split("cache", split, fmt, target_path)
        return self.export_split("cache", split, fmt, self._cache_path)

    def cache_tensor_split(
        self,
        job_id: str,
        split: DatasetSplit,
        tensor: np.ndarray,
        *,
        kind: str,
    ) -> Path:
        """Persist an arbitrary tensor representation associated with a split."""

        if not isinstance(tensor, np.ndarray):
            raise TypeError("tensor must be a numpy.ndarray instance")

        suffix = f"_{kind}" if kind else ""
        target_dir = self._cache_path / job_id
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = target_dir / f"{split.value}{suffix}.npz"
        np.savez_compressed(target_path, tensor=tensor)
        return target_path

    def export_split(
        self,
        job_id: str,
        split: DatasetSplit,
        format: str,
        output_path: Path,
    ) -> Path:
        """Export a prepared split in the desired format to the given path."""

        dataset = self._datasets.get(split.value)
        if dataset is None:
            raise KeyError(f"split '{split.value}' has not been prepared")

        fmt = format.lower()
        if fmt not in {"json", "parquet", "npz"}:
            raise ValueError(f"unsupported export format: {format}")

        if output_path.is_dir() or output_path.suffix == "":
            target_dir = output_path if output_path.is_dir() else output_path
            target_dir.mkdir(parents=True, exist_ok=True)
            target_path = target_dir / f"{split.value}.{fmt}"
        else:
            target_path = output_path
            target_path.parent.mkdir(parents=True, exist_ok=True)

        if fmt in {"json", "parquet"}:
            if not isinstance(dataset, Sequence):
                raise TypeError(
                    "tabular exports require the dataset to be a sequence of mappings"
                )
            tabular_rows: list[Mapping[str, object]] = []
            for row in dataset:
                if not isinstance(row, Mapping):
                    raise TypeError(
                        "tabular exports require items to be mapping-compatible"
                    )
                tabular_rows.append(dict(row))

            if fmt == "json":
                with target_path.open("w", encoding="utf-8") as stream:
                    json.dump(tabular_rows, stream, ensure_ascii=False, indent=2)
            else:  # parquet
                table = pa.Table.from_pylist(tabular_rows)
                pq.write_table(table, target_path)
            return target_path

        # NPZ export handling
        if isinstance(dataset, PatchDataset):
            np.savez_compressed(
                target_path,
                tensor=dataset.tensor,
                feature_names=np.asarray(dataset.feature_names, dtype=object),
                patch_length=dataset.patch_length,
                stride=dataset.stride,
                job_id=job_id,
            )
            return target_path

        if isinstance(dataset, LOBEncodedDataset):
            np.savez_compressed(
                target_path,
                tensor=dataset.tensor,
                depth_levels=dataset.depth_levels,
                time_steps=dataset.time_steps,
                job_id=job_id,
            )
            return target_path

        if isinstance(dataset, TFTFeatureSet):
            np.savez_compressed(
                target_path,
                observations=dataset.observations,
                targets=dataset.targets,
                static=json.dumps(dataset.static_features),
                temporal=json.dumps(list(dataset.temporal_features)),
                job_id=job_id,
            )
            return target_path

        if isinstance(dataset, np.ndarray):
            np.savez_compressed(target_path, tensor=dataset, job_id=job_id)
            return target_path

        if hasattr(dataset, "tensor") and isinstance(dataset.tensor, np.ndarray):
            np.savez_compressed(target_path, tensor=dataset.tensor, job_id=job_id)
            return target_path

        raise TypeError(
            "npz export requires a dataset with a tensor attribute or numpy.ndarray"
        )

    def load_cached_split(
        self,
        split: DatasetSplit,
        *,
        cache_id: str | None = None,
    ) -> Sequence[Mapping[str, object]]:
        """Load a split from the on-disk cache into memory."""

        target_name = cache_id or split.value
        target_path = self._cache_path / f"{target_name}.json"
        if not target_path.exists():
            raise FileNotFoundError(f"cached split '{split.value}' not found at {target_path}")

        with target_path.open("r", encoding="utf-8") as stream:
            loaded: List[Mapping[str, object]] = json.load(stream)
        self._datasets[split.value] = list(loaded)
        return tuple(loaded)

    def iter_cached_splits(self) -> Iterable[DatasetSplit]:
        """Iterate over cached splits available on disk."""

        seen: set[str] = set()
        for path in sorted(self._cache_path.glob("*")):
            if not path.is_file():
                continue
            if path.suffix not in {".json", ".parquet", ".npz"}:
                continue
            stem = path.stem.split("_")[0]
            try:
                split = DatasetSplit(stem)
            except ValueError:
                continue
            if split.value in seen:
                continue
            seen.add(split.value)
            yield split

    def _coerce_fusion_config(
        self, fusion: Optional[FusionConfig | Mapping[str, object]]
    ) -> FusionConfig:
        if isinstance(fusion, FusionConfig):
            return fusion
        if isinstance(fusion, Mapping):
            return FusionConfig.model_validate(dict(fusion))
        return self._fusion_defaults.model_copy()

    def _refresh_news_signal_cache(
        self,
        *,
        raw_records: Sequence[Mapping[str, object]],
        window_payload: Optional[Mapping[str, object]],
        model_version: Optional[str],
    ) -> None:
        if self._news_signal_client is None:
            return
        window = self._resolve_signal_window(raw_records, window_payload)
        if window is None:
            return
        start_at, end_at = window
        if self._is_cache_valid(start_at, end_at, model_version):
            return

        try:
            exported = self._news_signal_client.export_signals(
                start_at=start_at,
                end_at=end_at,
                model_version=model_version,
            )
        except Exception:  # pragma: no cover - defensive fallback on remote errors.
            return
        self._news_signal_cache = self._index_exported_signals(exported)
        self._news_signal_cache_state = NewsSignalCacheState(
            start_at=_normalize_datetime(start_at),
            end_at=_normalize_datetime(end_at),
            model_version=model_version,
            updated_at=datetime.now(UTC),
        )

    def _resolve_signal_window(
        self,
        raw_records: Sequence[Mapping[str, object]],
        window_payload: Optional[Mapping[str, object]],
    ) -> Optional[tuple[datetime, datetime]]:
        start_at = _parse_datetime(window_payload.get("start_at")) if window_payload else None
        end_at = _parse_datetime(window_payload.get("end_at")) if window_payload else None

        if start_at and end_at:
            return (_normalize_datetime(start_at), _normalize_datetime(end_at))

        if not raw_records:
            return None

        timestamps: list[int] = []
        for record in raw_records:
            timestamp = record.get("timestamp")
            if isinstance(timestamp, (int, float)):
                timestamps.append(int(timestamp))

        if not timestamps:
            return None

        min_ts = min(timestamps)
        max_ts = max(timestamps)
        start = datetime.fromtimestamp(min_ts, tz=UTC)
        end = datetime.fromtimestamp(max_ts, tz=UTC)
        return (start, end)

    def _is_cache_valid(
        self, start_at: datetime, end_at: datetime, model_version: Optional[str]
    ) -> bool:
        state = self._news_signal_cache_state
        if state is None:
            return False
        if state.model_version != model_version:
            return False
        if datetime.now(UTC) - state.updated_at > timedelta(seconds=self._news_signal_cache_ttl_seconds):
            return False
        start_at = _normalize_datetime(start_at)
        end_at = _normalize_datetime(end_at)
        return state.start_at <= start_at and state.end_at >= end_at

    def _index_exported_signals(
        self, signals: Sequence[Mapping[str, object]]
    ) -> Mapping[int, Sequence[Mapping[str, object]]]:
        cache: dict[int, list[Mapping[str, object]]] = {}
        for entry in signals:
            timestamp = entry.get("timestamp")
            if not isinstance(timestamp, int):
                continue
            cache.setdefault(timestamp, []).append(dict(entry))
        return cache

    def _provide_news_signals(
        self, symbol: str, interval: str, timestamp: Optional[int]
    ) -> Sequence[Mapping[str, object]]:
        if timestamp is None:
            return tuple()
        return tuple(self._news_signal_cache.get(timestamp, ()))
