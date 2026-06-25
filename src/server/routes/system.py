"""System-level routes for the FastAPI backend."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from anyio import to_thread
from fastapi import APIRouter, HTTPException, Query, Request, status
import httpx
from pydantic import BaseModel

from src.common.ib_gateway import IBGatewaySettings
from src.common.runtime_control import (
    DockerRuntimeController,
    ManagedRuntimeTarget,
    normalize_docker_host,
    restart_managed_containers,
    run_compose_restart,
)
from src.server.documentation import ServiceDocsAggregator
from src.server.logs import (
    AggregateLogReader,
    LogQuery,
    LogReader,
    discover_log_files,
)

router = APIRouter(prefix="/system", tags=["system"])
LOGGER = logging.getLogger(__name__)


class RuntimeActionRequestPayload(BaseModel):
    reason: str | None = None
    source: str | None = None


def _normalize_runtime_action_reason(reason: str | None, *, default: str) -> str:
    if reason is None:
        return default
    text = str(reason).strip()
    return text or default


def _normalize_runtime_action_source(source: str | None, *, default: str) -> str:
    if source is None:
        return default
    text = str(source).strip()
    return text or default


async def _publish_ib_gateway_restart_notification(
    request: Request,
    *,
    succeeded: bool,
    reason: str,
    source: str,
    error: str | None = None,
) -> None:
    manager = getattr(request.app.state, "notifications", None)
    if manager is None:
        return
    occurred_at = datetime.now(timezone.utc)
    status_text = "已完成" if succeeded else "未完成"
    message = (
        f"IB Gateway 重启{status_text}。"
        f"时间：{occurred_at.isoformat()}。原因：{reason}"
    )
    if error:
        message = f"{message}。错误：{error}"
    try:
        notification = await manager.push(
            message,
            level="warning" if not succeeded else "info",
            category="system",
            title="IB Gateway 重启通知",
            metadata={
                "service": "ib-gateway",
                "status": "succeeded" if succeeded else "failed",
                "reason": reason,
                "error": error if not succeeded else None,
                "source": source,
                "timestamp": occurred_at.isoformat(),
            },
        )
        hub = getattr(request.app.state, "websocket_hub", None)
        if hub is not None:
            await hub.broadcast("notifications", notification.to_dict())
    except Exception:
        LOGGER.warning("Failed to publish IB Gateway restart notification", exc_info=True)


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


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


async def _fetch_container_status(
    *,
    host: str,
    container_id: str,
    timeout: float,
) -> dict[str, object]:
    controller = DockerRuntimeController(host=host, timeout=timeout)
    try:
        return await controller.fetch_container_status(container_id)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Docker API 请求失败（状态 {exc.response.status_code}）",
        ) from exc


def _build_unknown_container_status(container_id: str | None) -> dict[str, object]:
    return {
        "container": container_id,
        "running": None,
        "exists": False,
        "status": "unknown" if container_id else None,
    }


async def _fetch_container_status_or_unknown(
    *,
    host: str,
    container_id: str | None,
    timeout: float,
) -> dict[str, object]:
    if not container_id:
        return _build_unknown_container_status(None)
    try:
        return await _fetch_container_status(
            host=host,
            container_id=container_id,
            timeout=timeout,
        )
    except Exception:
        LOGGER.warning(
            "Failed to fetch runtime container status: container=%s host=%s",
            container_id,
            host,
            exc_info=True,
        )
        return _build_unknown_container_status(container_id)


async def _restart_runtime_via_docker_api(settings, *, timeout: float) -> dict[str, object]:
    targets = [
        ManagedRuntimeTarget(
            name=service.name,
            container_id=service.docker_container,
            docker_host=service.docker_host,
        )
        for service in settings.managed_services
        if service.docker_container
    ]
    result = await restart_managed_containers(
        targets,
        timeout=timeout,
        skip_names=set(),
    )
    if result.get("succeeded"):
        result["detail"] = "已通过 Docker API 重启系统容器（不含 IB Gateway）"
    return result


async def _probe_tcp(host: str, port: int, timeout: float) -> bool:
    if not host or port <= 0:
        return False
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host=host, port=port),
            timeout=timeout,
        )
    except Exception:
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass
    return True


async def _probe_ib_gateway(timeout: float) -> bool | None:
    try:
        settings = IBGatewaySettings.from_env()
    except Exception:
        return None
    return await _probe_tcp(settings.host, settings.port, timeout)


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


def _list_available_log_modules(logging_config) -> list[str]:
    log_path = logging_config.resolve_log_path()
    log_dir = Path(logging_config.log_dir)
    base_dir = log_dir.parent
    discovered = discover_log_files(base_dir)
    discovered.setdefault(logging_config.module_name, log_path)
    return sorted({name for name in discovered.keys() if name and str(name).strip()})


async def build_system_info_payload(app, request_id: str | None = None) -> dict[str, object]:
    settings = app.state.settings
    discovery_snapshot = getattr(app.state, "service_discovery_snapshot", None)
    started_at = getattr(app.state, "started_at", None)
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
        "request_id": request_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "service_discovery": discovery_snapshot,
    }


@router.get("/info", summary="Return application metadata")
async def system_info(request: Request) -> dict:
    return await build_system_info_payload(
        request.app,
        request_id=getattr(request.state, "request_id", None),
    )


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

    available_modules = _list_available_log_modules(logging_config)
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
        "available_modules": available_modules,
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

    available_modules = _list_available_log_modules(logging_config)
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
        "available_modules": available_modules,
        "filters": {
            "levels": [level.upper() for level in levels],
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "search": search.strip() if search else None,
        },
        "source": source_payload,
        "generated_at": generated_at,
    }


@router.get("/runtime/status", summary="Fetch runtime container status")
async def runtime_status(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    ib_container = settings.ib_gateway_docker_container or "ib-gateway"
    ib_host = normalize_docker_host(settings.ib_gateway_docker_host)
    app_service = next(
        (service for service in settings.managed_services if service.name == "api"),
        None,
    )
    app_container = app_service.docker_container if app_service else None
    app_host = normalize_docker_host(
        app_service.docker_host if app_service else None
    )

    app_payload = await _fetch_container_status_or_unknown(
        host=app_host,
        container_id=app_container,
        timeout=timeout,
    )
    ib_payload = await _fetch_container_status_or_unknown(
        host=ib_host,
        container_id=ib_container,
        timeout=timeout,
    )

    if ib_container and (
        ib_payload.get("running") is None or not ib_payload.get("exists")
    ):
        probe = await _probe_ib_gateway(timeout=timeout)
        if probe is not None:
            ib_payload["running"] = probe
            ib_payload["exists"] = bool(ib_payload.get("exists") or probe)
            ib_payload["status"] = "reachable" if probe else "unreachable"

    return {"app": app_payload, "ib_gateway": ib_payload}


@router.post("/runtime/ib-gateway/start", summary="Start ib-gateway container")
async def start_ib_gateway(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    container_id = settings.ib_gateway_docker_container or "ib-gateway"
    if not container_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="未配置 IB Gateway 容器",
        )
    host = normalize_docker_host(settings.ib_gateway_docker_host)
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    controller = DockerRuntimeController(host=host, timeout=timeout)
    return await controller.container_action(container_id, "start")


@router.post("/runtime/ib-gateway/stop", summary="Stop ib-gateway container")
async def stop_ib_gateway(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    container_id = settings.ib_gateway_docker_container or "ib-gateway"
    if not container_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="未配置 IB Gateway 容器",
        )
    host = normalize_docker_host(settings.ib_gateway_docker_host)
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    controller = DockerRuntimeController(host=host, timeout=timeout)
    return await controller.container_action(container_id, "stop")


@router.post("/runtime/ib-gateway/restart", summary="Restart ib-gateway container")
async def restart_ib_gateway(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    container_id = settings.ib_gateway_docker_container or "ib-gateway"
    if not container_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="未配置 IB Gateway 容器",
        )
    host = normalize_docker_host(settings.ib_gateway_docker_host)
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    controller = DockerRuntimeController(host=host, timeout=timeout)
    payload_dict: dict[str, object] = {}
    try:
        payload_dict = await request.json()
    except Exception:
        payload_dict = {}
    payload = RuntimeActionRequestPayload.model_validate(payload_dict or {})
    reason = _normalize_runtime_action_reason(
        payload.reason,
        default="manual ib-gateway restart",
    )
    source = _normalize_runtime_action_source(payload.source, default="api:manual")
    try:
        result = await controller.container_action(container_id, "restart")
    except Exception as exc:
        await _publish_ib_gateway_restart_notification(
            request,
            succeeded=False,
            reason=reason,
            source=source,
            error=str(exc),
        )
        raise
    await _publish_ib_gateway_restart_notification(
        request,
        succeeded=bool(result.get("succeeded")),
        reason=reason,
        source=source,
        error=None if result.get("succeeded") else str(result.get("detail") or ""),
    )
    return result


@router.post("/runtime/restart", summary="Restart runtime containers")
async def restart_runtime(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    timeout = max(float(getattr(settings, "service_restart_timeout", 5.0)), 60.0)
    result = await run_compose_restart(project_root=_project_root(), timeout=timeout)
    if result.get("succeeded"):
        return result
    if result.get("status_code") == 127:
        fallback = await _restart_runtime_via_docker_api(settings, timeout=timeout)
        detail = str(result.get("detail") or "").strip()
        fallback_detail = str(fallback.get("detail") or "").strip()
        fallback["detail"] = (
            f"{detail}；已自动切换为 Docker API 方式：{fallback_detail}"
            if detail
            else fallback_detail
        )
        return fallback
    return result


@router.post("/runtime/shutdown", summary="Shutdown runtime containers")
async def shutdown_runtime(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    steps: list[dict[str, object]] = []
    ib_container = settings.ib_gateway_docker_container or "ib-gateway"
    if ib_container:
        ib_host = normalize_docker_host(settings.ib_gateway_docker_host)
        controller = DockerRuntimeController(host=ib_host, timeout=timeout)
        result = await controller.container_action(ib_container, "stop")
        result["step"] = "ib-gateway"
        steps.append(result)

    for service in settings.managed_services:
        if service.name == "api":
            continue
        if not service.docker_container:
            continue
        host = normalize_docker_host(service.docker_host)
        controller = DockerRuntimeController(host=host, timeout=timeout)
        result = await controller.container_action(service.docker_container, "stop")
        result["step"] = service.name
        steps.append(result)

    app_service = next(
        (service for service in settings.managed_services if service.name == "api"),
        None,
    )
    if app_service and app_service.docker_container:
        host = normalize_docker_host(app_service.docker_host)
        result = await _docker_container_action(
            host=host,
            container_id=app_service.docker_container,
            action="stop",
            timeout=timeout,
        )
        result["step"] = "api"
        steps.append(result)

    succeeded = all(step.get("succeeded") for step in steps) if steps else False
    return {"succeeded": succeeded, "steps": steps}
