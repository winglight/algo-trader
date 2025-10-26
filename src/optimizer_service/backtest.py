"""Backtesting utilities and optimization engine implementation."""

from __future__ import annotations

import asyncio
import logging
import math
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timezone
from heapq import heappush, heappushpop
from collections.abc import Mapping as ABCMapping, Sequence as ABCSequence
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Sequence, TYPE_CHECKING

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from .config import OptimizerServiceSettings
from .execution import (
    BacktestExecutionBackend,
    BacktestExecutionFuture,
    DaskExecutionBackend,
    ExecutionBackendSettings,
    MissingDependencyError,
    SynchronousExecutionBackend,
    ThreadPoolExecutionBackend,
)
from .models import OptimizerJobResult, OptimizerTaskDefinition, ParameterCombination
from .streaming_sink import BatchContext, CombinationStreamingSink

__all__ = [
    "BacktestDataset",
    "BacktestRun",
    "GridSearchBacktestEngine",
]

LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .data_loader import DOMDatasetLoader
    from .service import ProgressReporter


class _GPUAccelerationController:
    """Manage optional GPU acceleration backends for vectorised simulations."""

    def __init__(self) -> None:
        self._enabled = False
        self._module = np
        self._sliding_window_view = sliding_window_view
        self._backend: str | None = None
        self._to_numpy = np.asarray
        self._memory_pool = None

    @property
    def array_module(self):  # type: ignore[override]
        return self._module

    @property
    def sliding_window(self):
        return self._sliding_window_view

    @property
    def backend(self) -> str | None:
        return self._backend

    @property
    def is_active(self) -> bool:
        return self._enabled

    def configure(self, enable_gpu: bool) -> None:
        if not enable_gpu:
            self._disable()
            return

        # Try CuPy first as a drop-in NumPy replacement on the GPU.
        try:  # pragma: no cover - depends on optional dependency
            import cupy as cp
            from cupy.lib.stride_tricks import sliding_window_view as cp_sliding_window_view
        except Exception as exc:  # pragma: no cover - optional dependency
            LOGGER.warning(
                "GPU acceleration requested but CuPy is unavailable (%s). Falling back to NumPy.",
                exc,
            )
        else:  # pragma: no cover - optional dependency
            try:
                _ = cp.zeros(1)  # Validate that a GPU context is available.
            except Exception as exc:
                LOGGER.warning(
                    "CuPy initialisation failed (%s); reverting to NumPy execution.",
                    exc,
                )
            else:
                self._module = cp
                self._sliding_window_view = cp_sliding_window_view
                self._backend = "cupy"
                self._enabled = True
                self._to_numpy = cp.asnumpy  # type: ignore[assignment]
                try:
                    self._memory_pool = cp.get_default_memory_pool()
                except Exception:  # pragma: no cover - defensive
                    self._memory_pool = None
                return

        # Attempt to import numba.cuda purely to honour configuration intent.
        if enable_gpu:
            try:  # pragma: no cover - optional dependency
                from numba import cuda  # type: ignore

                if not cuda.is_available():
                    raise RuntimeError("CUDA is not available")
            except Exception as exc:
                LOGGER.warning(
                    "GPU acceleration requested but Numba CUDA is unavailable (%s). "
                    "Falling back to NumPy.",
                    exc,
                )
        self._disable()

    def to_device(self, array: Any, *, dtype: Any | None = None):
        module = self._module
        if dtype is None:
            return module.asarray(array)
        return module.asarray(array, dtype=dtype)

    def to_numpy(self, array: Any) -> np.ndarray:
        if self._enabled and self._backend == "cupy":  # pragma: no cover - optional dependency
            return self._to_numpy(array)
        return np.asarray(array)

    def release(self) -> None:
        if self._enabled and self._backend == "cupy" and self._memory_pool is not None:
            try:  # pragma: no cover - optional dependency
                self._memory_pool.free_all_blocks()
            except Exception:  # pragma: no cover - defensive
                LOGGER.debug("Failed to release CuPy memory pool", exc_info=True)

    def disable(self) -> None:
        self._disable()

    def _disable(self) -> None:
        self._enabled = False
        self._module = np
        self._sliding_window_view = sliding_window_view
        self._backend = None
        self._to_numpy = np.asarray
        self._memory_pool = None


_GPU_ACCELERATION = _GPUAccelerationController()


@dataclass(slots=True, frozen=True)
class BacktestDataset:
    """Simple container for historical prices used during backtests."""

    symbol: str
    prices: Sequence[float]
    frequency: str = "daily"
    timestamps: Sequence[datetime] | None = None
    granularity_minutes: float | None = None

    def validate(self) -> None:
        if len(self.prices) < 3:
            raise ValueError("backtest dataset requires at least three price points")
        if any(price <= 0 for price in self.prices):
            raise ValueError("prices must be positive for backtest calculations")

        timestamps = self.timestamps
        if timestamps is not None:
            timestamp_list = list(timestamps)
            if len(timestamp_list) != len(self.prices):
                raise ValueError(
                    "timestamps must be provided for each price point in the dataset",
                )
            previous: datetime | None = None
            for ts in timestamp_list:
                if not isinstance(ts, datetime):
                    raise TypeError("timestamps must be datetime instances")
                if previous is not None and ts < previous:
                    raise ValueError("timestamps must be sorted in ascending order")
                previous = ts

        granularity = self.granularity_minutes
        if granularity is not None and granularity <= 0:
            raise ValueError("granularity_minutes must be positive when provided")


@dataclass(slots=True)
class BacktestRun:
    """Result of executing a single parameter combination backtest."""

    parameters: Mapping[str, object]
    metrics: Mapping[str, float]


class _StrategySimulator:
    """Base helper capable of evaluating a strategy on price data."""

    def run(self, dataset: BacktestDataset, parameters: Mapping[str, object]) -> BacktestRun:
        raise NotImplementedError

    def run_many(
        self,
        dataset: BacktestDataset,
        parameters: Iterable[Mapping[str, object]],
        *,
        price_array: np.ndarray | None = None,
        skip_validation: bool = False,
    ) -> Sequence[BacktestRun]:
        return [self.run(dataset, params) for params in parameters]


def _extract_numeric_threshold_values(value: object) -> list[float]:
    values: list[float] = []
    if value is None:
        return values
    if isinstance(value, (int, float)):
        number = float(value)
        if math.isfinite(number):
            values.append(number)
        return values
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            return values
        if math.isfinite(number):
            values.append(number)
        return values
    if isinstance(value, ABCMapping):
        for item in value.values():
            values.extend(_extract_numeric_threshold_values(item))
        return values
    if isinstance(value, ABCSequence):
        for item in value:
            values.extend(_extract_numeric_threshold_values(item))
        return values
    return values


def _resolve_threshold(parameters: Mapping[str, object], *, default: float) -> float:
    candidate_fields = (
        "long_thresholds",
        "long_threshold",
        "short_thresholds",
        "short_threshold",
    )
    candidates: list[float] = []
    for field in candidate_fields:
        if field in parameters:
            candidates.extend(_extract_numeric_threshold_values(parameters.get(field)))
    magnitudes = [abs(value) for value in candidates if math.isfinite(value)]
    if magnitudes:
        resolved = max(magnitudes)
        if math.isfinite(resolved):
            return float(resolved)

    fallback_candidates = _extract_numeric_threshold_values(parameters.get("threshold"))
    for candidate in fallback_candidates:
        if math.isfinite(candidate):
            return float(candidate)

    return float(default)

# Helpers to interpret window values in minutes when dataset frequency is minute-based

def _is_minute_frequency(freq: str | None) -> bool:
    if not freq:
        return False
    s = str(freq).strip().lower()
    return s.endswith("m") or s in {"min", "1m"}


def _resolve_window_periods(dataset: BacktestDataset, raw_window: object, *, default: int) -> int:
    granularity = _dataset_granularity_minutes(dataset)
    is_minute_freq = _is_minute_frequency(dataset.frequency)

    # Strings with units like "60m", "1h", "1d" are treated via frequency-to-minutes
    if isinstance(raw_window, str):
        unit_minutes = _frequency_to_minutes(raw_window)
        if unit_minutes is not None:
            minutes = float(unit_minutes)
            periods = int(round(minutes / granularity)) if granularity and granularity > 0 else int(round(minutes))
            return max(2, periods)
        try:
            numeric_val = float(raw_window.strip())
        except (TypeError, ValueError):
            return max(2, default)
        if is_minute_freq:
            periods = int(round(numeric_val / granularity)) if granularity and granularity > 0 else int(round(numeric_val))
            return max(2, periods)
        return max(2, int(round(numeric_val)))

    # Non-string window
    try:
        numeric_val = float(raw_window)
    except (TypeError, ValueError):
        return max(2, default)

    if is_minute_freq:
        periods = int(round(numeric_val / granularity)) if granularity and granularity > 0 else int(round(numeric_val))
        return max(2, periods)
    return max(2, int(round(numeric_val)))


def _simulate_signals(
    dataset: BacktestDataset,
    parameters: Mapping[str, object],
    window: int,
    threshold: float,
    *,
    mean_reversion: bool,
) -> BacktestRun:
    prices = list(dataset.prices)
    dataset.validate()
    returns: list[float] = []
    wins = 0
    trades = 0
    equity_curve: list[float] = [1.0]

    for idx in range(window, len(prices) - 1):
        price = prices[idx]
        average = statistics.fmean(prices[idx - window : idx])
        next_price = prices[idx + 1]
        raw_return = (next_price - price) / price
        signal = 0
        deviation = (price - average) / average if average else 0.0
        if mean_reversion:
            if deviation <= -threshold:
                signal = 1
            elif deviation >= threshold:
                signal = -1
        else:
            if deviation >= threshold:
                signal = 1
            elif deviation <= -threshold:
                signal = -1
        position_return = signal * raw_return
        returns.append(position_return)
        if signal:
            trades += 1
            if position_return > 0:
                wins += 1
        equity_curve.append(equity_curve[-1] * (1.0 + position_return))

    metrics = _compute_metrics(returns, wins=wins, trades=trades, equity_curve=equity_curve)
    metrics["window"] = float(window)
    metrics["threshold"] = float(threshold)
    return BacktestRun(parameters=dict(parameters), metrics=metrics)


def _vectorized_simulation(
    dataset: BacktestDataset,
    parameters: Iterable[Mapping[str, object]],
    *,
    mean_reversion: bool,
    price_array: np.ndarray | None = None,
    skip_validation: bool = False,
) -> Sequence[BacktestRun]:
    parameter_list = list(parameters)
    if not parameter_list:
        return []

    if not skip_validation:
        dataset.validate()

    price_source: Sequence[float] | np.ndarray
    if price_array is not None:
        price_source = price_array
    else:
        price_source = dataset.prices

    xp_module = _GPU_ACCELERATION.array_module
    sliding_window_fn = _GPU_ACCELERATION.sliding_window
    using_gpu = _GPU_ACCELERATION.is_active

    try:
        runs = _vectorized_simulation_core(
            dataset,
            parameter_list,
            price_source=price_source,
            mean_reversion=mean_reversion,
            xp_module=xp_module,
            sliding_window_fn=sliding_window_fn,
            to_numpy=_GPU_ACCELERATION.to_numpy,
        )
    except Exception as exc:
        if using_gpu:
            LOGGER.warning(
                "GPU accelerated simulation failed (%s); retrying with NumPy.",
                exc,
            )
            _GPU_ACCELERATION.disable()
            runs = _vectorized_simulation_core(
                dataset,
                parameter_list,
                price_source=price_source,
                mean_reversion=mean_reversion,
                xp_module=_GPU_ACCELERATION.array_module,
                sliding_window_fn=_GPU_ACCELERATION.sliding_window,
                to_numpy=_GPU_ACCELERATION.to_numpy,
            )
        else:
            raise
    finally:
        if using_gpu:
            _GPU_ACCELERATION.release()

    return runs


def _vectorized_simulation_core(
    dataset: BacktestDataset,
    parameter_list: Sequence[Mapping[str, object]],
    *,
    price_source: Sequence[float] | np.ndarray,
    mean_reversion: bool,
    xp_module: Any,
    sliding_window_fn: Any,
    to_numpy: Callable[[Any], np.ndarray],
) -> Sequence[BacktestRun]:
    combos: list[dict[str, object]] = [dict(params) for params in parameter_list]
    default_window = 5 if mean_reversion else 10
    windows = xp_module.asarray(
        [
            _resolve_window_periods(
                dataset,
                combo.get("window", default_window),
                default=default_window,
            )
            for combo in combos
        ],
        dtype=int,
    )
    thresholds = xp_module.asarray(
        [
            _resolve_threshold(
                combo, default=0.01 if mean_reversion else 0.0
            )
            for combo in combos
        ],
        dtype=float,
    )

    horizon_definitions: Mapping[str, int] = {
        "5m": 5,
        "10m": 10,
        "30m": 30,
        "1h": 60,
        "2h": 120,
    }

    prices = xp_module.asarray(price_source, dtype=float)
    if getattr(prices, "ndim", 1) != 1:
        raise ValueError("price series must be one-dimensional for backtests")

    price_pairs = sliding_window_fn(prices, window_shape=2)
    next_returns = (price_pairs[:, 1] - price_pairs[:, 0]) / price_pairs[:, 0]
    indices = xp_module.arange(price_pairs.shape[0], dtype=int)

    cumulative = xp_module.concatenate(
        (xp_module.zeros(1, dtype=prices.dtype), xp_module.cumsum(prices))
    )
    index_matrix = indices[None, :]
    window_matrix = windows[:, None]
    valid_mask = index_matrix >= window_matrix
    start_indices = xp_module.maximum(index_matrix - window_matrix, 0)
    window_sums = cumulative[index_matrix] - cumulative[start_indices]
    averages = xp_module.divide(
        window_sums,
        window_matrix,
        out=xp_module.zeros_like(window_sums, dtype=float),
        where=valid_mask,
    )

    price_vector = price_pairs[:, 0][None, :]
    deviations = xp_module.divide(
        price_vector - averages,
        averages,
        out=xp_module.zeros_like(averages, dtype=float),
        where=valid_mask & (averages != 0),
    )

    threshold_matrix = thresholds[:, None]
    if mean_reversion:
        signals = xp_module.where(
            deviations <= -threshold_matrix,
            1,
            xp_module.where(deviations >= threshold_matrix, -1, 0),
        )
    else:
        signals = xp_module.where(
            deviations >= threshold_matrix,
            1,
            xp_module.where(deviations <= -threshold_matrix, -1, 0),
        )
    signals = xp_module.where(valid_mask, signals, 0)

    position_returns = xp_module.where(
        valid_mask, signals * next_returns[None, :], 0.0
    )
    trade_mask = valid_mask & (signals != 0)
    trade_counts = trade_mask.sum(axis=1)
    win_counts = xp_module.logical_and(trade_mask, position_returns > 0).sum(axis=1)
    period_counts = valid_mask.sum(axis=1)

    period_returns = xp_module.where(valid_mask, position_returns, 0.0)
    total_return = xp_module.prod(1.0 + period_returns, axis=1) - 1.0
    periods = xp_module.maximum(period_counts, 1)
    mean_returns = xp_module.divide(
        period_returns.sum(axis=1),
        periods,
        out=xp_module.zeros_like(period_counts, dtype=float),
    )
    variance = xp_module.divide(
        xp_module.sum(
            xp_module.where(
                valid_mask,
                (period_returns - mean_returns[:, None]) ** 2,
                0.0,
            ),
            axis=1,
        ),
        periods,
        out=xp_module.zeros_like(period_counts, dtype=float),
    )
    std_dev = xp_module.sqrt(variance)
    volatility = std_dev * math.sqrt(252.0)
    sharpe_ratio = xp_module.divide(
        mean_returns,
        std_dev,
        out=xp_module.zeros_like(std_dev),
        where=std_dev > 0,
    ) * math.sqrt(252.0)

    annualized = xp_module.zeros_like(total_return)
    positive_mask = total_return + 1.0 > 0
    annualized = xp_module.where(
        positive_mask,
        (total_return + 1.0) ** (252.0 / periods) - 1.0,
        annualized,
    )
    negative_mask = (~positive_mask) & (total_return + 1.0 < 0)
    annualized = xp_module.where(negative_mask, -1.0, annualized)

    equity_returns = xp_module.where(valid_mask, period_returns, 0.0)
    equity_curve = xp_module.cumprod(1.0 + equity_returns, axis=1)
    equity_curve = xp_module.concatenate(
        (xp_module.ones((equity_curve.shape[0], 1)), equity_curve), axis=1
    )
    peaks = xp_module.maximum.accumulate(equity_curve, axis=1)
    drawdowns = xp_module.where(peaks > 0, (peaks - equity_curve) / peaks, 0.0)
    max_drawdown = drawdowns.max(axis=1)
    win_rate = xp_module.divide(
        win_counts,
        trade_counts,
        out=xp_module.zeros_like(win_counts, dtype=float),
        where=trade_counts > 0,
    )

    base_frequency = _dataset_granularity_minutes(dataset)

    horizon_statistics: list[dict[str, Mapping[str, np.ndarray]]] = []
    index_length = int(indices.shape[0])
    combo_count = len(combos)
    for horizon, duration in horizon_definitions.items():
        steps = max(int(round(duration / base_frequency)), 1)
        if steps >= prices.size:
            nans = np.full(combo_count, np.nan, dtype=float)
            horizon_statistics.append(
                {
                    horizon: {
                        "average_return": nans,
                        "hit_rate": nans,
                        "sharpe_ratio": nans,
                        "max_drawdown": nans,
                        "total_return": nans,
                    }
                }
            )
            continue
        window = sliding_window_fn(prices, steps + 1)
        horizon_raw = (window[:, -1] - window[:, 0]) / window[:, 0]
        valid_horizon = indices < horizon_raw.shape[0]
        horizon_vector = xp_module.zeros(index_length, dtype=float)
        valid_count = int(horizon_raw.shape[0])
        if valid_count > 0:
            horizon_vector[:valid_count] = horizon_raw[:valid_count]
        horizon_vector = horizon_vector[None, :]
        horizon_mask = valid_mask & valid_horizon[None, :]
        signed_returns = xp_module.where(
            horizon_mask, signals * horizon_vector, 0.0
        )
        horizon_trade_mask = trade_mask & horizon_mask
        horizon_trade_counts = horizon_trade_mask.sum(axis=1)
        horizon_returns = xp_module.where(horizon_mask, signed_returns, 0.0)
        horizon_total_return = xp_module.prod(1.0 + horizon_returns, axis=1) - 1.0
        horizon_average = xp_module.divide(
            xp_module.sum(signed_returns, axis=1),
            xp_module.maximum(horizon_trade_counts, 1),
            out=xp_module.zeros_like(horizon_trade_counts, dtype=float),
        )
        horizon_hits = xp_module.logical_and(
            horizon_trade_mask, signed_returns > 0
        ).sum(axis=1)
        horizon_hit_rate = xp_module.divide(
            horizon_hits,
            horizon_trade_counts,
            out=xp_module.zeros_like(horizon_trade_counts, dtype=float),
            where=horizon_trade_counts > 0,
        )
        horizon_variance = xp_module.divide(
            xp_module.sum(
                xp_module.where(
                    horizon_trade_mask,
                    (signed_returns - horizon_average[:, None]) ** 2,
                    0.0,
                ),
                axis=1,
            ),
            xp_module.maximum(horizon_trade_counts, 1),
            out=xp_module.zeros_like(horizon_trade_counts, dtype=float),
        )
        horizon_std = xp_module.sqrt(horizon_variance)
        horizon_sharpe = xp_module.divide(
            horizon_average,
            horizon_std,
            out=xp_module.zeros_like(horizon_average),
            where=horizon_std > 0,
        ) * math.sqrt(252.0)
        horizon_equity_curve = xp_module.cumprod(1.0 + horizon_returns, axis=1)
        horizon_equity_curve = xp_module.concatenate(
            (
                xp_module.ones((horizon_equity_curve.shape[0], 1)),
                horizon_equity_curve,
            ),
            axis=1,
        )
        horizon_peaks = xp_module.maximum.accumulate(horizon_equity_curve, axis=1)
        horizon_drawdowns = xp_module.where(
            horizon_peaks > 0,
            (horizon_peaks - horizon_equity_curve) / horizon_peaks,
            0.0,
        )
        horizon_max_drawdown = horizon_drawdowns.max(axis=1)

        horizon_no_trades = horizon_trade_counts == 0
        horizon_total_return = xp_module.where(
            horizon_no_trades, math.nan, horizon_total_return
        )
        horizon_average = xp_module.where(
            horizon_no_trades, math.nan, horizon_average
        )
        horizon_hit_rate = xp_module.where(
            horizon_no_trades, math.nan, horizon_hit_rate
        )
        horizon_sharpe = xp_module.where(
            horizon_no_trades, math.nan, horizon_sharpe
        )
        horizon_max_drawdown = xp_module.where(
            horizon_no_trades, math.nan, horizon_max_drawdown
        )

        horizon_statistics.append(
            {
                horizon: {
                    "average_return": to_numpy(horizon_average),
                    "hit_rate": to_numpy(horizon_hit_rate),
                    "sharpe_ratio": to_numpy(horizon_sharpe),
                    "max_drawdown": to_numpy(horizon_max_drawdown),
                    "total_return": to_numpy(horizon_total_return),
                }
            }
        )

    total_return_np = to_numpy(total_return)
    annualized_np = to_numpy(annualized)
    mean_returns_np = to_numpy(mean_returns)
    volatility_np = to_numpy(volatility)
    sharpe_ratio_np = to_numpy(sharpe_ratio)
    max_drawdown_np = to_numpy(max_drawdown)
    win_rate_np = to_numpy(win_rate)
    trade_counts_np = to_numpy(trade_counts)
    windows_np = to_numpy(windows)
    thresholds_np = to_numpy(thresholds)

    metrics_collection: list[MutableMapping[str, float]] = []
    for idx, combo in enumerate(combos):
        metrics: MutableMapping[str, float] = {
            "total_return": float(total_return_np[idx]),
            "annualized_return": float(annualized_np[idx]),
            "average_return": float(mean_returns_np[idx]),
            "volatility": float(volatility_np[idx]),
            "sharpe_ratio": float(sharpe_ratio_np[idx]),
            "max_drawdown": float(max_drawdown_np[idx]),
            "win_rate": float(win_rate_np[idx]),
            "trades": float(trade_counts_np[idx]),
            "window": float(windows_np[idx]),
            "threshold": float(thresholds_np[idx]),
            "evaluation_mode": "vectorized",
        }
        horizon_payload: MutableMapping[str, MutableMapping[str, float]] = {}
        for horizon_entry in horizon_statistics:
            horizon_name, stats = next(iter(horizon_entry.items()))
            horizon_payload[horizon_name] = {
                "average_return": float(stats["average_return"][idx]),
                "hit_rate": float(stats["hit_rate"][idx]),
                "sharpe_ratio": float(stats["sharpe_ratio"][idx]),
                "max_drawdown": float(stats["max_drawdown"][idx]),
                "total_return": float(stats["total_return"][idx]),
            }
        metrics["horizon_statistics"] = horizon_payload
        metrics_collection.append(metrics)

    del (
        prices,
        price_pairs,
        next_returns,
        indices,
        cumulative,
        index_matrix,
        window_matrix,
        valid_mask,
        start_indices,
        window_sums,
        averages,
        price_vector,
        deviations,
        threshold_matrix,
        signals,
        position_returns,
        trade_mask,
        trade_counts,
        win_counts,
        period_counts,
        period_returns,
        total_return,
        periods,
        mean_returns,
        variance,
        std_dev,
        volatility,
        sharpe_ratio,
        annualized,
        equity_returns,
        equity_curve,
        peaks,
        drawdowns,
        max_drawdown,
        win_rate,
        windows,
        thresholds,
        horizon_statistics,
    )

    runs = [
        BacktestRun(parameters=combo, metrics=metrics)
        for combo, metrics in zip(combos, metrics_collection)
    ]
    return runs


def _objective_prefers_lower(objective: str) -> bool:
    key = objective.lower()
    return key in {"max_drawdown", "drawdown", "volatility", "risk"}


def _estimate_batch_size(
    settings: OptimizerServiceSettings, price_length: int, total: int
) -> int:
    if total <= 0:
        return 0
    max_combos = settings.vector_batch_max_combinations
    if max_combos is None:
        return total
    max_combos = max(1, int(max_combos))
    target_bytes = max(1.0, float(settings.vector_batch_target_memory_mb)) * 1024.0 * 1024.0
    price_length = max(1, int(price_length))
    bytes_per_value = 8.0
    overhead_multiplier = 8.0
    estimated_per_combo = price_length * bytes_per_value * overhead_multiplier
    if estimated_per_combo <= 0:
        estimated_per_combo = price_length * bytes_per_value
    capacity = max(1, int(target_bytes // estimated_per_combo))
    batch_size = max(1, min(total, max_combos, capacity))
    return batch_size


def _iter_batches(
    combinations: Sequence[ParameterCombination], batch_size: int
) -> Iterable[tuple[int, Sequence[ParameterCombination]]]:
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    total = len(combinations)
    for start in range(0, total, batch_size):
        end = min(start + batch_size, total)
        yield start, combinations[start:end]


@dataclass(slots=True, frozen=True)
class _BatchMetadata:
    start_index: int
    combinations: Sequence[ParameterCombination]
    batch_id: str
    batch_index: int
    parameters: Sequence[Mapping[str, object]]


def _run_parameter_batch(
    simulator: "_StrategySimulator",
    dataset: BacktestDataset,
    parameter_batch: Sequence[Mapping[str, object]],
    price_array: np.ndarray | None,
) -> Sequence[BacktestRun]:
    return simulator.run_many(
        dataset,
        parameter_batch,
        price_array=price_array,
        skip_validation=True,
    )


def _reduce_batch_results(
    combinations: Sequence[ParameterCombination],
    runs: Sequence[BacktestRun],
    *,
    start_index: int,
    batch_id: str | None,
    batch_index: int,
    objective: str,
    best_run: BacktestRun | None,
    best_score: float | None,
    best_summary: MutableMapping[str, object] | None,
    top_heap: list[tuple[float, int, float, MutableMapping[str, object]]],
    top_limit: int,
    rankings: _RankingAccumulator,
    horizon_aggregates: _HorizonAggregate,
    score_statistics: _RunningStatistic,
    sink: CombinationStreamingSink,
) -> tuple[
    BacktestRun | None,
    float | None,
    MutableMapping[str, object] | None,
    int,
    int,
    list[tuple[int, Mapping[str, object], float]],
    list[str],
]:
    if len(runs) != len(combinations):
        raise RuntimeError("vectorized simulator returned unexpected result count")

    success_count = 0
    failure_count = 0
    report_items: list[tuple[int, Mapping[str, object], float]] = []
    prefers_lower = _objective_prefers_lower(objective)

    batch_artifacts: list[str] = []

    for offset, (combo, run) in enumerate(zip(combinations, runs), start=1):
        global_index = start_index + offset
        score = GridSearchBacktestEngine._score(run.metrics, objective)
        raw_horizon = run.metrics.get("horizon_statistics")
        horizon_summary = (
            {str(key): dict(values) for key, values in raw_horizon.items()}
            if isinstance(raw_horizon, Mapping)
            else {}
        )
        metrics_payload: MutableMapping[str, object] = {
            "sharpe_ratio": float(run.metrics.get("sharpe_ratio", 0.0)),
            "max_drawdown": float(run.metrics.get("max_drawdown", 0.0)),
            "total_return": float(run.metrics.get("total_return", 0.0)),
            "threshold": float(run.metrics.get("threshold", 0.0)),
            "window": float(run.metrics.get("window", 0.0)),
            "evaluation_mode": run.metrics.get("evaluation_mode", "vectorized"),
            "horizon_statistics": horizon_summary,
        }
        combination_summary: MutableMapping[str, object] = {
            "index": global_index,
            "feature": combo.feature,
            "parameters": dict(run.parameters),
            "metrics": metrics_payload,
            "score": score,
        }

        if top_limit > 0:
            priority = score if not prefers_lower else -score
            heap_entry = (priority, global_index, score, combination_summary)
            if len(top_heap) < top_limit:
                heappush(top_heap, heap_entry)
            else:
                if priority > top_heap[0][0]:
                    heappushpop(top_heap, heap_entry)

        if best_run is None or GridSearchBacktestEngine._is_better(
            score, best_score, objective
        ):
            best_run = run
            best_score = score
            best_summary = combination_summary

        try:
            context = BatchContext(
                batch_id=batch_id,
                chunk_index=batch_index,
                position=offset - 1,
                size=len(combinations),
            )
            artifact_uri = sink.emit(combination_summary, batch=context)
        except Exception:  # pragma: no cover - defensive guard
            failure_count += 1
        else:
            if artifact_uri is not None:
                batch_artifacts.append(artifact_uri)
            rankings.add(global_index, metrics_payload)
            horizon_aggregates.add(metrics_payload.get("horizon_statistics"))
            score_statistics.add(score)
            success_count += 1
        report_items.append((global_index, dict(run.parameters), score))

    return (
        best_run,
        best_score,
        best_summary,
        success_count,
        failure_count,
        report_items,
        batch_artifacts,
    )


def _frequency_to_minutes(frequency: str | None) -> float | None:
    if frequency is None:
        return None
    value = str(frequency).strip().lower()
    if not value:
        return None
    if value.endswith("m") and value[:-1]:
        try:
            return float(value[:-1])
        except ValueError:
            return None
    if value.endswith("h") and value[:-1]:
        try:
            return float(value[:-1]) * 60.0
        except ValueError:
            return None
    if value.endswith("d") and value[:-1]:
        try:
            return float(value[:-1]) * 1440.0
        except ValueError:
            return None
    if value in {"daily", "1d", "d"}:
        return 1440.0
    if value in {"hourly", "1h"}:
        return 60.0
    if value in {"min", "1m"}:
        return 1.0
    if value in {"weekly", "1w", "w"}:
        return 10080.0
    return None


def _dataset_granularity_minutes(dataset: BacktestDataset) -> float:
    timestamps = dataset.timestamps
    if timestamps:
        timestamp_list = list(timestamps)
        deltas: list[float] = []
        for previous, current in zip(timestamp_list, timestamp_list[1:]):
            delta = (current - previous).total_seconds()
            if delta > 0:
                deltas.append(delta / 60.0)
        if deltas:
            return statistics.fmean(deltas)
    granularity = dataset.granularity_minutes
    if granularity is not None and granularity > 0:
        return float(granularity)
    base = _frequency_to_minutes(dataset.frequency)
    if base and base > 0:
        return base
    return 1.0


def _compute_metrics(
    returns: Sequence[float], *, wins: int, trades: int, equity_curve: Sequence[float]
) -> MutableMapping[str, float]:
    metrics: MutableMapping[str, float] = {
        "total_return": 0.0,
        "annualized_return": 0.0,
        "average_return": 0.0,
        "volatility": 0.0,
        "sharpe_ratio": 0.0,
        "max_drawdown": 0.0,
        "win_rate": 0.0,
        "trades": float(trades),
    }
    if not returns:
        return metrics

    total_return = 1.0
    for value in returns:
        total_return *= 1.0 + value
    metrics["total_return"] = total_return - 1.0

    periods = len(returns)
    if total_return > 0:
        try:
            metrics["annualized_return"] = math.pow(total_return, 252.0 / periods) - 1.0
        except ValueError:
            metrics["annualized_return"] = -1.0
    metrics["average_return"] = statistics.fmean(returns)
    std_dev = statistics.pstdev(returns) if periods > 1 else 0.0
    metrics["volatility"] = std_dev * math.sqrt(252.0)
    if std_dev > 0:
        metrics["sharpe_ratio"] = (
            metrics["average_return"] / std_dev * math.sqrt(252.0)
        )

    max_drawdown = 0.0
    peak = equity_curve[0]
    for value in equity_curve:
        if value > peak:
            peak = value
        if peak <= 0:
            continue
        drawdown = (peak - value) / peak
        if drawdown > max_drawdown:
            max_drawdown = drawdown
    metrics["max_drawdown"] = max_drawdown
    if trades > 0:
        metrics["win_rate"] = wins / trades
    return metrics




class _RunningStatistic:
    """Track count, min/max and average for streaming values."""

    __slots__ = ("count", "_sum", "_min", "_max")

    def __init__(self) -> None:
        self.count = 0
        self._sum = 0.0
        self._min: float | None = None
        self._max: float | None = None

    def add(self, value: object) -> None:
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return
        if math.isnan(numeric) or math.isinf(numeric):
            return
        self.count += 1
        self._sum += numeric
        if self._min is None or numeric < self._min:
            self._min = numeric
        if self._max is None or numeric > self._max:
            self._max = numeric

    def as_dict(self) -> Mapping[str, float]:
        if self.count == 0:
            return {"count": 0}
        average = self._sum / self.count
        payload: dict[str, float] = {
            "count": float(self.count),
            "average": average,
        }
        if self._min is not None:
            payload["minimum"] = self._min
        if self._max is not None:
            payload["maximum"] = self._max
        return payload


class _HorizonAggregate:
    """Aggregate per-horizon statistics as combinations stream in."""

    def __init__(self) -> None:
        self._values: dict[str, dict[str, _RunningStatistic]] = {}

    def add(self, horizon_metrics: Mapping[str, Mapping[str, object]] | None) -> None:
        if not isinstance(horizon_metrics, Mapping):
            return
        for horizon, metrics in horizon_metrics.items():
            if not isinstance(metrics, Mapping):
                continue
            registry = self._values.setdefault(str(horizon), {})
            for key, value in metrics.items():
                stats = registry.setdefault(str(key), _RunningStatistic())
                stats.add(value)

    def as_dict(self) -> Mapping[str, Mapping[str, float]]:
        aggregates: dict[str, dict[str, float]] = {}
        for horizon, metrics in self._values.items():
            serialised: dict[str, float] = {}
            sample_count = 0.0
            for key, stats in metrics.items():
                data = stats.as_dict()
                if not data or data.get("count", 0) == 0:
                    continue
                serialised[key] = data
                sample_count = max(sample_count, data.get("count", 0.0))
            if serialised:
                serialised["samples"] = sample_count
                aggregates[horizon] = serialised
        return aggregates


class _RankingAccumulator:
    """Build ranking indices without retaining full combination payloads."""

    def __init__(self) -> None:
        self._metrics: dict[str, list[tuple[int, float]]] = {
            "sharpe_ratio": [],
            "total_return": [],
            "max_drawdown": [],
        }
        self._horizons: dict[str, dict[str, list[tuple[int, float]]]] = {}

    def add(self, index: int, metrics: Mapping[str, object]) -> None:
        for metric in ("sharpe_ratio", "total_return", "max_drawdown"):
            value = metrics.get(metric)
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if math.isnan(numeric) or math.isinf(numeric):
                continue
            self._metrics[metric].append((index, numeric))

        horizon_metrics = metrics.get("horizon_statistics")
        if not isinstance(horizon_metrics, Mapping):
            return
        for horizon, values in horizon_metrics.items():
            if not isinstance(values, Mapping):
                continue
            store = self._horizons.setdefault(
                str(horizon), {"return": [], "hit_rate": []}
            )
            average_return = values.get("average_return")
            hit_rate = values.get("hit_rate")
            try:
                avg_numeric = float(average_return)
            except (TypeError, ValueError):
                avg_numeric = math.nan
            if not math.isnan(avg_numeric) and not math.isinf(avg_numeric):
                store["return"].append((index, avg_numeric))
            try:
                hit_numeric = float(hit_rate)
            except (TypeError, ValueError):
                hit_numeric = math.nan
            if not math.isnan(hit_numeric) and not math.isinf(hit_numeric):
                store["hit_rate"].append((index, hit_numeric))

    def build(self) -> Mapping[str, object]:
        def _sort(entries: list[tuple[int, float]], *, reverse: bool) -> list[int]:
            ordered = sorted(entries, key=lambda item: item[1], reverse=reverse)
            return [index for index, _ in ordered]

        rankings: dict[str, object] = {
            "sharpe_ratio": _sort(self._metrics["sharpe_ratio"], reverse=True),
            "total_return": _sort(self._metrics["total_return"], reverse=True),
            "max_drawdown": _sort(self._metrics["max_drawdown"], reverse=False),
        }

        horizon_rankings: dict[str, dict[str, list[int]]] = {}
        for horizon, metrics in self._horizons.items():
            horizon_rankings[horizon] = {
                "return": _sort(metrics.get("return", []), reverse=True),
                "hit_rate": _sort(metrics.get("hit_rate", []), reverse=True),
            }
        rankings["horizon"] = horizon_rankings
        return rankings


class GridSearchBacktestEngine:
    """Optimizer engine that evaluates parameter grids via historical backtests."""

    def __init__(
        self,
        datasets: Mapping[str, BacktestDataset] | None = None,
        simulators: Mapping[str, _StrategySimulator] | None = None,
        *,
        loader: "DOMDatasetLoader | None" = None,
        settings: OptimizerServiceSettings | None = None,
    ) -> None:
        datasets = datasets or {}
        if not datasets and loader is None:
            raise ValueError("at least one dataset or a DOM loader must be provided")
        self._datasets = dict(datasets)
        self._simulators = dict(simulators or {
            "mean-reversion": _MeanReversionSimulator(),
            "momentum": _MomentumSimulator(),
            "VECTOR_SIGNAL_ENGINE": _VectorSignalSimulator(),
        })
        self._loader = loader
        self._settings = settings or OptimizerServiceSettings()
        _GPU_ACCELERATION.configure(self._settings.enable_gpu)
        self._strategy_bindings: dict[str, str] = {}
        for strategy_id in self._datasets:
            self._strategy_bindings[strategy_id] = strategy_id

    def create_execution_backend(self) -> BacktestExecutionBackend:
        backend_settings = self._build_execution_backend_settings()
        target_backend = backend_settings.name
        try:
            return self._initialise_execution_backend(backend_settings)
        except MissingDependencyError as exc:
            LOGGER.warning(
                "Execution backend '%s' is unavailable (%s); falling back to synchronous mode.",
                target_backend,
                exc,
            )
        except ValueError as exc:
            LOGGER.warning(
                "Unsupported execution backend '%s': %s. Falling back to synchronous mode.",
                target_backend,
                exc,
            )
        except Exception as exc:  # pragma: no cover - defensive log
            LOGGER.exception(
                "Failed to initialise execution backend '%s'. Falling back to synchronous mode.",
                target_backend,
            )
        return SynchronousExecutionBackend(
            settings=ExecutionBackendSettings(name="synchronous")
        )

    def _build_execution_backend_settings(self) -> ExecutionBackendSettings:
        settings = self._settings
        backend_name = (settings.execution_backend or "synchronous").strip().lower()
        if not backend_name:
            backend_name = "synchronous"
        options: dict[str, Any] = {}
        for key, value in (settings.execution_options or {}).items():
            if value is None:
                continue
            options[str(key)] = value
        max_workers = int(settings.execution_max_workers)
        if max_workers > 0:
            options.setdefault("execution_max_workers", max_workers)
        scheduler = settings.execution_scheduler
        if scheduler:
            options.setdefault("scheduler", scheduler)
        filtered_options = {key: value for key, value in options.items() if value is not None}
        return ExecutionBackendSettings(name=backend_name, options=filtered_options)

    def _initialise_execution_backend(
        self, backend_settings: ExecutionBackendSettings
    ) -> BacktestExecutionBackend:
        name = (backend_settings.name or "synchronous").strip().lower()
        options = {
            key: value
            for key, value in (backend_settings.options or {}).items()
            if value is not None
        }
        shared_key = backend_settings.shared_data_key

        if name in {"synchronous", "sync", "inline"}:
            return SynchronousExecutionBackend(
                settings=ExecutionBackendSettings(
                    name="synchronous", options=options, shared_data_key=shared_key
                )
            )

        if name in {"thread", "threads", "threadpool"}:
            options.setdefault("execution_pool", "thread")
            if self._settings.execution_max_workers > 0:
                options.setdefault(
                    "execution_max_workers", int(self._settings.execution_max_workers)
                )
            return ThreadPoolExecutionBackend(
                settings=ExecutionBackendSettings(
                    name="thread", options=options, shared_data_key=shared_key
                )
            )

        if name in {"process", "processes", "processpool", "multiprocessing"}:
            options["execution_pool"] = "process"
            if self._settings.execution_max_workers > 0:
                options.setdefault(
                    "execution_max_workers", int(self._settings.execution_max_workers)
                )
            return ThreadPoolExecutionBackend(
                settings=ExecutionBackendSettings(
                    name="process", options=options, shared_data_key=shared_key
                )
            )

        if name in {"dask", "distributed"}:
            dask_options = dict(options)
            raw_max_workers = dask_options.pop("execution_max_workers", None)
            max_workers: int | None = None
            if raw_max_workers is not None:
                try:
                    max_workers = int(raw_max_workers)
                except (TypeError, ValueError):
                    max_workers = None
                else:
                    if max_workers <= 0:
                        max_workers = None

            address = dask_options.get("address")
            if (address is None or str(address).strip() == "") and max_workers is not None:
                dask_options.setdefault("n_workers", max_workers)

            return DaskExecutionBackend(
                settings=ExecutionBackendSettings(
                    name="dask", options=dask_options, shared_data_key=shared_key
                )
            )

        raise ValueError(f"Unknown execution backend '{backend_settings.name}'.")

    async def evaluate(
        self,
        task: OptimizerTaskDefinition,
        reporter: "ProgressReporter | None" = None,
        *,
        backend: BacktestExecutionBackend | None = None,
    ) -> OptimizerJobResult:
        await self._ensure_dataset(task)
        dataset_key = self._strategy_bindings.get(task.strategy_id)
        if dataset_key is None:
            raise ValueError(f"missing dataset for strategy {task.strategy_id}")
        dataset = self._datasets.get(dataset_key)
        if dataset is None:
            raise ValueError(f"missing dataset for strategy {task.strategy_id}")
        simulator = self._simulators.get(task.strategy_id)
        if simulator is None:
            raise ValueError(f"no simulator registered for {task.strategy_id}")

        backend_to_close: BacktestExecutionBackend | None = None
        if backend is None:
            backend_to_close = self.create_execution_backend()
            backend = backend_to_close

        if backend is None:  # pragma: no cover - defensive guard
            backend = SynchronousExecutionBackend(settings=ExecutionBackendSettings())
            backend_to_close = backend

        result: OptimizerJobResult
        try:
            combinations = list(task.iter_parameter_combinations())
            if not combinations:
                combinations = [ParameterCombination(feature=None, parameters={})]
            total = len(combinations)
            objective = (task.objective or "sharpe").lower()
            sink = CombinationStreamingSink()
            identifier = task.id or task.legacy_job_id or task.job_id or ""
            if task.plan_id and identifier:
                sink.configure_persistence(
                    plan_id=task.plan_id,
                    task_id=identifier,
                    job_id=task.legacy_job_id or task.id or task.job_id,
                    chunk_index=task.chunk_index,
                )
            rankings = _RankingAccumulator()
            horizon_aggregates = _HorizonAggregate()
            score_statistics = _RunningStatistic()
            success_count = 0
            failure_count = 0
            best_run: BacktestRun | None = None
            best_score: float | None = None
            best_summary: MutableMapping[str, object] | None = None
            top_heap: list[tuple[float, int, float, MutableMapping[str, object]]] = []
            settings = self._settings
            try:
                top_limit = int(settings.topk_summary_limit)
            except (TypeError, ValueError):
                top_limit = 0
            if top_limit < 0:
                top_limit = 0

            dataset.validate()
            prices = np.asarray(dataset.prices, dtype=float)
            price_length = prices.shape[0]

            if settings.vector_batch_max_combinations is None:
                batch_size = total
            else:
                batch_size = _estimate_batch_size(settings, price_length, total)
            batch_size = max(1, min(total, batch_size))
            if top_limit > 0:
                max_chunk = max(1, int(settings.chunk_max_combinations))
                top_limit = min(top_limit, batch_size, max_chunk)

            pending: dict[
                BacktestExecutionFuture[Sequence[BacktestRun]],
                _BatchMetadata,
            ] = {}
            for batch_index, (batch_start, batch_combos) in enumerate(
                _iter_batches(combinations, batch_size), start=1
            ):
                parameter_batch = [dict(combo.parameters) for combo in batch_combos]
                metadata = _BatchMetadata(
                    start_index=batch_start,
                    combinations=tuple(batch_combos),
                    batch_id=f"batch-{batch_index}",
                    batch_index=batch_index,
                    parameters=tuple(parameter_batch),
                )
                future = backend.submit(
                    _run_parameter_batch,
                    simulator,
                    dataset,
                    parameter_batch,
                    prices,
                )
                pending[future] = metadata

            for future in backend.as_completed(list(pending.keys())):
                metadata = pending.pop(future, None)
                if metadata is None:
                    continue
                execution_result = future.execution_result()
                if not execution_result.succeeded() or not isinstance(
                    execution_result.value, Sequence
                ):
                    error = execution_result.error
                    if error is not None:
                        LOGGER.warning(
                            "Execution backend batch %s failed: %s. Retrying synchronously.",
                            metadata.batch_id,
                            error,
                        )
                    else:
                        LOGGER.warning(
                            "Execution backend batch %s produced no results; retrying synchronously.",
                            metadata.batch_id,
                        )
                    try:
                        batch_runs = _run_parameter_batch(
                            simulator,
                            dataset,
                            metadata.parameters,
                            prices,
                        )
                    except Exception as fallback_exc:  # pragma: no cover - defensive
                        failure_count += len(metadata.combinations)
                        LOGGER.exception(
                            "Fallback synchronous execution for batch %s failed: %s",
                            metadata.batch_id,
                            fallback_exc,
                        )
                        continue
                else:
                    batch_runs = execution_result.value
                (
                    best_run,
                    best_score,
                    best_summary,
                    success_delta,
                    failure_delta,
                    report_items,
                    batch_artifacts,
                ) = _reduce_batch_results(
                    metadata.combinations,
                    batch_runs,
                    start_index=metadata.start_index,
                    batch_id=metadata.batch_id,
                    batch_index=metadata.batch_index,
                    objective=objective,
                    best_run=best_run,
                    best_score=best_score,
                    best_summary=best_summary,
                    top_heap=top_heap,
                    top_limit=top_limit,
                    rankings=rankings,
                    horizon_aggregates=horizon_aggregates,
                    score_statistics=score_statistics,
                    sink=sink,
                )
                if batch_artifacts:
                    batch_artifacts.clear()
                success_count += success_delta
                failure_count += failure_delta
                if reporter is not None:
                    for global_index, parameters, score in report_items:
                        await reporter.report(
                            0.0,
                            {
                                "parameters": dict(parameters),
                                "score": score,
                                "evaluated": global_index,
                                "chunk_total": total,
                                "objective": objective,
                            },
                        )
                del batch_runs

            del prices

            if best_run is None:
                raise RuntimeError("grid search did not evaluate any combinations")

            summary: MutableMapping[str, object] = dict(best_run.metrics)
            horizon_statistics = summary.pop("horizon_statistics", {})
            horizons = (
                {
                    str(horizon): dict(values)
                    for horizon, values in horizon_statistics.items()
                    if isinstance(values, Mapping)
                }
                if isinstance(horizon_statistics, Mapping)
                else {}
            )
            summary["objective"] = objective
            summary["best_score"] = best_score if best_score is not None else 0.0
            summary["combination_count"] = len(combinations)
            summary["rankings"] = rankings.build()
            summary["samples"] = float(len(combinations))
            summary["success_count"] = success_count
            summary["failure_count"] = failure_count
            summary["score_statistics"] = score_statistics.as_dict()
            summary["horizon_aggregates"] = horizon_aggregates.as_dict()

            prefers_lower = _objective_prefers_lower(objective)
            top_combinations: list[Mapping[str, object]] = []
            if top_heap:
                ordered = sorted(
                    top_heap,
                    key=lambda item: item[2],
                    reverse=not prefers_lower,
                )
                for _, _, score_value, payload in ordered:
                    if not isinstance(payload, Mapping):
                        continue
                    metrics_block = payload.get("metrics")
                    metrics_copy: MutableMapping[str, object] = (
                        dict(metrics_block) if isinstance(metrics_block, Mapping) else {}
                    )
                    horizon_block = metrics_copy.get("horizon_statistics")
                    if isinstance(horizon_block, Mapping):
                        metrics_copy["horizon_statistics"] = {
                            str(h): dict(values)
                            for h, values in horizon_block.items()
                            if isinstance(values, Mapping)
                        }
                    top_combinations.append(
                        {
                            "index": payload.get("index"),
                            "feature": payload.get("feature"),
                            "parameters": dict(payload.get("parameters", {})),
                            "metrics": metrics_copy,
                            "score": float(payload.get("score", score_value)),
                        }
                    )

            best_combination_summary: Mapping[str, object] | None = None
            if isinstance(best_summary, Mapping):
                metrics_section = best_summary.get("metrics")
                metrics_copy = (
                    dict(metrics_section) if isinstance(metrics_section, Mapping) else {}
                )
                horizon_section = metrics_copy.get("horizon_statistics")
                if isinstance(horizon_section, Mapping):
                    metrics_copy["horizon_statistics"] = {
                        str(h): dict(values)
                        for h, values in horizon_section.items()
                        if isinstance(values, Mapping)
                    }
                best_combination_summary = {
                    "index": best_summary.get("index"),
                    "feature": best_summary.get("feature"),
                    "parameters": dict(best_summary.get("parameters", {})),
                    "metrics": metrics_copy,
                    "score": float(
                        best_summary.get("score", summary.get("best_score", 0.0))
                    ),
                }

            summary["best_combination"] = best_combination_summary or {}
            summary["top_combinations"] = top_combinations

            completed_at = datetime.now(timezone.utc)
            best_score_value: float | None = None
            if best_score is not None:
                best_score_value = float(best_score)
            else:
                summary_score = summary.get("best_score") if isinstance(summary, Mapping) else None
                if isinstance(summary_score, (int, float)):
                    best_score_value = float(summary_score)
            persisted_uri = sink.finalize(
                summary=summary,
                score=best_score_value,
                completed_at=completed_at,
            )

            result = OptimizerJobResult(
                id=task.id,
                legacy_job_id=task.legacy_job_id,
                best_parameters=dict(best_run.parameters),
                summary=summary,
                horizons=horizons,
                combinations_uri=persisted_uri,
                samples=len(combinations),
                completed_at=completed_at,
            )
        finally:
            if backend_to_close is not None:
                try:
                    backend_to_close.close()
                except Exception:  # pragma: no cover - defensive close
                    LOGGER.exception("Failed to close execution backend.")

        return result

    def run_backtest(self, strategy_id: str, parameters: Mapping[str, object]) -> BacktestRun:
        dataset_key = self._strategy_bindings.get(strategy_id, strategy_id)
        dataset = self._datasets.get(dataset_key)
        if dataset is None:
            raise ValueError(f"missing dataset for strategy {strategy_id}")
        simulator = self._simulators.get(strategy_id)
        if simulator is None:
            raise ValueError(f"no simulator registered for {strategy_id}")
        runs = simulator.run_many(dataset, [parameters])
        if not runs:
            raise RuntimeError("simulator failed to produce a run")
        return runs[0]

    async def _ensure_dataset(self, task: OptimizerTaskDefinition) -> None:
        dataset_key = self._strategy_bindings.get(task.strategy_id)
        if dataset_key is not None and dataset_key in self._datasets:
            return
        if self._loader is None:
            raise ValueError(f"missing dataset for strategy {task.strategy_id}")
        metadata = self._extract_dataset_metadata(task)
        symbol = metadata.get("symbol")
        if not symbol:
            raise ValueError(
                "optimizer task metadata must include 'symbol' to load DOM datasets",
            )
        start = metadata.get("start")
        end = metadata.get("end")
        frequency = metadata.get("frequency")
        limit_value = metadata.get("limit")
        if isinstance(limit_value, str) and limit_value.strip().isdigit():
            limit_value = int(limit_value)
        limit = limit_value if isinstance(limit_value, int) else None
        dataset = await asyncio.to_thread(
            self._loader.load,
            str(symbol),
            start=start,
            end=end,
            frequency=str(frequency) if frequency is not None else None,
            limit=limit,
        )
        key = self._build_dataset_key(task, metadata)
        self._datasets[key] = dataset
        self._strategy_bindings[task.strategy_id] = key

    @staticmethod
    def _extract_dataset_metadata(task: OptimizerTaskDefinition) -> Mapping[str, object]:
        metadata = task.metadata or {}
        if not isinstance(metadata, Mapping):
            return {}
        dataset_meta = metadata.get("dataset")
        if isinstance(dataset_meta, Mapping):
            merged: dict[str, object] = dict(dataset_meta)
            fallback_symbol = metadata.get("symbol")
            if fallback_symbol and "symbol" not in merged:
                merged["symbol"] = fallback_symbol
            return merged
        return dict(metadata)

    @staticmethod
    def _build_dataset_key(
        task: OptimizerTaskDefinition, metadata: Mapping[str, object]
    ) -> str:
        parts: list[str] = [task.strategy_id]
        symbol = metadata.get("symbol")
        if symbol:
            parts.append(str(symbol).upper())
        for field in ("start", "end", "frequency"):
            value = metadata.get(field)
            if value is None:
                continue
            if isinstance(value, datetime):
                serialised = value.isoformat()
            elif isinstance(value, date):
                serialised = value.isoformat()
            else:
                serialised = str(value)
            if serialised:
                parts.append(f"{field}={serialised}")
        limit = metadata.get("limit")
        if isinstance(limit, int) and limit > 0:
            parts.append(f"limit={limit}")
        return "|".join(parts)

    @staticmethod
    def _build_rankings(
        combinations: Sequence[Mapping[str, object]]
    ) -> Mapping[str, object]:
        rankings: dict[str, object] = {}
        if not combinations:
            return rankings

        def sort_by(
            path: Sequence[str], *, reverse: bool
        ) -> list[int]:
            def fetch(entry: Mapping[str, object]) -> float:
                metrics: Mapping[str, object] = entry.get("metrics", {})  # type: ignore[arg-type]
                current: object = metrics
                for step in path:
                    if not isinstance(current, Mapping):
                        return 0.0
                    current = current.get(step, 0.0)
                try:
                    return float(current)
                except (TypeError, ValueError):
                    return 0.0

            ordered = sorted(
                combinations,
                key=lambda entry: fetch(entry),
                reverse=reverse,
            )
            return [int(entry.get("index", idx + 1)) for idx, entry in enumerate(ordered)]

        rankings["sharpe_ratio"] = sort_by(["sharpe_ratio"], reverse=True)
        rankings["total_return"] = sort_by(["total_return"], reverse=True)
        rankings["max_drawdown"] = sort_by(["max_drawdown"], reverse=False)

        horizon_rankings: dict[str, dict[str, list[int]]] = {}
        sample_metrics = combinations[0].get("metrics") or {}
        horizon_metrics = sample_metrics.get("horizon_statistics") if isinstance(sample_metrics, Mapping) else {}
        if isinstance(horizon_metrics, Mapping):
            for horizon in horizon_metrics:
                horizon_rankings[horizon] = {
                    "return": sort_by(["horizon_statistics", horizon, "average_return"], reverse=True),
                    "hit_rate": sort_by(["horizon_statistics", horizon, "hit_rate"], reverse=True),
                }
        rankings["horizon"] = horizon_rankings
        return rankings

    @staticmethod
    def _score(metrics: Mapping[str, float], objective: str) -> float:
        key = objective.lower()
        if key in {"return", "total_return"}:
            return float(metrics.get("total_return", 0.0))
        if key in {"max_drawdown", "drawdown"}:
            return float(metrics.get("max_drawdown", 0.0))
        if key in {"volatility", "risk"}:
            return float(metrics.get("volatility", 0.0))
        if key in {"win_rate", "wins"}:
            return float(metrics.get("win_rate", 0.0))
        return float(metrics.get("sharpe_ratio", 0.0))

    @staticmethod
    def _is_better(score: float, best_score: float | None, objective: str) -> bool:
        if best_score is None:
            return True
        key = objective.lower()
        if key in {"max_drawdown", "drawdown", "volatility", "risk"}:
            return score < best_score
        return score > best_score


class _MeanReversionSimulator(_StrategySimulator):
    def run(self, dataset: BacktestDataset, parameters: Mapping[str, object]) -> BacktestRun:
        window = _resolve_window_periods(dataset, parameters.get("window", 5), default=5)
        threshold = _resolve_threshold(parameters, default=0.01)
        return _simulate_signals(dataset, parameters, window, threshold, mean_reversion=True)

    def run_many(
        self,
        dataset: BacktestDataset,
        parameters: Iterable[Mapping[str, object]],
        *,
        price_array: np.ndarray | None = None,
        skip_validation: bool = False,
    ) -> Sequence[BacktestRun]:
        return _vectorized_simulation(
            dataset,
            parameters,
            mean_reversion=True,
            price_array=price_array,
            skip_validation=skip_validation,
        )


class _MomentumSimulator(_StrategySimulator):
    def run(self, dataset: BacktestDataset, parameters: Mapping[str, object]) -> BacktestRun:
        window = _resolve_window_periods(dataset, parameters.get("window", 10), default=10)
        threshold = _resolve_threshold(parameters, default=0.0)
        return _simulate_signals(dataset, parameters, window, threshold, mean_reversion=False)

    def run_many(
        self,
        dataset: BacktestDataset,
        parameters: Iterable[Mapping[str, object]],
        *,
        price_array: np.ndarray | None = None,
        skip_validation: bool = False,
    ) -> Sequence[BacktestRun]:
        return _vectorized_simulation(
            dataset,
            parameters,
            mean_reversion=False,
            price_array=price_array,
            skip_validation=skip_validation,
        )


class _VectorSignalSimulator(_StrategySimulator):
    """Simulator for the VECTOR_SIGNAL_ENGINE strategy identifier."""

    def __init__(self) -> None:
        self._delegate = _MomentumSimulator()

    def run(self, dataset: BacktestDataset, parameters: Mapping[str, object]) -> BacktestRun:
        return self._delegate.run(dataset, parameters)

    def run_many(
        self,
        dataset: BacktestDataset,
        parameters: Iterable[Mapping[str, object]],
        *,
        price_array: np.ndarray | None = None,
        skip_validation: bool = False,
    ) -> Sequence[BacktestRun]:
        return self._delegate.run_many(
            dataset,
            parameters,
            price_array=price_array,
            skip_validation=skip_validation,
        )

