"""Lightweight reinforcement learning agent used to fine-tune the trend model."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Mapping, MutableSequence, Sequence

from .config import RLConfig


@dataclass
class PolicyState:
    """Represents the running state of the reinforcement learning policy."""

    value: float
    exploration: float


class RLAgent:
    """A deterministic policy gradient style agent tailored for testing."""

    def __init__(self, config: RLConfig) -> None:
        self._config = config
        self._rng = random.Random(config.seed)
        self._trajectory: MutableSequence[float] = []
        self._state = PolicyState(value=0.0, exploration=config.exploration_rate)

    @property
    def trajectory(self) -> Sequence[float]:
        return tuple(self._trajectory)

    @property
    def state(self) -> PolicyState:
        return self._state

    def improve_policy(
        self,
        probabilities: Sequence[float],
        rewards: Sequence[float],
    ) -> Mapping[str, float]:
        """Update the deterministic policy using the provided rewards."""

        if not probabilities:
            return {"policy_score": 0.0, "episodes": 0, "exploration": self._state.exploration}

        score = self._state.value
        exploration = self._state.exploration
        self._trajectory.clear()

        for episode in range(self._config.episodes):
            idx = episode % len(probabilities)
            probability = probabilities[idx]
            reward = rewards[idx % len(rewards)] if rewards else 0.0
            advantage = reward * (probability - 0.5)
            score = (score * self._config.discount_factor) + self._config.learning_rate * advantage

            random_bonus = (self._rng.random() - 0.5) * exploration
            score += random_bonus
            self._trajectory.append(score)

            exploration = max(0.01, exploration * (1.0 - self._config.learning_rate * 0.1))

        self._state = PolicyState(value=score, exploration=exploration)
        return {
            "policy_score": float(round(score, 6)),
            "episodes": self._config.episodes,
            "exploration": float(round(exploration, 6)),
        }

    def select_action(self, probability: float) -> str:
        """Translate a probability estimate into a trading action."""

        threshold = 0.5 + 0.5 * (self._state.exploration - 0.1)
        if probability >= threshold:
            return "long"
        if probability <= 0.5 - (threshold - 0.5):
            return "short"
        return "hold"
