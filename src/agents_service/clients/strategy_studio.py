from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class StrategyStudioClientConfig:
    base_url: str
    timeout_seconds: float = 10.0
