"""Mocked RLlib Apex style trainer built on the FinRL adapter."""

from __future__ import annotations

import statistics
from typing import Mapping

from .finrl_adapter import EpisodeResult, FinRLTradingEnv, PolicyPersistence


class ApexTrainer:
    """Performs deterministic Apex style policy improvement."""

    def __init__(self, *, persistence: PolicyPersistence) -> None:
        self._persistence = persistence

    def train(
        self,
        job_id: str,
        environment: FinRLTradingEnv,
        *,
        episodes: int = 5,
    ) -> Mapping[str, object]:
        """Execute multiple greedy episodes and persist the resulting policy."""

        if episodes <= 0:
            raise ValueError("episodes must be a positive integer")

        episode_rewards: list[EpisodeResult] = []
        for _ in range(episodes):
            env = environment.clone()
            result = env.run_episode(self._select_action)
            episode_rewards.append(result)

        rewards = [episode.total_reward for episode in episode_rewards]
        average_reward = statistics.fmean(rewards) if rewards else 0.0
        policy_payload = {
            "agent": "rllib_apex",
            "episodes": episodes,
            "average_reward": round(average_reward, 6),
            "confidence": environment.confidence,
            "risk_metrics": environment.risk_metrics,
        }
        policy_path = self._persistence.save_policy(job_id, policy_payload)

        return {
            "agent": "rllib_apex",
            "episodes": episodes,
            "avg_reward": round(average_reward, 6),
            "policy_path": str(policy_path),
            "episode_rewards": [round(value, 6) for value in rewards],
            "final_balance": round(episode_rewards[-1].final_balance, 6),
        }

    @staticmethod
    def _select_action(state: tuple[float, ...]) -> int:
        prediction = state[0]
        if prediction > 0:
            return 1
        if prediction < 0:
            return 2
        return 0


__all__ = ["ApexTrainer"]
