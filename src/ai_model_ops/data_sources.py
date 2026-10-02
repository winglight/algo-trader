"""Utilities for resolving historical datasets prior to training."""

from __future__ import annotations

import asyncio
import logging
import os
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, MutableMapping, Optional, Sequence
from urllib.parse import urljoin

import httpx

from src.ai_model_ops import schemas
from src.ai_model_ops.dataset_cache import build_split_cache_id, normalise_timestamp
from src.ai.trend_probability.data.dataset_manager import (
    DatasetManager,
    DatasetSplit,
)
from ati_shared_sdk.common.market_data.storage import DataUnavailableError, HistoricalDataProvider, LocalDataIndexer
from ati_shared_sdk.common.predictive_models.config import TrainingLoopConfig
from ati_shared_sdk.common.market_data.api import (
    MarketDataAvailability,
    MarketDataBarPayload,
    MarketDataRangeResponse,
    MarketDataServiceClient,
    MarketDataServiceError,
)

LOGGER = logging.getLogger(__name__)


def _coerce_float(value: object, default: float) -> float:
    try:
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return float(value)
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _coerce_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _extract_news_signal_window(
    request: schemas.TrainingJobRequest,
) -> Optional[Mapping[str, object]]:
    window = request.news_signal_window
    if window is None:
        return None
    if isinstance(window, Mapping):
        return dict(window)
    model_dump = getattr(window, "model_dump", None)
    if callable(model_dump):
        return model_dump()
    return None


@dataclass(frozen=True)
class MarketDataSourceSettings:
    """Configuration controlling remote market data fetching."""

    base_url: Optional[str] = None
    timeout: float = 20.0
    enable_backfill: bool = False
    backfill_endpoint: Optional[str] = None
    backfill_token: Optional[str] = None

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    @classmethod
    def from_environment(cls) -> "MarketDataSourceSettings":
        base_url = os.getenv("AI_MODEL_OPS_MARKET_DATA_BASE_URL")
        timeout = _coerce_float(os.getenv("AI_MODEL_OPS_MARKET_DATA_TIMEOUT"), 20.0)
        backfill_endpoint = os.getenv("AI_MODEL_OPS_MARKET_BACKFILL_ENDPOINT")
        enable_backfill = _coerce_bool(
            os.getenv("AI_MODEL_OPS_MARKET_BACKFILL_ENABLED"), bool(backfill_endpoint)
        )
        token = os.getenv("AI_MODEL_OPS_MARKET_BACKFILL_TOKEN")
        return cls(
            base_url=base_url.strip() if base_url else None,
            timeout=timeout,
            enable_backfill=enable_backfill,
            backfill_endpoint=backfill_endpoint.strip() if backfill_endpoint else None,
            backfill_token=token.strip() if token else None,
        )


@dataclass(frozen=True)
class HistoricalDataResult:
    """Container describing resolved historical data."""

    train_records: Sequence[Mapping[str, object]]
    validation_records: Sequence[Mapping[str, object]]
    synthetic: bool
    triggered_backfill: bool
    availability: Optional[MarketDataAvailability]


@dataclass(frozen=True)
class ResolvedDatasetResult:
    """Container describing locally resolved dataset splits."""

    train_records: Sequence[Mapping[str, object]]
    validation_records: Sequence[Mapping[str, object]]
    data_fetch: Mapping[str, Any]


def generate_synthetic_rows(count: int, *, seed: Optional[int] = None) -> list[Mapping[str, object]]:
    """Generate fallback OHLCV rows when the market service is unavailable."""

    rng = random.Random(seed)
    price = 100.0
    rows: list[Mapping[str, object]] = []
    for index in range(max(0, count)):
        drift = rng.uniform(-1.5, 1.5)
        price = max(1.0, price + drift)
        open_price = price - drift * 0.25
        close_price = price + drift * 0.25
        high_price = max(open_price, close_price) + abs(drift) * 0.5
        low_price = min(open_price, close_price) - abs(drift) * 0.5
        rows.append(
            {
                "open": round(open_price, 6),
                "high": round(high_price, 6),
                "low": round(low_price, 6),
                "close": round(close_price, 6),
                "volume": round(1000 + abs(drift) * 25, 6),
                "timestamp": index,
            }
        )
    return rows


class HistoricalDataResolver:
    """Resolve training datasets via the market data service when available."""

    def __init__(
        self,
        settings: MarketDataSourceSettings,
        *,
        loop_config: Optional[TrainingLoopConfig] = None,
        dataset_manager: Optional[DatasetManager] = None,
        local_provider: Optional[HistoricalDataProvider] = None,
    ) -> None:
        self._settings = settings
        self._loop_config = loop_config or TrainingLoopConfig()
        self._dataset_manager = dataset_manager
        self._local_provider = local_provider

    def populate_request(
        self, request: schemas.TrainingJobRequest
    ) -> tuple[schemas.TrainingJobRequest, Optional[HistoricalDataResult | ResolvedDatasetResult]]:
        """Augment ``request`` with historical data when configured."""

        if request.train_dataset_id or request.validation_dataset_id or request.test_dataset_id:
            return request, None

        if not self._settings.enabled:
            result = self._load_local_dataset(request)
            if result is None:
                return request, None
            return request.model_copy(
                update={
                    "train_records": list(result.train_records),
                    "validation_records": list(result.validation_records),
                    "data_fetch": result.data_fetch,
                }
            ), result

        try:
            result = asyncio.run(self._load_historical(request))
        except RuntimeError as exc:
            LOGGER.warning("Historical data resolution failed: %s", exc)
            return request, None

        if result is None:
            local_result = self._load_local_dataset(request)
            if local_result is None:
                return request, None
            update: MutableMapping[str, object] = {
                "train_records": list(local_result.train_records),
                "validation_records": list(local_result.validation_records),
                "data_fetch": local_result.data_fetch,
            }
            return request.model_copy(update=update), local_result

        update: MutableMapping[str, object] = {}
        update["train_records"] = list(result.train_records)
        update["validation_records"] = list(result.validation_records)
        if result.synthetic:
            update["synthetic_rows"] = len(result.train_records)
        metadata: dict[str, Any] = {
            "provider": "synthetic" if result.synthetic else "market_data",
            "train_rows": len(result.train_records),
            "validation_rows": len(result.validation_records),
            "triggered_backfill": result.triggered_backfill,
        }
        if result.availability is not None:
            availability = result.availability
            metadata.update(
                {
                    "availability_status": availability.status,
                    "availability_start": availability.start.isoformat()
                    if availability.start
                    else None,
                    "availability_end": availability.end.isoformat()
                    if availability.end
                    else None,
                }
            )
        update["data_fetch"] = metadata
        return request.model_copy(update=update), result

    def _load_local_dataset(
        self, request: schemas.TrainingJobRequest
    ) -> Optional["ResolvedDatasetResult"]:
        if self._dataset_manager is None:
            return None

        dataset = self._load_local_split(request)
        if dataset is None:
            return None

        return dataset

    def _load_local_split(
        self, request: schemas.TrainingJobRequest
    ) -> Optional["ResolvedDatasetResult"]:
        provider = self._local_provider
        indexer: LocalDataIndexer | None = None
        if provider is None:
            base_path = Path(self._dataset_manager.cache_path).parent / "market-data"
            indexer = LocalDataIndexer(base_path)
            provider = HistoricalDataProvider(base_path, indexer=indexer)
            self._local_provider = provider
        elif isinstance(provider, HistoricalDataProvider):
            indexer = getattr(provider, "_indexer", None)

        availability = None
        try:
            if indexer is not None:
                availability = asyncio.run(
                    indexer.query_availability(  # type: ignore[union-attr]
                        request.symbol, request.timeframe, refresh=True
                    )
                )
        except RuntimeError:
            availability = None

        try:
            records = asyncio.run(
                provider.fetch_bars(
                    request.symbol,
                    request.timeframe,
                    start=_ensure_utc(request.start_at),
                    end=_ensure_utc(request.end_at),
                )
            )
        except (RuntimeError, DataUnavailableError):
            records = []

        if not records:
            return None

        normalized_records: list[Mapping[str, object]] = []
        for entry in records:
            candidate = dict(entry)
            ts = normalise_timestamp(candidate.get("timestamp"))
            if ts is not None:
                candidate["timestamp"] = int(ts.timestamp())
            normalized_records.append(candidate)

        train_records, validation_records = self._split_records(normalized_records)
        if not train_records or not validation_records:
            return None

        fusion = request.fusion
        news_window = _extract_news_signal_window(request)
        self._dataset_manager.prepare_split(
            train_records,
            DatasetSplit.TRAIN,
            fusion=fusion,
            news_signal_window=news_window,
        )
        self._dataset_manager.prepare_split(
            validation_records,
            DatasetSplit.VALIDATION,
            fusion=fusion,
            news_signal_window=news_window,
        )

        train_cache_id = build_split_cache_id(request.symbol, request.timeframe, DatasetSplit.TRAIN.value)
        validation_cache_id = build_split_cache_id(request.symbol, request.timeframe, DatasetSplit.VALIDATION.value)
        train_path = self._dataset_manager.cache_split(
            DatasetSplit.TRAIN,
            cache_id=train_cache_id,
        )
        validation_path = self._dataset_manager.cache_split(
            DatasetSplit.VALIDATION,
            cache_id=validation_cache_id,
        )

        data_fetch = {
            "provider": "local_cache",
            "train_rows": len(train_records),
            "validation_rows": len(validation_records),
            "train_cache_path": str(train_path),
            "validation_cache_path": str(validation_path),
        }
        if isinstance(availability, Mapping):
            data_fetch["availability_status"] = availability.get("status")
            data_fetch["availability_start"] = availability.get("start")
            data_fetch["availability_end"] = availability.get("end")

        return ResolvedDatasetResult(
            train_records=train_records,
            validation_records=validation_records,
            data_fetch=data_fetch,
        )

    def _split_records(
        self, records: Sequence[Mapping[str, object]]
    ) -> tuple[Sequence[Mapping[str, object]], Sequence[Mapping[str, object]]]:
        total = len(records)
        if total < self._loop_config.minimum_rows:
            return tuple(), tuple()
        validation_target = max(
            int(total * self._loop_config.validation_split),
            max(1, self._loop_config.minimum_rows // 2),
        )
        if validation_target >= total:
            return tuple(), tuple()
        train_split = tuple(records[: total - validation_target])
        validation_split = tuple(records[total - validation_target :])
        return train_split, validation_split

    async def _load_historical(
        self, request: schemas.TrainingJobRequest
    ) -> Optional[HistoricalDataResult]:
        assert self._settings.base_url  # guarded by enabled check

        client = MarketDataServiceClient(self._settings.base_url, timeout=self._settings.timeout)
        availability: Optional[MarketDataAvailability] = None
        triggered_backfill = False
        try:
            availability = await self._safe_fetch_availability(client, request)
            response = await self._safe_fetch_historical(client, request)
        except MarketDataServiceError as exc:
            LOGGER.warning("Market data fetch failed for %s/%s: %s", request.symbol, request.timeframe, exc)
            records = self._build_synthetic_dataset()
            return HistoricalDataResult(
                train_records=records["train"],
                validation_records=records["validation"],
                synthetic=True,
                triggered_backfill=False,
                availability=availability,
            )
        finally:
            await client.aclose()

        records = self._normalise_records(response)
        if not records["train"]:
            if self._settings.enable_backfill:
                triggered_backfill = await self._trigger_backfill(request, availability)
            fallback = self._build_synthetic_dataset()
            return HistoricalDataResult(
                train_records=fallback["train"],
                validation_records=fallback["validation"],
                synthetic=True,
                triggered_backfill=triggered_backfill,
                availability=availability,
            )

        if self._settings.enable_backfill and self._needs_backfill(availability, request):
            triggered_backfill = await self._trigger_backfill(request, availability)

        return HistoricalDataResult(
            train_records=records["train"],
            validation_records=records["validation"],
            synthetic=False,
            triggered_backfill=triggered_backfill,
            availability=availability,
        )

    async def _safe_fetch_availability(
        self, client: MarketDataServiceClient, request: schemas.TrainingJobRequest
    ) -> Optional[MarketDataAvailability]:
        try:
            return await client.fetch_availability(
                symbol=request.symbol, timeframe=request.timeframe, refresh=False
            )
        except MarketDataServiceError:
            LOGGER.debug("Market data availability probe failed", exc_info=True)
            return None

    async def _safe_fetch_historical(
        self, client: MarketDataServiceClient, request: schemas.TrainingJobRequest
    ) -> MarketDataRangeResponse:
        return await client.fetch_historical(
            symbol=request.symbol,
            timeframe=request.timeframe,
            start=_ensure_utc(request.start_at),
            end=_ensure_utc(request.end_at),
        )

    def _normalise_records(
        self, response: MarketDataRangeResponse
    ) -> Mapping[str, Sequence[Mapping[str, object]]]:
        bars = [self._convert_bar(entry) for entry in response.items if isinstance(entry, MarketDataBarPayload)]

        if not bars:
            return {"train": tuple(), "validation": tuple()}

        bars.sort(key=lambda row: row.get("timestamp", 0))
        total = len(bars)
        validation_target = max(
            int(total * self._loop_config.validation_split),
            max(1, self._loop_config.minimum_rows // 2),
        )
        if validation_target >= total:
            return {"train": tuple(), "validation": tuple()}

        train_split = bars[: total - validation_target]
        validation_split = bars[total - validation_target :]

        if len(train_split) < self._loop_config.minimum_rows:
            return {"train": tuple(), "validation": tuple()}

        return {"train": tuple(train_split), "validation": tuple(validation_split)}

    def _convert_bar(self, entry: MarketDataBarPayload) -> Mapping[str, object]:
        timestamp = None
        if entry.timestamp is not None:
            timestamp = int(entry.timestamp.astimezone(UTC).timestamp())
        return {
            "open": entry.open,
            "high": entry.high,
            "low": entry.low,
            "close": entry.close,
            "volume": entry.volume or 0.0,
            "timestamp": timestamp,
        }

    def _build_synthetic_dataset(self) -> Mapping[str, Sequence[Mapping[str, object]]]:
        synthetic_rows = max(self._loop_config.synthetic_rows, self._loop_config.minimum_rows)
        train_size = synthetic_rows
        validation_size = max(
            int(synthetic_rows * self._loop_config.validation_split),
            max(1, self._loop_config.minimum_rows // 2),
        )
        train_records = generate_synthetic_rows(train_size, seed=self._loop_config.data_seed)
        validation_records = generate_synthetic_rows(validation_size, seed=self._loop_config.data_seed + 1)
        return {"train": tuple(train_records), "validation": tuple(validation_records)}

    def _needs_backfill(
        self,
        availability: Optional[MarketDataAvailability],
        request: schemas.TrainingJobRequest,
    ) -> bool:
        if availability is None:
            return True
        if availability.status != "ready":
            return True
        request_start = _ensure_utc(request.start_at)
        request_end = _ensure_utc(request.end_at)
        if availability.start and availability.start > request_start:
            return True
        if availability.end and availability.end < request_end:
            return True
        return False

    async def _trigger_backfill(
        self,
        request: schemas.TrainingJobRequest,
        availability: Optional[MarketDataAvailability],
    ) -> bool:
        if not self._settings.enable_backfill:
            return False
        if not self._settings.base_url or not self._settings.backfill_endpoint:
            return False

        start = _ensure_utc(request.start_at)
        end = _ensure_utc(request.end_at)
        if availability is not None:
            start = availability.suggested_start or start
            end = availability.suggested_end or end

        if end <= start:
            end = _ensure_utc(request.end_at)

        endpoint = urljoin(
            self._settings.base_url.rstrip("/") + "/", self._settings.backfill_endpoint.lstrip("/")
        )
        headers: dict[str, str] = {}
        if self._settings.backfill_token:
            headers["Authorization"] = f"Bearer {self._settings.backfill_token}"

        payload = {
            "symbol": request.symbol,
            "data_type": request.timeframe,
            "start": start.isoformat(),
            "end": end.isoformat(),
        }

        async with httpx.AsyncClient(timeout=self._settings.timeout) as client:
            try:
                response = await client.post(endpoint, json=payload, headers=headers)
            except httpx.RequestError as exc:
                LOGGER.warning("Failed to trigger market backfill: %s", exc)
                return False

        if response.status_code >= 400:
            LOGGER.warning(
                "Backfill endpoint %s responded with %s: %s",
                endpoint,
                response.status_code,
                response.text,
            )
            return False

        LOGGER.info(
            "Triggered backfill for %s/%s covering %s → %s",
            request.symbol,
            request.timeframe,
            payload["start"],
            payload["end"],
        )
        return True
