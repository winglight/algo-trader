"""Feature extraction helpers for the trend probability models."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Mapping, MutableMapping, Optional, Sequence

import numpy as np

from src.ai_model_ops.schemas import FusionConfig, FusionStrategy

try:  # Python 3.9 fallback for environments without zoneinfo
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python <3.9 fallback
    ZoneInfo = None  # type: ignore[assignment]


@dataclass(frozen=True)
class ExtractedFeature:
    """Represents a single row of engineered features."""

    symbol: str
    interval: str
    timestamp: Optional[int]
    open: float
    high: float
    low: float
    close: float
    volume: float
    return_rate: float
    news_sentiment: float
    news_signal: Optional[str]


@dataclass(frozen=True)
class NewsSignalFeature:
    """Normalised representation of an external news sentiment signal."""

    sentiment: float
    confidence: float
    tag: Optional[str] = None
    model_version: Optional[str] = None

    @property
    def label(self) -> Optional[str]:
        return self.tag or self.model_version

    @classmethod
    def from_mapping(cls, payload: Mapping[str, object]) -> "NewsSignalFeature":
        sentiment = float(payload.get("sentiment", 0.0))
        confidence = float(payload.get("confidence", 0.0))
        tag = payload.get("tag")
        model_version = payload.get("model_version")
        if isinstance(tag, str):
            tag_value: Optional[str] = tag
        else:
            tag_value = None
        if isinstance(model_version, str):
            model_value: Optional[str] = model_version
        else:
            model_value = None
        return cls(sentiment=sentiment, confidence=confidence, tag=tag_value, model_version=model_value)


@dataclass(frozen=True)
class AggregatedNewsFeatures:
    """Container describing aggregated news features for a time window."""

    sentiment: float
    label: Optional[str]
    confidence: float


class FeatureExtractor:
    """Transforms raw market candles into model-ready features."""

    def __init__(
        self,
        *,
        sequence_length: int,
        fusion_defaults: Optional[FusionConfig] = None,
        news_signal_provider: Optional[
            Callable[[str, str, Optional[int]], Sequence[Mapping[str, object]]]
        ] = None,
    ) -> None:
        if sequence_length <= 0:
            raise ValueError("sequence_length must be greater than zero")
        self._sequence_length = sequence_length
        self._default_fusion = (
            fusion_defaults.model_copy() if fusion_defaults else FusionConfig()
        )
        self._news_signal_provider = news_signal_provider
        self._static_feature_builder = StaticFeatureBuilder()
        self._calendar_feature_builder = CalendarFeatureBuilder()

    @property
    def sequence_length(self) -> int:
        return self._sequence_length

    def transform(
        self,
        records: Sequence[Mapping[str, object]],
        *,
        symbol: str,
        interval: str,
        fusion: Optional[FusionConfig | Mapping[str, object]] = None,
        news_signals: Optional[Mapping[int, Sequence[Mapping[str, object]]]] = None,
        output_mode: str | object = "table",
        calendar_tz: str = "UTC",
        patch_params: Optional[Mapping[str, object]] = None,
        lob_records: Optional[Sequence[Mapping[str, object]]] = None,
        lob_depth_levels: int = 10,
        lob_time_steps: Optional[int] = None,
    ) -> object:
        """Convert raw candle data into structured feature dictionaries or tensors."""

        if hasattr(output_mode, "value"):
            mode_name = str(getattr(output_mode, "value"))
        else:
            mode_name = str(output_mode)
        mode = mode_name.lower()
        if mode not in {"table", "patch", "lob", "tft"}:
            raise ValueError(f"unsupported output_mode: {output_mode}")

        fusion_config = self._resolve_fusion_config(fusion)
        limited_records = list(records)[-self._sequence_length :] if records else []
        features: list[MutableMapping[str, object]] = []
        previous_close: Optional[float] = None
        override_signals = news_signals or {}

        closes: list[float] = []
        highs: list[float] = []
        lows: list[float] = []
        volumes: list[float] = []

        for record in limited_records:
            open_price = float(record.get("open", 0.0))
            high_price = float(record.get("high", open_price))
            low_price = float(record.get("low", open_price))
            close_price = float(record.get("close", open_price))
            volume = float(record.get("volume", 0.0))
            timestamp_raw = record.get("timestamp")
            timestamp = self._normalise_timestamp(timestamp_raw)

            if previous_close in (None, 0.0):
                base_return = 0.0
            else:
                base_return = (close_price - previous_close) / previous_close

            aggregated = AggregatedNewsFeatures(0.0, None, 0.0)
            if fusion_config.enable_news_features:
                aggregated = self._aggregate_news(
                    symbol,
                    interval,
                    timestamp,
                    fusion_config,
                    override_signals,
                )

            fused_return, applied_weight = self._apply_fusion(
                base_return, aggregated, fusion_config
            )
            news_label = aggregated.label or fusion_config.news_model_version

            spread = high_price - low_price
            body = close_price - open_price
            volatility = (spread / open_price) if open_price else 0.0
            close_to_open = (close_price / open_price) if open_price else 0.0
            log_volume = math.log(volume + 1.0)

            feature_row: MutableMapping[str, object] = {
                "symbol": symbol,
                "interval": interval,
                "timestamp": timestamp_raw,
                "open": open_price,
                "high": high_price,
                "low": low_price,
                "close": close_price,
                "volume": volume,
                "base_return_rate": base_return,
                "return_rate": fused_return,
                "news_sentiment": aggregated.sentiment,
                "news_signal": news_label,
                "news_confidence": aggregated.confidence,
                "news_weight_applied": applied_weight,
                "news_enabled": fusion_config.enable_news_features,
                "fusion_strategy": fusion_config.strategy.value,
                "news_model_version": fusion_config.news_model_version,
                "price_spread": spread,
                "candle_body": body,
                "body_direction": 1.0 if body > 0 else (-1.0 if body < 0 else 0.0),
                "intraday_volatility": volatility,
                "close_to_open_ratio": close_to_open,
                "log_volume": log_volume,
            }
            features.append(feature_row)
            previous_close = close_price

            closes.append(close_price)
            highs.append(high_price)
            lows.append(low_price)
            volumes.append(volume)

        if not features:
            if mode == "table":
                return tuple()
            if mode == "patch":
                params = dict(patch_params or {})
                patch_length = int(
                    params.get("patch_length", params.get("patch_len", self._sequence_length))
                    or self._sequence_length
                )
                stride = int(params.get("stride", 1) or 1)
                raw_feature_list = params.get(
                    "feature_list",
                    ("open", "high", "low", "close", "volume", "return_rate", "rsi", "vwap"),
                )
                feature_list = tuple(str(name) for name in raw_feature_list)
                empty_tensor = np.zeros((0, patch_length, len(feature_list)), dtype=np.float32)
                return PatchDataset(
                    tensor=empty_tensor,
                    feature_names=feature_list,
                    patch_length=patch_length,
                    stride=stride,
                )
            if mode == "lob":
                steps = int(lob_time_steps or self._sequence_length)
                tensor = np.zeros((0, lob_depth_levels, 4), dtype=np.float32)
                return LOBEncodedDataset(
                    tensor=tensor,
                    depth_levels=lob_depth_levels,
                    time_steps=min(steps, tensor.shape[0]),
                )
            # TFT mode
            observation_fields = (
                "open",
                "high",
                "low",
                "close",
                "volume",
                "return_rate",
                "rsi",
                "macd_line",
                "macd_signal",
                "macd_hist",
                "vwap",
            )
            observations = np.zeros((0, len(observation_fields)), dtype=np.float32)
            targets = np.zeros((0,), dtype=np.float32)
            return TFTFeatureSet(
                static_features={},
                temporal_features=tuple(),
                observations=observations,
                targets=targets,
            )

        rsi = IndicatorLibrary.compute_rsi(closes)
        macd_line, macd_signal, macd_hist = IndicatorLibrary.compute_macd(closes)
        vwap = IndicatorLibrary.compute_vwap(highs, lows, closes, volumes)

        calendar_features = self._calendar_feature_builder.build_time_features(
            limited_records, tz=calendar_tz
        )
        static_features = self._static_feature_builder.build_static_features(features)

        for idx, row in enumerate(features):
            if idx < len(rsi):
                row["rsi"] = float(rsi[idx])
            if idx < len(macd_line):
                row["macd_line"] = float(macd_line[idx])
                row["macd_signal"] = float(macd_signal[idx])
                row["macd_hist"] = float(macd_hist[idx])
            if idx < len(vwap):
                row["vwap"] = float(vwap[idx])

            if idx < len(calendar_features):
                row.update(calendar_features[idx])

            for key, value in static_features.items():
                row[f"static_{key}"] = value

        if mode == "table":
            return tuple(features)

        if mode == "patch":
            params = dict(patch_params or {})
            patch_length = int(params.get("patch_length", params.get("patch_len", self._sequence_length)))
            stride = int(params.get("stride", 1))
            raw_feature_list = params.get(
                "feature_list",
                ("open", "high", "low", "close", "volume", "return_rate", "rsi", "vwap"),
            )
            feature_list = tuple(str(name) for name in raw_feature_list)
            tensor = build_patch_tensor(features, patch_length, stride, feature_list)
            return PatchDataset(
                tensor=tensor,
                feature_names=feature_list,
                patch_length=patch_length,
                stride=stride,
            )

        if mode == "lob":
            source_records = lob_records or records
            steps = int(lob_time_steps or self._sequence_length)
            tensor = build_lob_tensor(source_records, lob_depth_levels, steps)
            return LOBEncodedDataset(
                tensor=tensor,
                depth_levels=lob_depth_levels,
                time_steps=tensor.shape[0],
            )

        # TFT mode
        observation_fields = (
            "open",
            "high",
            "low",
            "close",
            "volume",
            "return_rate",
            "rsi",
            "macd_line",
            "macd_signal",
            "macd_hist",
            "vwap",
        )
        observation_matrix: list[list[float]] = []
        for row in features:
            row_values: list[float] = []
            for field in observation_fields:
                value = row.get(field)
                try:
                    row_values.append(float(value))
                except (TypeError, ValueError):
                    row_values.append(0.0)
            observation_matrix.append(row_values)

        observations = np.asarray(observation_matrix, dtype=np.float32)
        targets = np.asarray([float(row.get("return_rate", 0.0)) for row in features], dtype=np.float32)
        return TFTFeatureSet(
            static_features=dict(static_features),
            temporal_features=tuple(calendar_features),
            observations=observations,
            targets=targets,
        )

    # Internal helpers -----------------------------------------------------
    def _resolve_fusion_config(
        self, fusion: Optional[FusionConfig | Mapping[str, object]]
    ) -> FusionConfig:
        if isinstance(fusion, FusionConfig):
            return fusion
        if isinstance(fusion, Mapping):
            return FusionConfig.model_validate(dict(fusion))
        return self._default_fusion.model_copy()

    def _normalise_timestamp(self, value: object) -> Optional[int]:
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        return None

    def _aggregate_news(
        self,
        symbol: str,
        interval: str,
        timestamp: Optional[int],
        fusion_config: FusionConfig,
        overrides: Mapping[int, Sequence[Mapping[str, object]]],
    ) -> AggregatedNewsFeatures:
        signals: list[NewsSignalFeature] = []

        if timestamp is not None and timestamp in overrides:
            for payload in overrides[timestamp]:
                if isinstance(payload, Mapping):
                    signals.append(NewsSignalFeature.from_mapping(payload))

        if self._news_signal_provider is not None:
            try:
                provided = self._news_signal_provider(symbol, interval, timestamp)
            except Exception:  # pragma: no cover - defensive, provider is pluggable.
                provided = []
            for payload in provided:
                if isinstance(payload, Mapping):
                    signals.append(NewsSignalFeature.from_mapping(payload))

        filtered = [
            signal
            for signal in signals
            if signal.confidence >= fusion_config.confidence_threshold
        ]
        if not filtered:
            return AggregatedNewsFeatures(0.0, None, 0.0)

        total_confidence = sum(signal.confidence for signal in filtered)
        if total_confidence <= 0.0:
            return AggregatedNewsFeatures(0.0, None, 0.0)

        weighted = sum(signal.sentiment * signal.confidence for signal in filtered)
        sentiment = weighted / total_confidence
        dominant = max(filtered, key=lambda signal: signal.confidence)
        averaged_confidence = min(1.0, total_confidence / len(filtered))

        return AggregatedNewsFeatures(sentiment=sentiment, label=dominant.label, confidence=averaged_confidence)

    def _apply_fusion(
        self,
        base_return: float,
        aggregated: AggregatedNewsFeatures,
        fusion_config: FusionConfig,
    ) -> tuple[float, float]:
        if not fusion_config.enable_news_features:
            return base_return, 0.0

        strategy = fusion_config.strategy
        if strategy is FusionStrategy.LATE or aggregated.confidence <= 0.0:
            return base_return, 0.0

        base_weight = fusion_config.resolved_news_weight()
        if strategy is FusionStrategy.EARLY:
            weight = base_weight
        else:  # MID
            weight = min(1.0, base_weight * aggregated.confidence)

        weight = max(0.0, min(1.0, weight))
        fused = base_return * (1.0 - weight) + aggregated.sentiment * weight
        return fused, weight


__all__ = [
    "AggregatedNewsFeatures",
    "CalendarFeatureBuilder",
    "ExtractedFeature",
    "FeatureExtractor",
    "IndicatorLibrary",
    "LOBEncodedDataset",
    "NewsSignalFeature",
    "PatchDataset",
    "StaticFeatureBuilder",
    "TFTFeatureSet",
    "build_lob_tensor",
    "build_patch_tensor",
]
@dataclass(frozen=True)
class PatchDataset:
    """Container describing a tensor generated for patch-based models."""

    tensor: np.ndarray
    feature_names: tuple[str, ...]
    patch_length: int
    stride: int


@dataclass(frozen=True)
class LOBEncodedDataset:
    """Container encapsulating an encoded limit order book tensor."""

    tensor: np.ndarray
    depth_levels: int
    time_steps: int


@dataclass(frozen=True)
class TFTFeatureSet:
    """Structured payload compatible with Temporal Fusion Transformer style models."""

    static_features: Mapping[str, float]
    temporal_features: Sequence[Mapping[str, float]]
    observations: np.ndarray
    targets: np.ndarray


class StaticFeatureBuilder:
    """Computes static statistics for an input window of market data."""

    def __init__(self, *, fields: Sequence[str] | None = None) -> None:
        self._fields = tuple(fields or ("close", "volume", "return_rate"))

    def build_static_features(
        self, records: Sequence[Mapping[str, object]]
    ) -> Mapping[str, float]:
        if not records:
            return {}

        aggregated: dict[str, float] = {}

        for field in self._fields:
            values: list[float] = []
            for record in records:
                value = record.get(field)
                if value is None:
                    continue
                try:
                    numeric = float(value)
                except (TypeError, ValueError):
                    continue
                values.append(numeric)

            if not values:
                continue

            array = np.asarray(values, dtype=float)
            aggregated[f"{field}_mean"] = float(np.mean(array))
            aggregated[f"{field}_std"] = float(np.std(array))
            aggregated[f"{field}_min"] = float(np.min(array))
            aggregated[f"{field}_max"] = float(np.max(array))

        aggregated["record_count"] = float(len(records))
        return aggregated


class CalendarFeatureBuilder:
    """Generates calendar-based features derived from timestamps."""

    def build_time_features(
        self,
        records: Sequence[Mapping[str, object]],
        tz: str = "UTC",
    ) -> Sequence[Mapping[str, float]]:
        if not records:
            return tuple()

        tzinfo = None
        if ZoneInfo is not None:
            try:
                tzinfo = ZoneInfo(tz)
            except Exception:  # pragma: no cover - invalid timezone handled gracefully
                tzinfo = timezone.utc
        else:  # pragma: no cover - Python <3.9
            tzinfo = timezone.utc

        features: list[Mapping[str, float]] = []

        for record in records:
            timestamp = record.get("timestamp")
            if isinstance(timestamp, (int, float)):
                dt = datetime.fromtimestamp(float(timestamp), tz=tzinfo)
            else:
                dt = None

            if dt is None:
                features.append({})
                continue

            features.append(
                {
                    "calendar_hour": float(dt.hour),
                    "calendar_minute": float(dt.minute),
                    "calendar_day_of_week": float(dt.weekday()),
                    "calendar_day_of_month": float(dt.day),
                    "calendar_month": float(dt.month),
                    "calendar_is_weekend": float(1 if dt.weekday() >= 5 else 0),
                }
            )

        return tuple(features)


class IndicatorLibrary:
    """Collection of light-weight technical indicators used by the pipeline."""

    @staticmethod
    def _compute_ema(values: np.ndarray, span: int) -> np.ndarray:
        if len(values) == 0:
            return np.asarray([], dtype=float)

        alpha = 2 / (span + 1)
        ema = np.zeros_like(values, dtype=float)
        ema[0] = values[0]
        for idx in range(1, len(values)):
            ema[idx] = alpha * values[idx] + (1 - alpha) * ema[idx - 1]
        return ema

    @staticmethod
    def compute_rsi(closes: Sequence[float], period: int = 14) -> np.ndarray:
        prices = np.asarray(list(closes), dtype=float)
        if len(prices) == 0:
            return np.asarray([], dtype=float)

        deltas = np.diff(prices, prepend=prices[0])
        gains = np.where(deltas > 0, deltas, 0.0)
        losses = np.where(deltas < 0, -deltas, 0.0)

        avg_gain = IndicatorLibrary._compute_ema(gains, period)
        avg_loss = IndicatorLibrary._compute_ema(losses, period)

        rs = np.divide(
            avg_gain,
            avg_loss,
            out=np.zeros_like(avg_gain),
            where=avg_loss != 0,
        )
        rsi = 100 - (100 / (1 + rs))
        return rsi

    @staticmethod
    def compute_macd(
        closes: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        prices = np.asarray(list(closes), dtype=float)
        if len(prices) == 0:
            empty = np.asarray([], dtype=float)
            return empty, empty, empty

        ema_fast = IndicatorLibrary._compute_ema(prices, fast)
        ema_slow = IndicatorLibrary._compute_ema(prices, slow)
        macd_line = ema_fast - ema_slow
        signal_line = IndicatorLibrary._compute_ema(macd_line, signal)
        histogram = macd_line - signal_line
        return macd_line, signal_line, histogram

    @staticmethod
    def compute_vwap(
        highs: Sequence[float],
        lows: Sequence[float],
        closes: Sequence[float],
        volumes: Sequence[float],
        window: Optional[int] = None,
    ) -> np.ndarray:
        highs_arr = np.asarray(list(highs), dtype=float)
        lows_arr = np.asarray(list(lows), dtype=float)
        closes_arr = np.asarray(list(closes), dtype=float)
        volumes_arr = np.asarray(list(volumes), dtype=float)

        typical_price = (highs_arr + lows_arr + closes_arr) / 3.0
        volume_price = typical_price * volumes_arr

        if window is None or window <= 1:
            cumulative_volume = np.cumsum(volumes_arr)
            cumulative_vp = np.cumsum(volume_price)
            with np.errstate(divide="ignore", invalid="ignore"):
                vwap = np.divide(
                    cumulative_vp,
                    cumulative_volume,
                    out=np.zeros_like(cumulative_vp),
                    where=cumulative_volume != 0,
                )
            return vwap

        vwap = np.zeros_like(typical_price)
        for idx in range(len(typical_price)):
            start = max(0, idx - window + 1)
            volume_slice = volumes_arr[start : idx + 1]
            vp_slice = volume_price[start : idx + 1]
            total_volume = volume_slice.sum()
            if total_volume == 0:
                vwap[idx] = 0.0
            else:
                vwap[idx] = vp_slice.sum() / total_volume
        return vwap


def build_patch_tensor(
    records: Sequence[Mapping[str, object]],
    patch_len: int,
    stride: int,
    feature_list: Sequence[str],
) -> np.ndarray:
    """Construct a tensor representation suitable for patch-based models."""

    if patch_len <= 0:
        raise ValueError("patch_len must be positive")
    if stride <= 0:
        raise ValueError("stride must be positive")

    if not records:
        return np.zeros((0, patch_len, len(feature_list)), dtype=np.float32)

    matrix = []
    for record in records:
        row = []
        for field in feature_list:
            value = record.get(field)
            try:
                row.append(float(value))
            except (TypeError, ValueError):
                row.append(0.0)
        matrix.append(row)

    data = np.asarray(matrix, dtype=np.float32)
    if len(data) < patch_len:
        return np.zeros((0, patch_len, len(feature_list)), dtype=np.float32)

    patches: list[np.ndarray] = []
    for start in range(0, len(data) - patch_len + 1, stride):
        end = start + patch_len
        if end > len(data):
            break
        patches.append(data[start:end])

    if not patches:
        return np.zeros((0, patch_len, len(feature_list)), dtype=np.float32)
    return np.stack(patches, axis=0)


def build_lob_tensor(
    order_book_records: Sequence[Mapping[str, object]],
    depth_levels: int,
    time_steps: int,
) -> np.ndarray:
    """Encode order book snapshots into a 3D tensor."""

    if depth_levels <= 0:
        raise ValueError("depth_levels must be positive")
    if time_steps <= 0:
        raise ValueError("time_steps must be positive")

    if not order_book_records:
        return np.zeros((0, depth_levels, 4), dtype=np.float32)

    selected = list(order_book_records)[-time_steps:]
    tensor = np.zeros((len(selected), depth_levels, 4), dtype=np.float32)

    for idx, snapshot in enumerate(selected):
        bids = snapshot.get("bids")
        asks = snapshot.get("asks")

        for level in range(depth_levels):
            bid_price = bid_size = ask_price = ask_size = 0.0

            if isinstance(bids, Sequence) and len(bids) > level:
                candidate = bids[level]
                if isinstance(candidate, Mapping):
                    bid_price = float(candidate.get("price", 0.0))
                    bid_size = float(candidate.get("size", 0.0))
                elif isinstance(candidate, Sequence):
                    try:
                        bid_price = float(candidate[0])
                        bid_size = float(candidate[1])
                    except (IndexError, TypeError, ValueError):
                        pass

            if isinstance(asks, Sequence) and len(asks) > level:
                candidate = asks[level]
                if isinstance(candidate, Mapping):
                    ask_price = float(candidate.get("price", 0.0))
                    ask_size = float(candidate.get("size", 0.0))
                elif isinstance(candidate, Sequence):
                    try:
                        ask_price = float(candidate[0])
                        ask_size = float(candidate[1])
                    except (IndexError, TypeError, ValueError):
                        pass

            tensor[idx, level, 0] = bid_price
            tensor[idx, level, 1] = bid_size
            tensor[idx, level, 2] = ask_price
            tensor[idx, level, 3] = ask_size

    return tensor
