"""Backtesting utilities and optimization engine implementation."""

from __future__ import annotations

import asyncio
import math
import statistics
from dataclasses import dataclass
from datetime import date, datetime
from typing import Mapping, MutableMapping, Sequence, TYPE_CHECKING

from .models import OptimizerJobResult, OptimizerTaskDefinition, ParameterCombination

__all__ = [
    "BacktestDataset",
    "BacktestRun",
    "GridSearchBacktestEngine",
]

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .data_loader import DOMDatasetLoader
    from .service import ProgressReporter


@dataclass(slots=True, frozen=True)
class BacktestDataset:
    """Simple container for historical prices used during backtests."""

    symbol: str
    prices: Sequence[float]
    frequency: str = "daily"

    def validate(self) -> None:
        if len(self.prices) < 3:
            raise ValueError("backtest dataset requires at least three price points")
        if any(price <= 0 for price in self.prices):
            raise ValueError("prices must be positive for backtest calculations")


@dataclass(slots=True)
class BacktestRun:
    """Result of executing a single parameter combination backtest."""

    parameters: Mapping[str, object]
    metrics: Mapping[str, float]


class _StrategySimulator:
    """Base helper capable of evaluating a strategy on price data."""

    def run(self, dataset: BacktestDataset, parameters: Mapping[str, object]) -> BacktestRun:
        raise NotImplementedError


class _MeanReversionSimulator(_StrategySimulator):
    def run(self, dataset: BacktestDataset, parameters: Mapping[str, object]) -> BacktestRun:
        window = max(2, int(parameters.get("window", 5)))
        threshold = float(parameters.get("threshold", 0.01))
        return _simulate_signals(
            dataset, parameters, window, threshold, mean_reversion=True
        )


class _MomentumSimulator(_StrategySimulator):
    def run(self, dataset: BacktestDataset, parameters: Mapping[str, object]) -> BacktestRun:
        window = max(2, int(parameters.get("window", 10)))
        threshold = float(parameters.get("threshold", 0.0))
        return _simulate_signals(
            dataset, parameters, window, threshold, mean_reversion=False
        )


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


class GridSearchBacktestEngine:
    """Optimizer engine that evaluates parameter grids via historical backtests."""

    def __init__(
        self,
        datasets: Mapping[str, BacktestDataset] | None = None,
        simulators: Mapping[str, _StrategySimulator] | None = None,
        *,
        loader: "DOMDatasetLoader | None" = None,
    ) -> None:
        datasets = datasets or {}
        if not datasets and loader is None:
            raise ValueError("at least one dataset or a DOM loader must be provided")
        self._datasets = dict(datasets)
        self._simulators = dict(simulators or {
            "mean-reversion": _MeanReversionSimulator(),
            "momentum": _MomentumSimulator(),
        })
        self._loader = loader
        self._strategy_bindings: dict[str, str] = {}
        for strategy_id in self._datasets:
            self._strategy_bindings[strategy_id] = strategy_id

    async def evaluate(
        self,
        task: OptimizerTaskDefinition,
        reporter: "ProgressReporter | None" = None,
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

        combinations = list(task.parameter_space.iter_combinations())
        if not combinations:
            combinations = [ParameterCombination(feature=None, parameters={})]
        total = len(combinations)
        objective = (task.objective or "sharpe").lower()
        evaluations: list[MutableMapping[str, object]] = []
        combination_summaries: list[MutableMapping[str, object]] = []
        best_run: BacktestRun | None = None
        best_score: float | None = None

        for index, combo in enumerate(combinations, start=1):
            run = self.run_backtest(task.strategy_id, combo.parameters)
            score = self._score(run.metrics, objective)
            evaluations.append(
                {
                    "parameters": dict(run.parameters),
                    "metrics": dict(run.metrics),
                    "score": score,
                }
            )
            combination_summary: MutableMapping[str, object] = {
                "index": index,
                "feature": combo.feature,
                "parameters": dict(run.parameters),
                "metrics": {
                    "sharpe_ratio": float(run.metrics.get("sharpe_ratio", 0.0)),
                    "max_drawdown": float(run.metrics.get("max_drawdown", 0.0)),
                    "total_return": float(run.metrics.get("total_return", 0.0)),
                },
                "score": score,
            }
            combination_summaries.append(combination_summary)
            if reporter is not None:
                progress = 0.1 + 0.8 * (index / total)
                await reporter.report(
                    min(progress, 0.95),
                    {
                        "parameters": dict(run.parameters),
                        "score": score,
                        "index": index,
                        "total": total,
                        "objective": objective,
                    },
                )
            if best_run is None or self._is_better(score, best_score, objective):
                best_run = run
                best_score = score

        if best_run is None:
            raise RuntimeError("grid search did not evaluate any combinations")

        metrics: MutableMapping[str, object] = dict(best_run.metrics)
        metrics["objective"] = objective
        metrics["best_score"] = best_score if best_score is not None else 0.0
        metrics["evaluations"] = evaluations
        metrics["combinations"] = combination_summaries
        metrics["combination_count"] = len(combination_summaries)
        metrics["rankings"] = self._build_rankings(combination_summaries)
        metrics["samples"] = float(len(combinations))

        return OptimizerJobResult(
            job_id=task.job_id,
            best_parameters=dict(best_run.parameters),
            metrics=metrics,
            samples=len(combinations),
        )

    def run_backtest(self, strategy_id: str, parameters: Mapping[str, object]) -> BacktestRun:
        dataset_key = self._strategy_bindings.get(strategy_id, strategy_id)
        dataset = self._datasets.get(dataset_key)
        if dataset is None:
            raise ValueError(f"missing dataset for strategy {strategy_id}")
        simulator = self._simulators.get(strategy_id)
        if simulator is None:
            raise ValueError(f"no simulator registered for {strategy_id}")
        return simulator.run(dataset, parameters)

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
    ) -> Mapping[str, list[int]]:
        rankings: dict[str, list[int]] = {}
        if not combinations:
            return rankings

        def sort_by(
            key: str, *, reverse: bool
        ) -> list[int]:
            ordered = sorted(
                combinations,
                key=lambda entry: float(
                    (entry.get("metrics") or {}).get(key, 0.0)  # type: ignore[arg-type]
                ),
                reverse=reverse,
            )
            return [int(entry.get("index", idx + 1)) for idx, entry in enumerate(ordered)]

        rankings["sharpe_ratio"] = sort_by("sharpe_ratio", reverse=True)
        rankings["total_return"] = sort_by("total_return", reverse=True)
        rankings["max_drawdown"] = sort_by("max_drawdown", reverse=False)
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

