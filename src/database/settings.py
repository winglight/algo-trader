from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True, frozen=True)
class RetryPolicy:
    """Retry settings for transient database errors."""

    attempts: int = 3
    base_delay: float = 0.2
    max_delay: float = 1.0

    def delays(self) -> list[float]:
        """Return incremental backoff delays capped at ``max_delay``."""

        delays: list[float] = []
        delay = self.base_delay
        for _ in range(max(self.attempts, 0)):
            delays.append(min(delay, self.max_delay))
            delay = min(delay * 2, self.max_delay)
        return delays


@dataclass(slots=True, frozen=True)
class DatabaseSettings:
    """Settings object encapsulating MariaDB connectivity options."""

    dsn: str
    pool_size: int = 5
    max_overflow: int = 10
    pool_recycle: int = 1_800
    echo: bool = False
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)

    def engine_options(self) -> dict[str, object]:
        """Map SQLAlchemy engine keyword arguments derived from settings."""

        return {
            "echo": self.echo,
            "pool_size": self.pool_size,
            "max_overflow": self.max_overflow,
            "pool_recycle": self.pool_recycle,
            "pool_pre_ping": True,
        }
