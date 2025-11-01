"""Pydantic schemas and dataclasses used by the backtest service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, model_validator

from .state import RunStatus

__all__ = [
    "BacktestArtifact",
    "BacktestArtifactsResponse",
    "BacktestCreateRequest",
    "BacktestRun",
    "BacktestRunUpdateRequest",
    "RunRecord",
]


class BacktestCreateRequest(BaseModel):
    """Payload accepted when creating a backtest run."""

    strategy_id: str = Field(..., min_length=1)
    strategy_version: str | None = Field(default=None, min_length=1)
    symbols: list[str] = Field(default_factory=list)
    start_at: datetime
    end_at: datetime
    initial_cash: PositiveFloat = Field(default=1000.0)
    data_mode: str = Field(default="historical", min_length=1)
    parameters: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="after")
    def _validate_dates(self) -> "BacktestCreateRequest":
        if self.end_at <= self.start_at:
            msg = "end_at must be later than start_at"
            raise ValueError(msg)
        return self


class BacktestRun(BaseModel):
    """API representation of a persisted backtest run."""

    run_id: str
    status: RunStatus
    strategy_id: str
    strategy_version: str | None = None
    created_at: datetime
    updated_at: datetime
    config: dict[str, Any]

    model_config = ConfigDict(from_attributes=True)


class BacktestArtifact(BaseModel):
    """Metadata describing a persisted artefact for a backtest run."""

    path: str
    size: int
    modified_at: datetime | None = None
    content_type: str | None = None
    download_url: str | None = None

    model_config = ConfigDict(from_attributes=True)


class BacktestArtifactsResponse(BaseModel):
    """Payload returned by the artefact listing endpoint."""

    run_id: str
    artifacts: list[BacktestArtifact] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class BacktestRunUpdateRequest(BaseModel):
    """Payload accepted when updating a backtest run state."""

    status: RunStatus


@dataclass(slots=True)
class RunRecord:
    """Database representation of a backtest run."""

    run_id: str
    status: RunStatus
    strategy_id: str
    strategy_version: str | None
    created_at: datetime
    updated_at: datetime
    config: dict[str, Any]

    def to_response(self) -> BacktestRun:
        """Convert the record to a :class:`BacktestRun` response model."""

        return BacktestRun(
            run_id=self.run_id,
            status=self.status,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            created_at=self.created_at,
            updated_at=self.updated_at,
            config=self.config,
        )
