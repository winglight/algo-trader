"""Optimizer job management endpoints."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from itertools import chain
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from src.optimizer_service.schemas import (
    OptimizerChunkResultModel,
    OptimizerChunkStateModel,
    OptimizerJobListResponse,
    OptimizerJobModel,
    OptimizerJobResponse,
    OptimizerJobResultResponse,
    OptimizerJobSubmission,
    OptimizerTaskChunkListResponse,
    OptimizerTaskChunkProgressModel,
    OptimizerTaskDeleteResponse,
)

__all__ = ["router"]

router = APIRouter(prefix="/optimizer", tags=["optimizer-jobs"])


def _get_service(request: Request):
    service = getattr(request.app.state, "optimizer_service", None)
    if service is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Optimizer service unavailable",
        )
    return service


class CombinationDataError(RuntimeError):
    """Raised when chunk combination data cannot be loaded."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _normalise_uri_list(value: str | Sequence[str] | None) -> list[str]:
    """Return a normalised list of URI strings."""

    if isinstance(value, str):
        candidate = value.strip()
        return [candidate] if candidate else []
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
        uris: list[str] = []
        for entry in value:
            if isinstance(entry, str):
                candidate = entry.strip()
                if candidate:
                    uris.append(candidate)
        return uris
    return []


def _resolve_uri_to_path(uri: str) -> Path:
    parsed = urlparse(uri)
    if parsed.scheme and parsed.scheme != "file":
        raise CombinationDataError(
            status.HTTP_400_BAD_REQUEST,
            f"Unsupported URI scheme: {parsed.scheme}",
        )
    if parsed.scheme == "file":
        return Path(unquote(parsed.path))
    return Path(uri)


def _iter_parquet_records(path: Path) -> Iterator[Mapping[str, Any]]:
    try:
        import pyarrow.parquet as pq  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise CombinationDataError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "PyArrow is required to read combination data",
        ) from exc

    try:
        table = pq.read_table(path)
    except FileNotFoundError as exc:
        raise CombinationDataError(
            status.HTTP_404_NOT_FOUND,
            f"Combination data not found at {path}",
        ) from exc
    except Exception as exc:  # pragma: no cover - defensive guard
        raise CombinationDataError(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"Failed to read combination data from {path}: {exc}",
        ) from exc

    rows = table.to_pylist()
    for row in rows:
        if isinstance(row, Mapping):
            yield dict(row)
        else:
            yield {"value": row}


def _iter_records_from_uri(uri: str) -> Iterator[Mapping[str, Any]]:
    path = _resolve_uri_to_path(uri)
    if not path.exists():
        raise CombinationDataError(
            status.HTTP_404_NOT_FOUND,
            f"Combination data not found at {path}",
        )
    if path.is_dir():
        parquet_files = sorted(path.glob("*.parquet"))
        if not parquet_files:
            raise CombinationDataError(
                status.HTTP_404_NOT_FOUND,
                f"Combination data not found at {path}",
            )
        for file_path in parquet_files:
            yield from _iter_parquet_records(file_path)
        return

    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError as exc:
            raise CombinationDataError(
                status.HTTP_404_NOT_FOUND,
                f"Combination data not found at {path}",
            ) from exc
        except json.JSONDecodeError as exc:
            raise CombinationDataError(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                f"Failed to parse combination data at {path}: {exc}",
            ) from exc
        if isinstance(payload, Mapping):
            yield dict(payload)
        elif isinstance(payload, Sequence):
            for entry in payload:
                if isinstance(entry, Mapping):
                    yield dict(entry)
        return
    if suffix == ".ndjson":
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        payload = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise CombinationDataError(
                            status.HTTP_500_INTERNAL_SERVER_ERROR,
                            f"Failed to parse combination data at {path}: {exc}",
                        ) from exc
                    if isinstance(payload, Mapping):
                        yield dict(payload)
        except FileNotFoundError as exc:
            raise CombinationDataError(
                status.HTTP_404_NOT_FOUND,
                f"Combination data not found at {path}",
            ) from exc
        return

    yield from _iter_parquet_records(path)


def _prepare_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Mapping):
        return {str(key): _prepare_value(val) for key, val in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_prepare_value(item) for item in value]
    return value


def _prepare_record(record: Mapping[str, Any], *, for_csv: bool) -> dict[str, Any]:
    prepared: dict[str, Any] = {}
    for key, value in record.items():
        converted = _prepare_value(value)
        if (
            for_csv
            and isinstance(converted, (Mapping, Sequence))
            and not isinstance(converted, (str, bytes, bytearray))
        ):
            converted = json.dumps(converted, ensure_ascii=False)
        prepared[str(key)] = converted
    return prepared


def _json_stream(records: Iterable[Mapping[str, Any]]) -> Iterator[str]:
    yield "["
    first = True
    for record in records:
        if not first:
            yield ","
        else:
            first = False
        yield json.dumps(record, ensure_ascii=False)
    yield "]"


def _csv_stream(records: Iterable[Mapping[str, Any]], headers: Sequence[str]) -> Iterator[str]:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(headers))
    writer.writeheader()
    yield buffer.getvalue()
    buffer.seek(0)
    buffer.truncate(0)
    for record in records:
        writer.writerow(record)
        yield buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)


def _iter_chunk_raw_records(result: OptimizerChunkResultModel) -> Iterator[Mapping[str, Any]]:
    if result.combinations:
        for entry in result.combinations:
            if isinstance(entry, Mapping):
                yield dict(entry)
    for uri in _normalise_uri_list(result.combinations_uri):
        yield from _iter_records_from_uri(uri)


def _collect_chunk_indices(state: OptimizerChunkStateModel) -> list[int]:
    indices: set[int] = set()
    if state.count:
        try:
            total = int(state.count)
            if total > 0:
                indices.update(range(1, total + 1))
        except (TypeError, ValueError):
            pass
    for entry in state.completed_chunks:
        try:
            indices.add(int(entry))
        except (TypeError, ValueError):
            continue
    for key in state.progress.keys():
        try:
            indices.add(int(key))
        except (TypeError, ValueError):
            continue
    for key in state.results.keys():
        try:
            indices.add(int(key))
        except (TypeError, ValueError):
            continue
    return sorted(indices)


def _determine_chunk_status(
    state: OptimizerChunkStateModel, chunk_id: int
) -> Literal["pending", "running", "completed"]:
    key = str(chunk_id)
    if key in state.results:
        return "completed"
    try:
        completed = {int(entry) for entry in state.completed_chunks}
    except (TypeError, ValueError):
        completed = set()
    if chunk_id in completed:
        return "completed"
    progress_entry = state.progress.get(key)
    if state.active == chunk_id:
        return "running"
    if isinstance(progress_entry, Mapping) and progress_entry:
        return "running"
    return "pending"


def _build_chunk_entries(
    state: OptimizerChunkStateModel,
) -> list[OptimizerTaskChunkProgressModel]:
    entries: list[OptimizerTaskChunkProgressModel] = []
    for chunk_index in _collect_chunk_indices(state):
        progress_entry = state.progress.get(str(chunk_index))
        detail_payload = dict(progress_entry) if isinstance(progress_entry, Mapping) else {}
        result_entry = state.results.get(str(chunk_index))
        entries.append(
            OptimizerTaskChunkProgressModel(
                chunk_id=chunk_index,
                status=_determine_chunk_status(state, chunk_index),
                detail=detail_payload,
                result=result_entry,
            )
        )
    return entries

@router.post(
    "/tasks",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Submit a new optimizer job",
)
async def submit_job(payload: OptimizerJobSubmission, request: Request) -> OptimizerJobResponse:
    service = _get_service(request)
    try:
        snapshot = await service.submit_job(payload.to_request())
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return OptimizerJobResponse(job=OptimizerJobModel.from_snapshot(snapshot))


@router.get("/tasks", summary="List optimizer jobs")
async def list_jobs(request: Request) -> OptimizerJobListResponse:
    service = _get_service(request)
    snapshots = await service.list_jobs()
    return OptimizerJobListResponse(
        items=[OptimizerJobModel.from_snapshot(snapshot) for snapshot in snapshots]
    )


@router.get("/tasks/{job_id}", summary="Get a single optimizer job")
async def get_job(job_id: str, request: Request) -> OptimizerJobResponse:
    service = _get_service(request)
    snapshot = await service.get_job(job_id)
    if snapshot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Optimizer job not found")
    return OptimizerJobResponse(job=OptimizerJobModel.from_snapshot(snapshot))


@router.get(
    "/tasks/{job_id}/result",
    summary="Fetch the result for a completed optimizer job",
)
async def get_job_result(job_id: str, request: Request) -> OptimizerJobResultResponse:
    service = _get_service(request)
    snapshot = await service.get_job(job_id)
    if snapshot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Optimizer job not found")
    if snapshot.result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Result not available yet")
    return OptimizerJobResultResponse.from_snapshot(snapshot)


@router.get(
    "/tasks/{job_id}/chunks",
    response_model=OptimizerTaskChunkListResponse,
    summary="List chunk progress for an optimizer job",
)
async def list_job_chunks(job_id: str, request: Request) -> OptimizerTaskChunkListResponse:
    service = _get_service(request)
    snapshot = await service.get_job(job_id)
    if snapshot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Optimizer job not found")

    job_model = OptimizerJobModel.from_snapshot(snapshot)
    chunk_state = job_model.chunks
    if chunk_state is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Chunk metadata not available",
        )

    entries = _build_chunk_entries(chunk_state)
    completed_values: set[int] = set()
    for entry in chunk_state.completed_chunks:
        try:
            completed_values.add(int(entry))
        except (TypeError, ValueError):
            continue
    for key in chunk_state.results.keys():
        try:
            completed_values.add(int(key))
        except (TypeError, ValueError):
            continue
    try:
        completed_count = int(chunk_state.completed) if chunk_state.completed is not None else len(completed_values)
    except (TypeError, ValueError):
        completed_count = len(completed_values)

    total_candidates: list[int] = []
    if completed_values:
        total_candidates.append(max(completed_values))
    try:
        if chunk_state.count is not None:
            total_candidates.append(int(chunk_state.count))
    except (TypeError, ValueError):
        pass
    if entries:
        total_candidates.append(max(entry.chunk_id for entry in entries))
    total_chunks = max(total_candidates) if total_candidates else 0

    return OptimizerTaskChunkListResponse(
        job_id=job_model.id,
        plan_id=job_model.plan_id,
        total_chunks=total_chunks,
        completed=completed_count,
        completed_chunks=sorted(completed_values),
        chunks=entries,
        staging=chunk_state.staging,
    )


@router.get(
    "/tasks/{job_id}/chunks/{chunk_id}/download",
    summary="Download evaluated combinations for a completed chunk",
)
async def download_chunk_combinations(
    job_id: str,
    chunk_id: int,
    request: Request,
    download_format: Literal["json", "csv"] = Query("json", alias="format"),
) -> StreamingResponse:
    if chunk_id <= 0:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="chunk_id must be positive",
        )

    service = _get_service(request)
    snapshot = await service.get_job(job_id)
    if snapshot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Optimizer job not found")

    job_model = OptimizerJobModel.from_snapshot(snapshot)
    chunk_state = job_model.chunks
    if chunk_state is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Chunk metadata not available",
        )

    available_indices = set(_collect_chunk_indices(chunk_state))
    if available_indices and chunk_id not in available_indices:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Chunk not found")

    chunk_status = _determine_chunk_status(chunk_state, chunk_id)
    if chunk_status != "completed":
        if chunk_status == "running":
            detail_message = "Chunk is still running"
        else:
            detail_message = "Chunk has not started yet"
        raise HTTPException(status.HTTP_409_CONFLICT, detail=detail_message)

    chunk_result = chunk_state.results.get(str(chunk_id))
    if chunk_result is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Chunk result not available",
        )

    try:
        raw_iterator = _iter_chunk_raw_records(chunk_result)
        first_record = next(raw_iterator, None)
    except CombinationDataError as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc

    if first_record is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Chunk combinations not available",
        )

    filename = f"optimizer-job-{job_model.id}-chunk-{chunk_id}"

    if download_format == "csv":
        records_iter = chain([first_record], raw_iterator)
        processed_iter = (_prepare_record(record, for_csv=True) for record in records_iter)
        try:
            first_processed = next(processed_iter)
        except StopIteration:  # pragma: no cover - defensive
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                detail="Chunk combinations not available",
            ) from None
        stream_iter = chain([first_processed], processed_iter)
        headers = list(first_processed.keys())
        stream = _csv_stream(stream_iter, headers)
        media_type = "text/csv; charset=utf-8"
        filename = f"{filename}.csv"
    else:
        records_iter = chain([first_record], raw_iterator)
        processed_iter = (_prepare_record(record, for_csv=False) for record in records_iter)
        stream = _json_stream(processed_iter)
        media_type = "application/json"
        filename = f"{filename}.json"

    return StreamingResponse(
        stream,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete("/tasks/{job_id}", response_model=OptimizerTaskDeleteResponse)
async def delete_job(job_id: str, request: Request) -> OptimizerTaskDeleteResponse:
    service = _get_service(request)
    try:
        deleted = await service.delete_job(job_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Optimizer job not found")
    return OptimizerTaskDeleteResponse(deleted=True, status="deleted")
