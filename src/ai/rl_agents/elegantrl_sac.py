"""Mock implementation of an ElegantRL SAC style trainer."""

from __future__ import annotations

from typing import Mapping

from .finrl_adapter import FinRLTradingEnv, PolicyPersistence


class ElegantRLSACTrainer:
    """Runs a single soft actor-critic inspired episode."""

    def __init__(self, *, persistence: PolicyPersistence) -> None:
        self._persistence = persistence

    def train(
        self,
        job_id: str,
        environment: FinRLTradingEnv,
        *,
        episodes: int = 1,
    ) -> Mapping[str, object]:
        if episodes <= 0:
            raise ValueError("episodes must be a positive integer")

        env = environment.clone()
        temperature = 1.0
        trajectory: list[dict[str, float]] = []
        state = env.reset()
        done = False
        while not done:
            action = self._select_action(state, temperature)
            state, reward, done, info = env.step(action)
            trajectory.append({
                "action": float(action),
                "reward": float(reward),
                "temperature": float(temperature),
                "balance": float(info["balance"]),
            })
            temperature = max(0.1, temperature * 0.9)

        policy_payload = {
            "agent": "elegantrl_sac",
            "temperature_schedule": [round(step["temperature"], 6) for step in trajectory],
            "risk_metrics": environment.risk_metrics,
        }
        policy_path = self._persistence.save_policy(f"{job_id}-sac", policy_payload)

        total_reward = sum(step["reward"] for step in trajectory)
        return {
            "agent": "elegantrl_sac",
            "episodes": episodes,
            "total_reward": round(total_reward, 6),
            "policy_path": str(policy_path),
            "final_balance": round(env.balance, 6),
        }

    @staticmethod
    def _select_action(state: tuple[float, ...], temperature: float) -> int:
        prediction = state[0]
        adjusted = prediction * temperature
        if adjusted > 0.05:
            return 1
        if adjusted < -0.05:
            return 2
        return 0


__all__ = ["ElegantRLSACTrainer"]
