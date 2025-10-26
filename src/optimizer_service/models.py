"""Domain models used by the optimizer service."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from itertools import product
from typing import Any, Iterable, Mapping, MutableMapping, Sequence

__all__ = [
    "OptimizerJobEntity",
    "ParameterCombination",
    "OptimizerParameterSpace",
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
class ParameterCombination:
    """Represents a fully expanded parameter combination."""

    feature: str | None
    parameters: Mapping[str, Any]


@dataclass(slots=True)
class OptimizerParameterSpace:
    """Structured parameter space with shared and feature-specific parameters."""

    base: Mapping[str, tuple[Any, ...]] = field(default_factory=dict)
    features: Mapping[str, Mapping[str, tuple[Any, ...]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.base = self._normalise_space(self.base)
        feature_map: dict[str, Mapping[str, tuple[Any, ...]]] = {}
        for feature, parameters in (self.features or {}).items():
            feature_map[str(feature)] = self._normalise_space(parameters)
        self.features = feature_map

    @staticmethod
    def _normalise_space(
        values: Mapping[str, Sequence[Any]] | Mapping[str, tuple[Any, ...]] | None,
    ) -> Mapping[str, tuple[Any, ...]]:
        cleaned: dict[str, tuple[Any, ...]] = {}
        if not values:
            return cleaned
        for key, raw in values.items():
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                cleaned[str(key)] = tuple(raw)
            elif raw is None:
                cleaned[str(key)] = tuple()
            else:
                cleaned[str(key)] = (raw,)
        return cleaned

    @classmethod
    def from_raw(cls, raw: Any) -> "OptimizerParameterSpace":
        """Create an instance from either nested or legacy flat mappings."""

        if isinstance(raw, OptimizerParameterSpace):
            return raw.copy()
        if not isinstance(raw, Mapping):
            return cls()
        has_nested = "base" in raw or "features" in raw
        if has_nested:
            base_raw = raw.get("base") if isinstance(raw.get("base"), Mapping) else {}
            features_raw = raw.get("features") if isinstance(raw.get("features"), Mapping) else {}
        else:
            base_raw = raw
            features_raw = {}
        features: dict[str, Mapping[str, Sequence[Any]]] = {}
        if isinstance(features_raw, Mapping):
            for feature, payload in features_raw.items():
                if isinstance(payload, Mapping):
                    features[str(feature)] = payload  # type: ignore[assignment]
        return cls(base=base_raw, features=features)

    def copy(self) -> "OptimizerParameterSpace":
        return OptimizerParameterSpace(base=self.base, features=self.features)

    def as_dict(self) -> Mapping[str, Any]:
        return {
            "base": {key: list(values) for key, values in self.base.items()},
            "features": {
                feature: {key: list(values) for key, values in space.items()}
                for feature, space in self.features.items()
            },
        }

    def flatten(self) -> Mapping[str, tuple[Any, ...]]:
        """Return a flat mapping compatible with legacy consumers."""

        flat: dict[str, tuple[Any, ...]] = dict(self.base)
        for feature, space in self.features.items():
            for key, values in space.items():
                flat[f"{feature}.{key}"] = values
        return flat

    def iter_combinations(self) -> Iterable[ParameterCombination]:
        base_combos = self._cartesian(self.base)
        if not base_combos:
            base_combos = [dict()]
        if not self.features:
            for combo in base_combos:
                yield ParameterCombination(feature=None, parameters=combo)
            return
        for feature, feature_space in self.features.items():
            feature_combos = self._cartesian(feature_space)
            if not feature_combos:
                feature_combos = [dict()]
            for base_combo in base_combos:
                for feature_combo in feature_combos:
                    combined = dict(base_combo)
                    combined.update(feature_combo)
                    combined.setdefault("feature", feature)
                    yield ParameterCombination(feature=feature, parameters=combined)

    def combinations_count(self) -> int:
        base_count = max(1, self._space_size(self.base))
        if not self.features:
            return base_count
        feature_total = 0
        for feature_space in self.features.values():
            feature_total += max(1, self._space_size(feature_space))
        return base_count * max(1, feature_total)

    def first_parameters(self) -> Mapping[str, Any]:
        base_params = {
            key: values[0] if values else None for key, values in self.base.items()
        }
        if not self.features:
            return base_params
        feature_name = next(iter(self.features))
        feature_params = {
            key: values[0] if values else None for key, values in self.features[feature_name].items()
        }
        params = dict(base_params)
        params.update(feature_params)
        params.setdefault("feature", feature_name)
        return params

    @staticmethod
    def _space_size(space: Mapping[str, Sequence[Any]]) -> int:
        size = 1
        for values in space.values():
            size *= max(1, len(values))
        return size

    @staticmethod
    def _cartesian(space: Mapping[str, Sequence[Any]]) -> list[dict[str, Any]]:
        if not space:
            return []
        keys = list(space.keys())
        value_lists = [tuple(values) if values else (None,) for values in space.values()]
        return [dict(zip(keys, combo)) for combo in product(*value_lists)]


@dataclass(slots=True)
class OptimizerJobRequest:
    """Payload submitted by clients to schedule an optimization job."""

    strategy_id: str
    parameter_space: OptimizerParameterSpace
    objective: str = "sharpe"
    metadata: Mapping[str, Any] = field(default_factory=dict)
    plan_id: str | None = None
    job_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.parameter_space, OptimizerParameterSpace):
            self.parameter_space = OptimizerParameterSpace.from_raw(self.parameter_space)


@dataclass(slots=True)
class OptimizerTaskDefinition:
    """Task metadata stored on the queue for asynchronous execution."""

    strategy_id: str
    parameter_space: OptimizerParameterSpace
    objective: str
    metadata: Mapping[str, Any]
    plan_id: str | None = None
    legacy_job_id: str | None = None
    enqueued_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    id: str = ""
    job_id: str | None = None
    chunk_index: int | None = None
    chunk_count: int | None = None
    chunk_id: str | None = None
    market_segment_id: str | None = None
    combinations: Sequence[Mapping[str, Any]] | None = None
    combination_start: int | None = None
    combination_stop: int | None = None
    combination_end: int | None = None

    def to_payload(self) -> dict[str, Any]:
        """Convert the task definition into a serialisable mapping."""

        identifier = self.id or self.legacy_job_id or self.job_id or ""
        payload: dict[str, Any] = {
            "id": identifier,
            "strategy_id": self.strategy_id,
            "objective": self.objective,
            "metadata": dict(self.metadata),
            "parameter_space": self.parameter_space.as_dict(),
            "enqueued_at": self.enqueued_at.isoformat(),
            "plan_id": self.plan_id,
        }
        if self.legacy_job_id is not None:
            payload["legacy_job_id"] = self.legacy_job_id
        if self.job_id is not None:
            payload.setdefault("job_id", self.job_id)
        else:
            payload.setdefault("job_id", identifier)
        if self.chunk_index is not None:
            payload["chunk_index"] = int(self.chunk_index)
        if self.chunk_count is not None:
            payload["chunk_count"] = int(self.chunk_count)
        if self.chunk_id is not None:
            payload["chunk_id"] = str(self.chunk_id)
        if self.market_segment_id is not None:
            payload["market_segment_id"] = str(self.market_segment_id)
        if self.combinations is not None:
            payload["combinations"] = [dict(entry) for entry in self.combinations]
        if self.combination_start is not None:
            payload["combination_start"] = int(self.combination_start)
        if self.combination_stop is not None:
            payload["combination_stop"] = int(self.combination_stop)
        if self.combination_end is not None:
            payload["combination_end"] = int(self.combination_end)
        return payload

    def __post_init__(self) -> None:
        if not isinstance(self.parameter_space, OptimizerParameterSpace):
            self.parameter_space = OptimizerParameterSpace.from_raw(self.parameter_space)
        if not self.id and self.job_id:
            self.id = str(self.job_id)
        if self.job_id and not self.legacy_job_id:
            self.legacy_job_id = str(self.job_id)
        if self.chunk_index is not None:
            try:
                self.chunk_index = int(self.chunk_index)
            except (TypeError, ValueError):
                self.chunk_index = None
        if self.chunk_count is not None:
            try:
                self.chunk_count = int(self.chunk_count)
            except (TypeError, ValueError):
                self.chunk_count = None
        if self.chunk_id is not None:
            self.chunk_id = str(self.chunk_id)
        if self.market_segment_id is not None:
            self.market_segment_id = str(self.market_segment_id)
        if self.combination_start is not None:
            try:
                self.combination_start = int(self.combination_start)
            except (TypeError, ValueError):
                self.combination_start = None
        if self.combination_stop is not None:
            try:
                self.combination_stop = int(self.combination_stop)
            except (TypeError, ValueError):
                self.combination_stop = None
        if self.combination_end is not None:
            try:
                self.combination_end = int(self.combination_end)
            except (TypeError, ValueError):
                self.combination_end = None
        if self.combination_end is None and self.combination_stop is not None:
            self.combination_end = self.combination_stop
        if self.combination_stop is None and self.combination_end is not None:
            self.combination_stop = self.combination_end
        if self.combinations is not None:
            cleaned: list[Mapping[str, Any]] = []
            for entry in self.combinations:
                if isinstance(entry, Mapping):
                    cleaned.append(dict(entry))
            self.combinations = cleaned

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "OptimizerTaskDefinition":
        """Create a task definition from a queued payload."""

        try:
            identifier = payload.get("id")
            legacy = payload.get("legacy_job_id")
            if identifier is None:
                identifier = payload.get("job_id")
            if identifier is None:
                raise KeyError("id")
            job_id = str(identifier)
            strategy_id = str(payload["strategy_id"])
        except KeyError as exc:  # pragma: no cover - defensive
            raise ValueError("invalid optimizer task payload") from exc

        objective = str(payload.get("objective", "sharpe"))
        metadata_raw = payload.get("metadata") or {}
        if not isinstance(metadata_raw, Mapping):
            metadata_raw = {}
        parameter_space = OptimizerParameterSpace.from_raw(payload.get("parameter_space"))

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
            id=str(job_id) if job_id is not None else "",
            strategy_id=strategy_id,
            objective=objective,
            metadata=dict(metadata_raw),
            parameter_space=parameter_space,
            plan_id=str(payload.get("plan_id")) if payload.get("plan_id") is not None else None,
            legacy_job_id=str(legacy) if legacy is not None else None,
            enqueued_at=enqueued_at,
            job_id=str(payload.get("job_id")) if payload.get("job_id") is not None else None,
            chunk_index=(
                int(payload["chunk_index"])
                if "chunk_index" in payload and payload["chunk_index"] is not None
                else None
            ),
            chunk_count=(
                int(payload["chunk_count"])
                if "chunk_count" in payload and payload["chunk_count"] is not None
                else None
            ),
            chunk_id=(
                str(payload.get("chunk_id"))
                if payload.get("chunk_id") is not None
                else None
            ),
            market_segment_id=(
                str(payload.get("market_segment_id"))
                if payload.get("market_segment_id") is not None
                else None
            ),
            combinations=[
                dict(entry)
                for entry in payload.get("combinations", [])
                if isinstance(entry, Mapping)
            ]
            if isinstance(payload.get("combinations"), Sequence)
            else None,
            combination_start=(
                int(payload["combination_start"])
                if "combination_start" in payload
                and payload["combination_start"] is not None
                else None
            ),
            combination_stop=(
                int(payload["combination_stop"])
                if "combination_stop" in payload
                and payload["combination_stop"] is not None
                else None
            ),
            combination_end=(
                int(payload["combination_end"])
                if "combination_end" in payload
                and payload["combination_end"] is not None
                else None
            ),
        )

    def iter_parameter_combinations(self) -> Iterable[ParameterCombination]:
        """Yield parameter combinations defined for this task."""

        if self.combinations:
            for entry in self.combinations:
                if not isinstance(entry, Mapping):
                    continue
                params_payload = entry.get("parameters")
                if isinstance(params_payload, Mapping):
                    params = dict(params_payload)
                else:
                    params = {
                        str(key): value
                        for key, value in entry.items()
                        if key not in {"index", "chunk", "chunks", "parameters"}
                    }
                feature = entry.get("feature")
                if feature is None:
                    feature = params.get("feature")
                if feature is not None:
                    params.setdefault("feature", feature)
                yield ParameterCombination(
                    feature=None if feature is None else str(feature),
                    parameters=params,
                )
            return

        start = 0 if self.combination_start is None else max(0, int(self.combination_start))
        stop = self.combination_stop
        for index, combo in enumerate(self.parameter_space.iter_combinations()):
            if index < start:
                continue
            if stop is not None and index >= stop:
                break
            yield combo


@dataclass(slots=True)
class OptimizerJobEntity:
    """Representation of a persisted optimizer job."""

    plan_id: str
    strategy_id: str
    objective: str
    parameter_space: OptimizerParameterSpace
    metadata: Mapping[str, Any] = field(default_factory=dict)
    processed_combinations: int | None = None
    total_combinations: int | None = None
    eta_seconds: float | None = None
    status: OptimizerJobStatus = OptimizerJobStatus.PENDING
    progress: float = 0.0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    result: "OptimizerJobResult | None" = None
    error: str | None = None
    id: str | None = None
    legacy_job_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.parameter_space, OptimizerParameterSpace):
            self.parameter_space = OptimizerParameterSpace.from_raw(self.parameter_space)

    def snapshot(self) -> "OptimizerJobSnapshot":
        identifier = str(self.id) if self.id is not None else (self.legacy_job_id or "")
        return OptimizerJobSnapshot(
            id=identifier,
            plan_id=self.plan_id,
            strategy_id=self.strategy_id,
            objective=self.objective,
            status=self.status,
            progress=self.progress,
            created_at=self.created_at,
            updated_at=self.updated_at,
            metadata=dict(self.metadata),
            parameter_space=self.parameter_space.copy(),
            result=self.result,
            error=self.error,
            legacy_job_id=self.legacy_job_id,
            processed_combinations=self.processed_combinations,
            total_combinations=self.total_combinations,
            eta_seconds=self.eta_seconds,
        )

    def to_task_definition(self) -> OptimizerTaskDefinition:
        identifier = str(self.id) if self.id is not None else (self.legacy_job_id or "")
        return OptimizerTaskDefinition(
            id=identifier,
            strategy_id=self.strategy_id,
            objective=self.objective,
            metadata=dict(self.metadata),
            parameter_space=self.parameter_space.copy(),
            plan_id=self.plan_id,
            legacy_job_id=self.legacy_job_id,
        )


@dataclass(slots=True)
class OptimizerJobResult:
    """Result returned by the optimizer engine for a completed job."""

    id: str
    best_parameters: Mapping[str, Any]
    summary: Mapping[str, Any] = field(default_factory=dict)
    horizons: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    combinations: Sequence[Mapping[str, Any]] = field(default_factory=list)
    combinations_uri: str | None = None
    samples: int = 0
    completed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    legacy_job_id: str | None = None


@dataclass(slots=True)
class OptimizerJobSnapshot:
    """Immutable snapshot exposed to API consumers."""

    id: str
    plan_id: str
    strategy_id: str
    objective: str
    status: OptimizerJobStatus
    progress: float
    created_at: datetime
    updated_at: datetime
    metadata: Mapping[str, Any]
    parameter_space: OptimizerParameterSpace
    result: OptimizerJobResult | None = None
    error: str | None = None
    legacy_job_id: str | None = None
    processed_combinations: int | None = None
    total_combinations: int | None = None
    eta_seconds: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.parameter_space, OptimizerParameterSpace):
            self.parameter_space = OptimizerParameterSpace.from_raw(self.parameter_space)

    def to_dict(self) -> MutableMapping[str, Any]:
        """Convert the snapshot into a serialisable mapping."""

        payload: MutableMapping[str, Any] = {
            "id": self.id,
            "plan_id": self.plan_id,
            "strategy_id": self.strategy_id,
            "objective": self.objective,
            "status": self.status.value,
            "progress": self.progress,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "metadata": dict(self.metadata),
            "parameter_space": self.parameter_space.as_dict(),
        }
        if self.processed_combinations is not None:
            payload["processed_combinations"] = int(self.processed_combinations)
        if self.total_combinations is not None:
            payload["total_combinations"] = int(self.total_combinations)
        if self.eta_seconds is not None:
            payload["eta_seconds"] = float(self.eta_seconds)
        if self.legacy_job_id:
            payload["legacy_job_id"] = self.legacy_job_id
            payload.setdefault("job_id", self.legacy_job_id)
        else:
            payload.setdefault("job_id", self.id)
        if self.result is not None:
            result_payload: MutableMapping[str, Any] = {
                "best_parameters": dict(self.result.best_parameters),
                "summary": dict(self.result.summary),
                "samples": self.result.samples,
                "completed_at": self.result.completed_at.isoformat(),
            }
            if self.result.horizons:
                result_payload["horizons"] = {
                    str(horizon): dict(values)
                    for horizon, values in self.result.horizons.items()
                }
            if self.result.combinations:
                result_payload["combinations"] = [
                    dict(entry) for entry in self.result.combinations
                ]
            if self.result.combinations_uri:
                result_payload["combinations_uri"] = self.result.combinations_uri
            payload["result"] = result_payload
        if self.error:
            payload["error"] = self.error
        return payload
