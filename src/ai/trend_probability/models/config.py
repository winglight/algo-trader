"""Configuration objects for trend probability models."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BNNConfig:
    """Hyper-parameters for the Bayesian neural network approximation."""

    input_size: int
    hidden_size: int = 32
    output_size: int = 1
    learning_rate: float = 0.01
    prior_std: float = 0.05
    dropout_rate: float = 0.1
    epochs: int = 5
    seed: int = 7


@dataclass(frozen=True)
class RLConfig:
    """Configuration for the lightweight reinforcement learning agent."""

    state_size: int
    action_size: int = 3
    learning_rate: float = 0.05
    discount_factor: float = 0.95
    exploration_rate: float = 0.1
    episodes: int = 10
    seed: int = 11


@dataclass(frozen=True)
class TrainingLoopConfig:
    """Runtime configuration shared across the trend probability training loop."""

    synthetic_rows: int = 256
    validation_split: float = 0.2
    minimum_rows: int = 32
    data_seed: int = 13
