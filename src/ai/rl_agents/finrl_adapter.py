"""Simplified FinRL compatible environment and persistence utilities."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping, MutableSequence, Protocol, Sequence


@dataclass(frozen=True)
class EpisodeResult:
    """Summary describing a completed episode."""

    total_reward: float
    steps: int
    final_balance: float
    actions: Sequence[int]


class PolicyPersistence(Protocol):
    """Persistence interface for storing trained policies."""

    def save_policy(self, job_id: str, payload: Mapping[str, object]) -> Path:
        """Persist the policy payload and return the created path."""

    def load_policy(self, job_id: str) -> Mapping[str, object]:  # pragma: no cover - interface
        """Load a previously persisted policy payload."""


class JSONPolicyPersistence:
    """Persist policies as JSON blobs on disk."""

    def __init__(self, base_dir: Path | str) -> None:
        self._base_dir = Path(base_dir)

    def save_policy(self, job_id: str, payload: Mapping[str, object]) -> Path:
        target_dir = self._base_dir / job_id
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / "policy.json"
        path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        return path

    def load_policy(self, job_id: str) -> Mapping[str, object]:
        path = self._base_dir / job_id / "policy.json"
        if not path.exists():  # pragma: no cover - defensive guard
            raise FileNotFoundError(f"Policy artifact not found for job '{job_id}'")
        return json.loads(path.read_text(encoding="utf-8"))


class FinRLTradingEnv:
    """Deterministic trading environment constructed from ensemble outputs."""

    def __init__(
        self,
        predictions: Sequence[float],
        risk_metrics: Mapping[str, float] | None = None,
        *,
        confidence: float | None = None,
        initial_balance: float = 1.0,
    ) -> None:
        if not predictions:
            raise ValueError("predictions must contain at least one value")
        self._predictions = [float(value) for value in predictions]
        self._confidence = float(confidence) if confidence is not None else 0.0
        self._risk_metrics = {
            str(key): float(value)
            for key, value in (risk_metrics or {}).items()
        }
        self._initial_balance = float(initial_balance)
        self._index = 0
        self._balance = self._initial_balance
        self._position = 0.0
        self._actions: MutableSequence[int] = []
        self._episodes: MutableSequence[EpisodeResult] = []
        self._current_reward = 0.0

    # ------------------------------------------------------------------
    # Environment primitives
    def reset(self) -> tuple[float, ...]:
        self._index = 0
        self._balance = self._initial_balance
        self._position = 0.0
        self._actions.clear()
        self._current_reward = 0.0
        return self._build_state()

    def clone(self) -> "FinRLTradingEnv":
        """Return a new environment instance sharing the same configuration."""

        return FinRLTradingEnv(
            self._predictions,
            dict(self._risk_metrics),
            confidence=self._confidence,
            initial_balance=self._initial_balance,
        )

    def step(self, action: int) -> tuple[tuple[float, ...], float, bool, Mapping[str, float]]:
        if action not in (0, 1, 2):
            raise ValueError("action must be 0 (hold), 1 (long) or 2 (short)")

        prediction = self._predictions[self._index]
        action_effect = {0: 0.0, 1: 1.0, 2: -1.0}[action]
        directional_reward = prediction * action_effect
        risk_penalty = self._risk_penalty()
        reward = directional_reward - risk_penalty

        self._balance += reward
        self._position = 0.5 * (self._position + action_effect)
        self._current_reward += reward
        self._actions.append(action)

        self._index += 1
        done = self._index >= len(self._predictions)
        state = self._build_state()

        info = {
            "prediction": prediction,
            "risk_penalty": risk_penalty,
            "balance": self._balance,
            "position": self._position,
        }

        if done:
            episode = EpisodeResult(
                total_reward=float(self._current_reward),
                steps=len(self._actions),
                final_balance=float(self._balance),
                actions=tuple(self._actions),
            )
            self._episodes.append(episode)
        return state, float(reward), done, info

    # ------------------------------------------------------------------
    # Episode utilities
    def run_episode(self, policy: Callable[[tuple[float, ...]], int]) -> EpisodeResult:
        state = self.reset()
        done = False
        while not done:
            action = policy(state)
            state, _, done, _ = self.step(action)
        return self._episodes[-1]

    @property
    def predictions(self) -> Sequence[float]:
        return tuple(self._predictions)

    @property
    def confidence(self) -> float:
        return self._confidence

    @property
    def balance(self) -> float:
        return float(self._balance)

    @property
    def episodes(self) -> Sequence[EpisodeResult]:
        return tuple(self._episodes)

    @property
    def risk_metrics(self) -> Mapping[str, float]:
        return dict(self._risk_metrics)

    def describe(self) -> Mapping[str, object]:
        return {
            "confidence": self._confidence,
            "num_predictions": len(self._predictions),
            "risk_metrics": dict(self._risk_metrics),
            "initial_balance": self._initial_balance,
        }

    def _build_state(self) -> tuple[float, ...]:
        prediction = self._predictions[min(self._index, len(self._predictions) - 1)]
        risk_score = self._risk_penalty(raw=True)
        return (
            float(prediction),
            float(self._confidence),
            float(self._balance),
            float(self._position),
            float(risk_score),
        )

    def _risk_penalty(self, *, raw: bool = False) -> float:
        if not self._risk_metrics:
            return 0.0
        magnitudes = [abs(value) for value in self._risk_metrics.values()]
        average = sum(magnitudes) / len(magnitudes)
        if raw:
            return average
        scaled = average * (1.0 + max(0.0, 1.0 - self._confidence))
        return scaled

    def trajectory(self) -> Iterable[EpisodeResult]:
        return tuple(self._episodes)


__all__ = [
    "EpisodeResult",
    "FinRLTradingEnv",
    "JSONPolicyPersistence",
    "PolicyPersistence",
]
