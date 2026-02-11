"""System-level routes for the FastAPI backend."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from anyio import to_thread
from fastapi import APIRouter, HTTPException, Query, Request, status
import httpx

from src.server.documentation import ServiceDocsAggregator
from src.server.logs import (
    AggregateLogReader,
    LogQuery,
    LogReader,
    discover_log_files,
)

router = APIRouter(prefix="/system", tags=["system"])


def _is_docker_runtime() -> bool:
    if Path("/.dockerenv").exists():
        return True
    cgroup_path = Path("/proc/1/cgroup")
    if not cgroup_path.exists():
        return False
    try:
        content = cgroup_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    lowered = content.lower()
    return "docker" in lowered or "containerd" in lowered


def _is_local_compose_runtime() -> bool:
    return Path("/app/.git").exists()


def _format_runtime_display(started_at: datetime) -> str:
    return started_at.astimezone().strftime("%m-%d %H:%M")


def _extract_image_tag(image_ref: str) -> str | None:
    if not image_ref:
        return None
    ref = image_ref.strip()
    if not ref:
        return None
    if "@" in ref:
        ref = ref.split("@", 1)[0].strip()
    if ":" not in ref:
        return None
    if "/" in ref and ref.rsplit("/", 1)[-1].count(":") == 0:
        return None
    tag = ref.rsplit(":", 1)[-1].strip()
    return tag or None


async def _fetch_container_image_tag() -> str | None:
    socket_path = Path("/var/run/docker.sock")
    if not socket_path.exists():
        return None
    container_id = os.environ.get("HOSTNAME")
    if not container_id:
        return None
    transport = httpx.AsyncHTTPTransport(uds=str(socket_path))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://docker") as client:
            response = await client.get(f"/containers/{container_id}/json")
    except Exception:
        return None
    if response.status_code >= 400:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    image_ref = None
    config = payload.get("Config")
    if isinstance(config, dict):
        image_ref = config.get("Image")
    if not image_ref:
        image_ref = payload.get("Image")
    if not isinstance(image_ref, str):
        return None
    return _extract_image_tag(image_ref)


def _normalize_module_param(value: str | None) -> list[str] | None:
    if value is None:
        return None
    tokens = [token.strip() for token in value.split(",") if token.strip()]
    if not tokens:
        return None
    lowered = [token.lower() for token in tokens]
    if any(token == "all" for token in lowered):
        return ["all"]
    return lowered


def _prepare_log_readers(logging_config, module_param: str | None) -> list[tuple[str, LogReader]]:
    log_path = logging_config.resolve_log_path()
    log_dir = Path(logging_config.log_dir)
    base_dir = log_dir.parent
    discovered = discover_log_files(base_dir)
    discovered.setdefault(logging_config.module_name, log_path)

    normalized = _normalize_module_param(module_param)
    if normalized is None:
        return [(logging_config.module_name, LogReader(log_path))]

    if normalized == ["all"]:
        selected = sorted(discovered.items())
        if not selected:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No log files available",
            )
    else:
        selected: list[tuple[str, Path]] = []
        for token in normalized:
            matched = next(
                (
                    (name, path)
                    for name, path in discovered.items()
                    if name.lower() == token
                ),
                None,
            )
            if matched is not None:
                selected.append(matched)
        if not selected:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Requested log module not found",
            )
    return [(name, LogReader(path)) for name, path in selected]


@router.get("/info", summary="Return application metadata")
async def system_info(request: Request) -> dict:
    settings = request.app.state.settings
    discovery_snapshot = getattr(request.app.state, "service_discovery_snapshot", None)
    started_at = getattr(request.app.state, "started_at", None)
    if not isinstance(started_at, datetime):
        started_at = datetime.now(timezone.utc)
    display_version = settings.version
    if _is_docker_runtime() and _is_local_compose_runtime():
        display_version = _format_runtime_display(started_at)
    elif _is_docker_runtime():
        image_tag = await _fetch_container_image_tag()
        if image_tag:
            display_version = image_tag

    return {
        "name": settings.app_name,
        "version": settings.version,
        "display_version": display_version,
        "debug": settings.debug,
        "docs_url": settings.docs_url,
        "redoc_url": settings.redoc_url,
        "openapi_url": settings.openapi_url,
        "request_id": getattr(request.state, "request_id", None),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "service_discovery": discovery_snapshot,
    }


@router.get("/services", summary="List downstream services and their documentation status")
async def list_services(request: Request) -> dict:
    settings = request.app.state.settings
    headers = None
    if settings.service_docs_auth_header_name and settings.service_docs_auth_header_value:
        headers = {
            settings.service_docs_auth_header_name: settings.service_docs_auth_header_value
        }
    aggregator = ServiceDocsAggregator(
        settings.service_docs,
        timeout=settings.docs_request_timeout,
        headers=headers,
    )
    results = await aggregator.collect(include_spec=False)
    discovery_snapshot = getattr(request.app.state, "service_discovery_snapshot", None)
    return {
        "services": [result.to_summary() for result in results],
        "discovery": discovery_snapshot,
    }


@router.get("/logs", summary="Query application log entries")
async def read_logs(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    levels: list[str] = Query(default_factory=list, alias="level"),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    search: str | None = Query(None, min_length=1, max_length=200),
    module: str | None = Query(None, description="Log module name or 'all' for aggregation"),
) -> dict:
    resources = getattr(request.app.state, "resources", None)
    logging_config = getattr(resources, "logging_config", None)
    if logging_config is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logging is not configured",
        )

    if start and end and end < start:
        start, end = end, start

    readers = _prepare_log_readers(logging_config, module)
    query = LogQuery(
        page=page,
        page_size=page_size,
        levels=tuple(levels),
        start=start,
        end=end,
        search=search,
    )
    if len(readers) == 1:
        reader = readers[0][1]
        result = await to_thread.run_sync(reader.fetch, query)
        entries = [entry.to_dict() for entry in result.entries]
        latest_sequence = result.entries[0].sequence if result.entries else None
        source_path = str(result.source_path)
        updated_at = (
            result.source_updated_at.isoformat() if result.source_updated_at else None
        )
        source_payload = {"path": source_path, "updated_at": updated_at}
    else:
        aggregate = AggregateLogReader(readers)
        result = await to_thread.run_sync(aggregate.fetch, query)
        entries = [entry.to_dict() for entry in result.entries]
        latest_sequence = result.entries[0].sequence if result.entries else None
        source_paths = [str(path) for path in result.source_paths]
        updated_at = (
            result.source_updated_at.isoformat() if result.source_updated_at else None
        )
        source_payload = {
            "path": "multiple",
            "paths": source_paths,
            "updated_at": updated_at,
        }

    return {
        "entries": entries,
        "pagination": {
            "page": result.page,
            "page_size": result.page_size,
            "total": result.total,
            "has_next": result.has_next,
        },
        "available_levels": list(result.available_levels),
        "filters": {
            "levels": [level.upper() for level in levels],
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "search": search.strip() if search else None,
        },
        "source": source_payload,
        "generated_at": result.generated_at.isoformat(),
        "latest_sequence": latest_sequence,
    }


@router.get("/logs/stream", summary="Long-poll for incremental log entries")
async def stream_logs(
    request: Request,
    after_sequence: int | None = Query(None, ge=0),
    after: datetime | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    levels: list[str] = Query(default_factory=list, alias="level"),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    search: str | None = Query(None, min_length=1, max_length=200),
    module: str | None = Query(None, description="Log module name or 'all' for aggregation"),
) -> dict:
    resources = getattr(request.app.state, "resources", None)
    logging_config = getattr(resources, "logging_config", None)
    if logging_config is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Logging is not configured",
        )

    if start and end and end < start:
        start, end = end, start

    readers = _prepare_log_readers(logging_config, module)
    query = LogQuery(
        page=1,
        page_size=limit,
        levels=tuple(levels),
        start=start,
        end=end,
        search=search,
    )

    if len(readers) == 1:
        reader = readers[0][1]
        result = await to_thread.run_sync(
            reader.tail,
            query,
            after_sequence,
            after,
            limit,
        )
        source_path = str(result.source_path)
        updated_at = (
            result.source_updated_at.isoformat() if result.source_updated_at else None
        )
        source_payload = {"path": source_path, "updated_at": updated_at}
        entries = [entry.to_dict() for entry in result.entries]
        latest_sequence = result.latest_sequence
        has_more = result.has_more
        available_levels = list(result.available_levels)
        generated_at = result.generated_at.isoformat()
    else:
        aggregate = AggregateLogReader(readers)
        result = await to_thread.run_sync(
            aggregate.tail,
            query,
            after_sequence,
            after,
            limit,
        )
        source_paths = [str(path) for path in result.source_paths]
        updated_at = (
            result.source_updated_at.isoformat() if result.source_updated_at else None
        )
        source_payload = {
            "path": "multiple",
            "paths": source_paths,
            "updated_at": updated_at,
        }
        entries = [entry.to_dict() for entry in result.entries]
        latest_sequence = result.latest_sequence
        has_more = result.has_more
        available_levels = list(result.available_levels)
        generated_at = result.generated_at.isoformat()

    return {
        "entries": entries,
        "latest_sequence": latest_sequence,
        "has_more": has_more,
        "available_levels": available_levels,
        "filters": {
            "levels": [level.upper() for level in levels],
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "search": search.strip() if search else None,
        },
        "source": source_payload,
        "generated_at": generated_at,
    }
