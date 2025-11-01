"""Domain specific exceptions for the backtest service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - circular import guard
    from .state import RunStatus

__all__ = [
    "BacktestError",
    "RunNotFoundError",
    "RunConflictError",
    "InvalidRunTransition",
]


class BacktestError(RuntimeError):
    """Base class for recoverable backtest service errors."""


class RunNotFoundError(BacktestError):
    """Raised when a requested run identifier does not exist."""


class RunConflictError(BacktestError):
    """Raised when a run operation conflicts with existing state."""


@dataclass(slots=True)
class InvalidRunTransition(RunConflictError):
    """Raised when a state transition request violates the state machine."""

    current_state: "RunStatus"
    target_state: "RunStatus"

    def __str__(self) -> str:  # pragma: no cover - trivial representation
        return (
            "Invalid transition from "
            f"{self.current_state.value!r} to {self.target_state.value!r}"
        )
