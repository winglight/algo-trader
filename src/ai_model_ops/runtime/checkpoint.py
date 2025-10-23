"""Checkpoint utilities for the AI Model Ops runtime."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional


@dataclass(frozen=True)
class StageCheckpoint:
    """Represents a persisted checkpoint for a stage."""

    stage: str
    saved_at: datetime
    metadata: Mapping[str, Any]


class CheckpointManager:
    """Manages checkpoint metadata written to the artifact store."""

    def __init__(self, base_path: Path) -> None:
        self._base_path = Path(base_path)

    def _state_file(self, job_id: str) -> Path:
        return self._base_path / job_id / "checkpoint.json"

    def _read_state(self, job_id: str) -> Dict[str, Any]:
        path = self._state_file(job_id)
        if not path.exists():
            return {"stages": []}
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def _write_state(self, job_id: str, state: Mapping[str, Any]) -> None:
        path = self._state_file(job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, ensure_ascii=False)

    def reset(self, job_id: str) -> None:
        """Remove existing checkpoint state for the job."""

        state_path = self._state_file(job_id)
        if state_path.exists():  # pragma: no branch - minimal branch coverage impact
            state_path.unlink()

    def mark_stage_complete(self, job_id: str, stage: str, metadata: Mapping[str, Any]) -> None:
        """Persist metadata for a completed stage."""

        state = self._read_state(job_id)
        stages: List[Dict[str, Any]] = [entry for entry in state.get("stages", []) if entry["stage"] != stage]
        stages.append(
            {
                "stage": stage,
                "saved_at": datetime.now(tz=timezone.utc).isoformat(),
                "metadata": dict(metadata),
            }
        )
        self._write_state(job_id, {"stages": stages})

    def get_completed_stages(self, job_id: str) -> Iterable[StageCheckpoint]:
        """Return checkpoints ordered by completion time."""

        state = self._read_state(job_id)
        checkpoints: List[StageCheckpoint] = []
        for entry in state.get("stages", []):
            saved_at = datetime.fromisoformat(entry["saved_at"])
            checkpoints.append(StageCheckpoint(stage=entry["stage"], saved_at=saved_at, metadata=entry["metadata"]))
        checkpoints.sort(key=lambda item: item.saved_at)
        return tuple(checkpoints)

    def get_stage_metadata(self, job_id: str, stage: str) -> Optional[Mapping[str, Any]]:
        for checkpoint in self.get_completed_stages(job_id):
            if checkpoint.stage == stage:
                return checkpoint.metadata
        return None

