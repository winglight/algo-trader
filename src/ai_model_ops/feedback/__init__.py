"""Feedback dataset builders for AI Model Ops."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.ai_model_ops.dependencies import AiModelOpsSettings
from src.ai_model_ops.metrics import record_data_quality
from ati_shared_sdk.database import StrategyFeedbackRepository
from ati_shared_sdk.database.engine import create_async_engine
from ati_shared_sdk.database.settings import DatabaseSettings

__all__ = [
    "FeedbackDatasetBuildResult",
    "FeedbackDatasetBuilder",
    "build_feedback_dataset",
    "load_feedback_samples",
    "prepare_feedback_training_split",
]

_STATE_FILE = "feedback.meta.json"
_DATA_FILE = "feedback.jsonl"


@dataclass(slots=True)
class FeedbackDatasetBuildResult:
    cache_path: Path
    rows_added: int
    total_rows: int
    last_id: int
    updated_at: datetime


class FeedbackDatasetBuilder:
    """Builds incremental feedback datasets from strategy feedback records."""

    def __init__(
        self,
        repository: StrategyFeedbackRepository,
        *,
        cache_path: Path,
        default_symbol: str,
        default_interval: str,
    ) -> None:
        self._repository = repository
        self._cache_path = cache_path
        self._default_symbol = default_symbol
        self._default_interval = default_interval
        self._state_path = cache_path / _STATE_FILE
        self._data_path = cache_path / _DATA_FILE
        self._cache_path.mkdir(parents=True, exist_ok=True)

    async def build_incremental(self, *, limit: int = 1000) -> FeedbackDatasetBuildResult:
        state = _load_state(self._state_path)
        last_id = state.get("last_id", 0)
        total_rows = state.get("total_rows", 0)

        rows = await self._repository.fetch_since(last_id=last_id, limit=limit)
        if not rows:
            return FeedbackDatasetBuildResult(
                cache_path=self._cache_path,
                rows_added=0,
                total_rows=total_rows,
                last_id=last_id,
                updated_at=datetime.now(UTC),
            )

        samples: list[Mapping[str, Any]] = []
        for row in rows:
            sample = self._row_to_sample(row)
            if sample:
                samples.append(sample)

        if samples:
            with self._data_path.open("a", encoding="utf-8") as stream:
                for sample in samples:
                    stream.write(json.dumps(sample, ensure_ascii=False))
                    stream.write("\n")

        last_id = max(last_id, int(rows[-1].get("id", last_id)))
        total_rows += len(samples)
        updated_at = datetime.now(UTC)
        _write_state(
            self._state_path,
            {
                "last_id": last_id,
                "total_rows": total_rows,
                "updated_at": updated_at.isoformat(),
            },
        )
        _record_quality_metrics("strategy_feedback", samples)

        return FeedbackDatasetBuildResult(
            cache_path=self._cache_path,
            rows_added=len(samples),
            total_rows=total_rows,
            last_id=last_id,
            updated_at=updated_at,
        )

    def _row_to_sample(self, row: Mapping[str, Any]) -> Mapping[str, Any] | None:
        fill_price = _coerce_float(row.get("fill_price"))
        fill_quantity = _coerce_float(row.get("fill_quantity"))
        if fill_price is None or fill_quantity is None:
            return None
        timestamp = _parse_timestamp(row.get("filled_at")) or _parse_timestamp(row.get("signal_timestamp"))
        return_rate = _coerce_float(row.get("return_rate"))
        if return_rate is None:
            return_rate = _compute_return_rate(
                fill_price,
                fill_quantity,
                _coerce_float(row.get("realized_pnl")),
            )
        return {
            "symbol": _coerce_symbol(row.get("symbol"), self._default_symbol),
            "interval": self._default_interval,
            "timestamp": timestamp,
            "open": fill_price,
            "high": fill_price,
            "low": fill_price,
            "close": fill_price,
            "volume": fill_quantity,
            "return_rate": return_rate or 0.0,
            "prediction_probability": _coerce_float(row.get("prediction_probability")),
            "policy_score": _coerce_float(row.get("policy_score")),
            "news_confidence": _coerce_float(row.get("news_confidence")),
            "model_version": row.get("model_version"),
            "signal_deviation": _coerce_float(row.get("signal_deviation")),
            "order_id": row.get("order_id"),
            "strategy_id": row.get("strategy_id"),
            "strategy_name": row.get("strategy_name"),
            "filled_at": row.get("filled_at"),
        }


async def build_feedback_dataset(
    settings: AiModelOpsSettings,
    *,
    batch_limit: int = 1000,
) -> FeedbackDatasetBuildResult | None:
    """Build or append feedback samples using the configured database."""

    try:
        db_settings = DatabaseSettings.from_env()
    except ValueError:
        return None

    engine = create_async_engine(db_settings)
    repository = StrategyFeedbackRepository(engine.session_factory(), ensure_schema=True)
    builder = FeedbackDatasetBuilder(
        repository,
        cache_path=Path(settings.data.cache_path) / "feedback",
        default_symbol=settings.data.default_symbol,
        default_interval=settings.data.default_interval,
    )
    try:
        result = await builder.build_incremental(limit=batch_limit)
    finally:
        await engine.dispose()
    return result


def load_feedback_samples(cache_path: Path, *, limit: int | None = None) -> Sequence[Mapping[str, Any]]:
    """Load cached feedback samples from disk."""

    data_path = cache_path / _DATA_FILE
    if not data_path.exists():
        return tuple()
    samples: list[Mapping[str, Any]] = []
    with data_path.open("r", encoding="utf-8") as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(payload, Mapping):
                samples.append(dict(payload))
            if limit is not None and len(samples) >= limit:
                break
    return tuple(samples)


def prepare_feedback_training_split(
    samples: Sequence[Mapping[str, Any]],
    *,
    validation_ratio: float = 0.2,
) -> tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]]:
    """Split feedback samples into train/validation datasets."""

    if not samples:
        return tuple(), tuple()
    ratio = max(0.0, min(validation_ratio, 0.5))
    split_index = max(1, int(len(samples) * (1.0 - ratio)))
    train = list(samples[:split_index])
    validation = list(samples[split_index:])
    if not validation:
        validation = train[-max(1, len(train) // 5) :]
    return tuple(train), tuple(validation)


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as stream:
            payload = json.load(stream)
    except (OSError, ValueError, TypeError):
        return {}
    if isinstance(payload, Mapping):
        return dict(payload)
    return {}


def _write_state(path: Path, payload: Mapping[str, Any]) -> None:
    try:
        with path.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
    except OSError:
        return


def _coerce_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_symbol(value: Any, fallback: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip().upper()
    return fallback


def _parse_timestamp(value: Any) -> int | None:
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return int(parsed.timestamp())
    if isinstance(value, datetime):
        parsed = value if value.tzinfo else value.replace(tzinfo=UTC)
        return int(parsed.timestamp())
    return None


def _compute_return_rate(
    fill_price: float | None,
    fill_quantity: float | None,
    realized_pnl: float | None,
) -> float | None:
    if fill_price is None or fill_quantity is None or realized_pnl is None:
        return None
    notional = abs(fill_price * fill_quantity)
    if notional <= 0:
        return None
    return realized_pnl / notional


def _record_quality_metrics(dataset: str, samples: Sequence[Mapping[str, Any]]) -> None:
    if not samples:
        return
    missing_return_rate = sum(1 for sample in samples if sample.get("return_rate") in (None, 0.0))
    missing_price = sum(1 for sample in samples if sample.get("close") in (None, 0.0))
    metrics = {
        "rows": float(len(samples)),
        "missing_return_rate_ratio": missing_return_rate / len(samples),
        "missing_price_ratio": missing_price / len(samples),
    }
    record_data_quality(dataset, metrics)
