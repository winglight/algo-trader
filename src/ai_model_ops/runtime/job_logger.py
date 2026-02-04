"""Job stage logger for AI Model Ops training runs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class JobStageLogPaths:
    """Paths created for a single stage."""

    result_path: Path
    log_path: Path


class JobStageLogger:
    """Write per-stage logs and results to disk."""

    def __init__(self, *, log_dir: Path, artifact_dir: Path) -> None:
        self._log_dir = Path(log_dir)
        self._artifact_dir = Path(artifact_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._artifact_dir.mkdir(parents=True, exist_ok=True)

    @property
    def log_dir(self) -> Path:
        return self._log_dir

    @property
    def artifact_dir(self) -> Path:
        return self._artifact_dir

    def log_stage_start(
        self,
        *,
        job_id: str,
        stage: str,
        job_type: str,
        model_key: Optional[str] = None,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Path:
        return self._write_event(
            job_id=job_id,
            event="stage_start",
            stage=stage,
            job_type=job_type,
            model_key=model_key,
            payload=payload,
        )

    def log_stage_complete(
        self,
        *,
        job_id: str,
        stage: str,
        job_type: str,
        model_key: Optional[str] = None,
        payload: Optional[Mapping[str, Any]] = None,
        result_path: Optional[Path] = None,
    ) -> Path:
        extra: dict[str, Any] = {}
        if result_path is not None:
            extra["result_path"] = str(result_path)
        return self._write_event(
            job_id=job_id,
            event="stage_complete",
            stage=stage,
            job_type=job_type,
            model_key=model_key,
            payload=payload,
            extra=extra,
        )

    def log_stage_failed(
        self,
        *,
        job_id: str,
        stage: str,
        job_type: str,
        error: str,
        model_key: Optional[str] = None,
    ) -> Path:
        return self._write_event(
            job_id=job_id,
            event="stage_failed",
            stage=stage,
            job_type=job_type,
            model_key=model_key,
            payload={"error": error},
        )

    def log_job_complete(
        self,
        *,
        job_id: str,
        job_type: str,
        status: str,
        model_key: Optional[str] = None,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Path:
        return self._write_event(
            job_id=job_id,
            event="job_complete",
            stage=None,
            job_type=job_type,
            model_key=model_key,
            payload=payload,
            extra={"status": status},
        )

    def write_stage_result(
        self,
        *,
        job_id: str,
        stage: str,
        result: Mapping[str, Any],
    ) -> Path:
        stage_dir = self._artifact_dir / job_id / "stages"
        stage_dir.mkdir(parents=True, exist_ok=True)
        path = stage_dir / f"{stage}.json"
        with path.open("w", encoding="utf-8") as handle:
            json.dump(dict(result), handle, indent=2, ensure_ascii=False)
        return path

    def _write_event(
        self,
        *,
        job_id: str,
        event: str,
        stage: str | None,
        job_type: str,
        model_key: Optional[str],
        payload: Optional[Mapping[str, Any]] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Path:
        log_path = self._log_dir / f"{job_id}.jsonl"
        record: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "event": event,
            "job_id": job_id,
            "job_type": job_type,
        }
        if stage is not None:
            record["stage"] = stage
        if model_key:
            record["model_key"] = model_key
        if payload is not None:
            record["payload"] = dict(payload)
        if extra:
            record.update({key: value for key, value in extra.items() if value is not None})
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return log_path


__all__ = ["JobStageLogger", "JobStageLogPaths"]
