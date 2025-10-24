"""Simplified Bayesian neural network approximation used for early development."""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Iterable, Mapping, MutableSequence, Sequence

from .config import BNNConfig


@dataclass
class BayesianPosterior:
    """Represents the approximate posterior parameters produced during training."""

    mean: float
    std: float


class BNNModel:
    """Deterministic approximation of a Bayesian neural network."""

    def __init__(self, config: BNNConfig) -> None:
        self._config = config
        self._posterior = BayesianPosterior(mean=0.0, std=max(config.prior_std, 1e-6))
        self._loss_history: MutableSequence[float] = []

    @property
    def posterior(self) -> BayesianPosterior:
        return self._posterior

    @property
    def loss_history(self) -> Sequence[float]:
        return tuple(self._loss_history)

    def train(
        self,
        train_split: Sequence[Mapping[str, object]],
        validation_split: Sequence[Mapping[str, object]],
    ) -> Mapping[str, float]:
        """Train the approximation and return aggregated metrics."""

        train_returns = self._extract_returns(train_split)
        val_returns = self._extract_returns(validation_split)

        if not train_returns:
            metrics = {
                "train_loss": 0.0,
                "validation_loss": 0.0,
                "posterior_mean": 0.0,
                "posterior_std": self._posterior.std,
            }
            return metrics

        mean_return = statistics.fmean(train_returns)
        variance = statistics.pvariance(train_returns) if len(train_returns) > 1 else 0.0
        posterior_std = math.sqrt(variance + self._config.prior_std**2)
        posterior_std = max(posterior_std, 1e-6)
        self._posterior = BayesianPosterior(mean=mean_return, std=posterior_std)

        # A lightweight loss proxy that mimics stochastic optimisation progress.
        base_loss = sum((value - mean_return) ** 2 for value in train_returns) / len(train_returns)
        regularised_loss = base_loss * (1.0 + self._config.dropout_rate)
        validation_loss = (
            sum((value - mean_return) ** 2 for value in val_returns) / len(val_returns)
            if val_returns
            else regularised_loss * 1.1
        )

        self._loss_history.clear()
        for epoch in range(self._config.epochs):
            decay = math.exp(-self._config.learning_rate * (epoch + 1))
            self._loss_history.append(regularised_loss * decay)

        metrics = {
            "train_loss": float(round(regularised_loss, 6)),
            "validation_loss": float(round(validation_loss, 6)),
            "posterior_mean": float(round(self._posterior.mean, 6)),
            "posterior_std": float(round(self._posterior.std, 6)),
        }
        return metrics

    def predict(self, records: Sequence[Mapping[str, object]]) -> Sequence[float]:
        """Return probability-style predictions based on the approximate posterior."""

        if not records:
            return tuple()

        posterior = self._posterior
        probabilities = []
        for row in records:
            raw_return = float(row.get("return_rate", 0.0))
            scaled = (raw_return + posterior.mean) / max(posterior.std, 1e-6)
            probability = 0.5 * (1.0 + math.tanh(scaled))
            probabilities.append(max(0.0, min(1.0, probability)))
        return tuple(probabilities)

    @staticmethod
    def _extract_returns(split: Sequence[Mapping[str, object]]) -> Sequence[float]:
        returns = [float(row.get("return_rate", 0.0)) for row in split]
        return tuple(returns)


def summarise_predictions(predictions: Iterable[float]) -> Mapping[str, float]:
    """Summarise a sequence of probabilities for logging or monitoring."""

    values = tuple(predictions)
    if not values:
        return {"mean": 0.0, "variance": 0.0}
    mean_value = statistics.fmean(values)
    variance = statistics.pvariance(values) if len(values) > 1 else 0.0
    return {
        "mean": float(round(mean_value, 6)),
        "variance": float(round(variance, 6)),
    }
