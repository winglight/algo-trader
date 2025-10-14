"""Domain models used by the optimizer service."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, MutableMapping, Sequence

__all__ = [
    "OptimizerJobEntity",
    "OptimizerJobRequest",
    "OptimizerJobResult",
    "OptimizerJobSnapshot",
    "OptimizerJobStatus",
    "OptimizerTaskDefinition",
]


class OptimizerJobStatus(str, Enum):
    """Enumeration of the lifecycle states of an optimizer job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(slots=True)
class OptimizerJobRequest:
    """Payload submitted by clients to schedule an optimization job."""

    strategy_id: str
    parameter_space: Mapping[str, Sequence[Any]]
    objective: str = "sharpe"
    metadata: Mapping[str, Any] = field(default_factory=dict)
    job_id: str | None = None


@dataclass(slots=True)
class OptimizerTaskDefinition:
    """Task metadata stored on the queue for asynchronous execution."""

    job_id: str
    strategy_id: str
    parameter_space: Mapping[str, Sequence[Any]]
    objective: str
    metadata: Mapping[str, Any]
    enqueued_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_payload(self) -> dict[str, Any]:
        """Convert the task definition into a serialisable mapping."""

        return {
            "job_id": self.job_id,
            "strategy_id": self.strategy_id,
            "objective": self.objective,
            "metadata": dict(self.metadata),
            "parameter_space": {
                key: list(values) for key, values in self.parameter_space.items()
            },
            "enqueued_at": self.enqueued_at.isoformat(),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "OptimizerTaskDefinition":
        """Create a task definition from a queued payload."""

        try:
            job_id = str(payload["job_id"])
            strategy_id = str(payload["strategy_id"])
        except KeyError as exc:  # pragma: no cover - defensive
            raise ValueError("invalid optimizer task payload") from exc

        objective = str(payload.get("objective", "sharpe"))
        metadata_raw = payload.get("metadata") or {}
        if not isinstance(metadata_raw, Mapping):
            metadata_raw = {}
        parameter_space_raw = payload.get("parameter_space") or {}
        if not isinstance(parameter_space_raw, Mapping):
            parameter_space_raw = {}

        parameter_space: dict[str, tuple[Any, ...]] = {}
        for key, values in parameter_space_raw.items():
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                parameter_space[str(key)] = tuple(values)
            else:
                parameter_space[str(key)] = (values,)

        enqueued_at_raw = payload.get("enqueued_at")
        if isinstance(enqueued_at_raw, str):
            try:
                enqueued_at = datetime.fromisoformat(enqueued_at_raw)
                if enqueued_at.tzinfo is None:
                    enqueued_at = enqueued_at.replace(tzinfo=timezone.utc)
            except ValueError:
                enqueued_at = datetime.now(timezone.utc)
        else:
            enqueued_at = datetime.now(timezone.utc)

        return cls(
            job_id=job_id,
            strategy_id=strategy_id,
            objective=objective,
            metadata=dict(metadata_raw),
            parameter_space=parameter_space,
            enqueued_at=enqueued_at,
        )


@dataclass(slots=True)
class OptimizerJobEntity:
    """Representation of a persisted optimizer job."""

    job_id: str
    strategy_id: str
    objective: str
    parameter_space: Mapping[str, tuple[Any, ...]]
    metadata: Mapping[str, Any] = field(default_factory=dict)
    status: OptimizerJobStatus = OptimizerJobStatus.PENDING
    progress: float = 0.0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    result: "OptimizerJobResult | None" = None
    error: str | None = None
    db_id: int | None = None

    def snapshot(self) -> "OptimizerJobSnapshot":
        return OptimizerJobSnapshot(
            job_id=self.job_id,
            strategy_id=self.strategy_id,
            objective=self.objective,
            status=self.status,
            progress=self.progress,
            created_at=self.created_at,
            updated_at=self.updated_at,
            metadata=dict(self.metadata),
            parameter_space={key: tuple(values) for key, values in self.parameter_space.items()},
            result=self.result,
            error=self.error,
        )

    def to_task_definition(self) -> OptimizerTaskDefinition:
        return OptimizerTaskDefinition(
            job_id=self.job_id,
            strategy_id=self.strategy_id,
            objective=self.objective,
            metadata=dict(self.metadata),
            parameter_space={key: tuple(values) for key, values in self.parameter_space.items()},
        )


@dataclass(slots=True)
class OptimizerJobResult:
    """Result returned by the optimizer engine for a completed job."""

    job_id: str
    best_parameters: Mapping[str, Any]
    metrics: Mapping[str, Any]
    samples: int = 0
    completed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(slots=True)
class OptimizerJobSnapshot:
    """Immutable snapshot exposed to API consumers."""

    job_id: str
    strategy_id: str
    objective: str
    status: OptimizerJobStatus
    progress: float
    created_at: datetime
    updated_at: datetime
    metadata: Mapping[str, Any]
    parameter_space: Mapping[str, Sequence[Any]]
    result: OptimizerJobResult | None = None
    error: str | None = None

    def to_dict(self) -> MutableMapping[str, Any]:
        """Convert the snapshot into a serialisable mapping."""

        payload: MutableMapping[str, Any] = {
            "job_id": self.job_id,
            "strategy_id": self.strategy_id,
            "objective": self.objective,
            "status": self.status.value,
            "progress": self.progress,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "metadata": dict(self.metadata),
            "parameter_space": {
                key: list(values) for key, values in self.parameter_space.items()
            },
        }
        if self.result is not None:
            payload["result"] = {
                "best_parameters": dict(self.result.best_parameters),
                "metrics": dict(self.result.metrics),
                "samples": self.result.samples,
                "completed_at": self.result.completed_at.isoformat(),
            }
        if self.error:
            payload["error"] = self.error
        return payload
