from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


ValidationStatus = Literal["valid", "warning", "invalid", "pending"]
PineVersion = Literal["5", "6", "unknown"]


class IndicatorWrite(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    tags: list[str] = Field(default_factory=list, max_length=20)
    source_code: str = Field(alias="sourceCode", min_length=1, max_length=102_400)
    pine_version: PineVersion = Field(default="unknown", alias="pineVersion")
    default_inputs: dict[str, Any] = Field(default_factory=dict, alias="defaultInputs")
    validation_status: ValidationStatus = Field(default="pending", alias="validationStatus")
    diagnostics: list[str] = Field(default_factory=list, max_length=100)
    source_metadata: dict[str, Any] = Field(default_factory=dict, alias="sourceMetadata")

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("indicator_name_required")
        return normalized

    @field_validator("tags")
    @classmethod
    def normalize_tags(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(tag.strip()[:48] for tag in value if tag.strip()))[:20]


class IndicatorSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    revision: int
    name: str
    description: str | None
    tags: list[str]
    source_hash: str = Field(alias="sourceHash")
    pine_version: PineVersion = Field(alias="pineVersion")
    runtime_id: str = Field(default="resin", alias="runtimeId")
    validation_status: ValidationStatus = Field(alias="validationStatus")
    diagnostics: list[str]
    source_metadata: dict[str, Any] = Field(alias="sourceMetadata")
    created_at: datetime = Field(alias="createdAt")
    updated_at: datetime = Field(alias="updatedAt")
    last_loaded_at: datetime | None = Field(default=None, alias="lastLoadedAt")


class IndicatorDefinition(IndicatorSummary):
    source_code: str = Field(alias="sourceCode")
    default_inputs: dict[str, Any] = Field(alias="defaultInputs")
