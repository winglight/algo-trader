"""Normalized runtime trace primitives."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(slots=True, frozen=True)
class StageTrace:
    stage_key: str
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    input_count: int = 0
    output_count: int = 0
    input: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] = field(default_factory=dict)
