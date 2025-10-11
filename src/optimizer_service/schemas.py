"""Pydantic schemas for the optimizer service API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, Field, RootModel, field_validator

from .generation import StrategyGenerationRequest, StrategyGenerationResult
from .models import OptimizerJobRequest, OptimizerJobResult, OptimizerJobSnapshot, OptimizerJobStatus

__all__ = [
    "StrategyGenerationPayload",
    "StrategyGenerationResponse",
    "OptimizerJobSubmission",
    "OptimizerJobModel",
    "OptimizerJobListResponse",
    "OptimizerJobResponse",
    "OptimizerJobResultModel",
    "OptimizerJobResultResponse",
]


class ParameterSpaceModel(RootModel[Mapping[str, Sequence[Any]]]):
    """Represents the search space for optimizer jobs."""

    root: Mapping[str, Sequence[Any]]

    @field_validator("root")
    @classmethod
    def validate_space(cls, value: Mapping[str, Sequence[Any]]):  # noqa: ANN001
        cleaned: dict[str, list[Any]] = {}
        for key, values in value.items():
            if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
                cleaned[str(key)] = list(values)
            else:
                cleaned[str(key)] = [values]
        return cleaned

    def as_request_mapping(self) -> Mapping[str, Sequence[Any]]:
        return self.root


class OptimizerJobSubmission(BaseModel):
    """Payload submitted to create a new optimizer job."""

    strategy_id: str = Field(..., description="Strategy identifier to optimise")
    parameter_space: ParameterSpaceModel = Field(
        default_factory=lambda: ParameterSpaceModel.model_validate({}),
        description="Parameter ranges grouped by field",
    )
    objective: str = Field(default="sharpe", description="Optimisation objective key")
    metadata: Mapping[str, Any] = Field(default_factory=dict)
    job_id: str | None = Field(None, description="Optional client-supplied job identifier")

    def to_request(self) -> OptimizerJobRequest:
        return OptimizerJobRequest(
            strategy_id=self.strategy_id,
            parameter_space=self.parameter_space.as_request_mapping(),
            objective=self.objective,
            metadata=dict(self.metadata),
            job_id=self.job_id,
        )


class OptimizerJobResultModel(BaseModel):
    """Representation of an optimizer job result."""

    best_parameters: Mapping[str, Any]
    metrics: Mapping[str, Any]
    samples: int
    completed_at: datetime

    @classmethod
    def from_domain(cls, result: OptimizerJobResult) -> "OptimizerJobResultModel":
        return cls(
            best_parameters=dict(result.best_parameters),
            metrics=dict(result.metrics),
            samples=result.samples,
            completed_at=result.completed_at,
        )


class OptimizerJobModel(BaseModel):
    """Serializer for optimizer job snapshots."""

    job_id: str
    strategy_id: str
    objective: str
    status: OptimizerJobStatus
    progress: float
    created_at: datetime
    updated_at: datetime
    metadata: Mapping[str, Any]
    parameter_space: Mapping[str, Sequence[Any]]
    result: OptimizerJobResultModel | None = None
    error: str | None = None

    @classmethod
    def from_snapshot(cls, snapshot: OptimizerJobSnapshot) -> "OptimizerJobModel":
        result = (
            OptimizerJobResultModel.from_domain(snapshot.result)
            if snapshot.result is not None
            else None
        )
        return cls(
            job_id=snapshot.job_id,
            strategy_id=snapshot.strategy_id,
            objective=snapshot.objective,
            status=snapshot.status,
            progress=snapshot.progress,
            created_at=snapshot.created_at,
            updated_at=snapshot.updated_at,
            metadata=dict(snapshot.metadata),
            parameter_space={key: list(values) for key, values in snapshot.parameter_space.items()},
            result=result,
            error=snapshot.error,
        )


class OptimizerJobResponse(BaseModel):
    job: OptimizerJobModel


class OptimizerJobListResponse(BaseModel):
    items: Sequence[OptimizerJobModel]


class OptimizerJobResultResponse(BaseModel):
    job_id: str
    status: OptimizerJobStatus
    result: OptimizerJobResultModel
    error: str | None = None

    @classmethod
    def from_snapshot(cls, snapshot: OptimizerJobSnapshot) -> "OptimizerJobResultResponse":
        if snapshot.result is None:
            raise ValueError("Snapshot does not contain a result")
        return cls(
            job_id=snapshot.job_id,
            status=snapshot.status,
            result=OptimizerJobResultModel.from_domain(snapshot.result),
            error=snapshot.error,
        )


class StrategyGenerationPayload(BaseModel):
    """Request payload for generating a strategy file."""

    template: Literal["dom", "candle"] = Field(..., description="Template identifier to render")
    class_name: str | None = Field(None, description="Optional class name override")
    strategy_type: str | None = Field(None, description="Strategy type identifier")
    file_name: str | None = Field(None, description="Optional Python module file name")
    description: str | None = Field(None, description="Optional class docstring")
    symbol: str | None = Field(None, description="Primary trading symbol")
    overwrite: bool = Field(False, description="Whether to overwrite existing files")

    def to_domain(self) -> StrategyGenerationRequest:
        return StrategyGenerationRequest(
            template=self.template,
            class_name=self.class_name,
            strategy_type=self.strategy_type,
            file_name=self.file_name,
            description=self.description,
            symbol=self.symbol,
            overwrite=self.overwrite,
        )


class StrategyGenerationResponse(BaseModel):
    """Response payload describing a generated strategy module."""

    class_name: str
    file_path: str
    module: str
    template: str
    strategy_type: str

    @classmethod
    def from_domain(cls, result: StrategyGenerationResult) -> "StrategyGenerationResponse":
        return cls(
            class_name=result.class_name,
            file_path=str(result.file_path),
            module=result.module,
            template=result.template,
            strategy_type=result.strategy_type,
        )

