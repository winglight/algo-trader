"""State machine primitives for backtest runs."""

from __future__ import annotations

from enum import Enum
from typing import Mapping, Set

from .exceptions import InvalidRunTransition

__all__ = ["RunStatus", "RunStateMachine"]


class RunStatus(str, Enum):
    """Supported lifecycle states for a backtest run."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunStateMachine:
    """Validate and apply state transitions for backtest runs."""

    def __init__(
        self,
        transitions: Mapping[RunStatus, Set[RunStatus]] | None = None,
    ) -> None:
        default_transitions: Mapping[RunStatus, Set[RunStatus]] = {
            RunStatus.PENDING: {RunStatus.RUNNING, RunStatus.CANCELLED},
            RunStatus.RUNNING: {
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            },
            RunStatus.COMPLETED: set(),
            RunStatus.FAILED: set(),
            RunStatus.CANCELLED: set(),
        }
        self._transitions = transitions or default_transitions

    def transition(self, current: RunStatus, target: RunStatus) -> RunStatus:
        """Return ``target`` when the transition is allowed.

        Raises:
            InvalidRunTransition: if the requested transition is illegal.
        """

        if current == target:
            return current

        allowed = self._transitions.get(current)
        if allowed is None or target not in allowed:
            raise InvalidRunTransition(current_state=current, target_state=target)
        return target
