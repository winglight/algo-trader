"""System-level routes for the FastAPI backend."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from anyio import to_thread
from fastapi import APIRouter, HTTPException, Query, Request, status
import httpx

from src.common.ib_gateway import IBGatewaySettings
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


def _normalize_docker_host(value: str | None) -> str:
    if value and value.strip():
        return value.strip()
    if Path("/var/run/docker.sock").exists():
        return "unix:///var/run/docker.sock"
    return "http://localhost:2375"


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


async def _docker_request(
    method: str,
    *,
    host: str,
    path: str,
    timeout: float,
) -> httpx.Response:
    if host.startswith("unix://"):
        socket_path = host.replace("unix://", "", 1)
        transport = httpx.AsyncHTTPTransport(uds=socket_path)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://docker", timeout=timeout
        ) as client:
            return await client.request(method, path)
    normalized = host
    if "//" not in normalized:
        normalized = f"http://{normalized}"
    url = f"{normalized.rstrip('/')}{path}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await client.request(method, url)


async def _fetch_container_status(
    *,
    host: str,
    container_id: str,
    timeout: float,
) -> dict[str, object]:
    response = await _docker_request(
        "GET",
        host=host,
        path=f"/containers/{quote(container_id, safe='')}/json",
        timeout=timeout,
    )
    if response.status_code == status.HTTP_404_NOT_FOUND:
        return {
            "container": container_id,
            "running": False,
            "exists": False,
            "status": "not_found",
        }
    if response.status_code >= 400:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Docker API 请求失败（状态 {response.status_code}）",
        )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    state = payload.get("State") if isinstance(payload, dict) else None
    running = None
    state_status = None
    if isinstance(state, dict):
        running = state.get("Running")
        state_status = state.get("Status")
    return {
        "container": container_id,
        "running": bool(running) if running is not None else None,
        "exists": True,
        "status": state_status if isinstance(state_status, str) else None,
    }


async def _docker_container_action(
    *,
    host: str,
    container_id: str,
    action: str,
    timeout: float,
) -> dict[str, object]:
    response = await _docker_request(
        "POST",
        host=host,
        path=f"/containers/{quote(container_id, safe='')}/{action}",
        timeout=timeout,
    )
    succeeded = response.status_code in {
        status.HTTP_200_OK,
        status.HTTP_204_NO_CONTENT,
        status.HTTP_304_NOT_MODIFIED,
    }
    detail = None
    if response.text:
        detail = response.text.strip()
    if not detail:
        detail = (
            "执行成功" if succeeded else f"执行失败（状态 {response.status_code}）"
        )
    return {
        "container": container_id,
        "action": action,
        "succeeded": succeeded,
        "status_code": response.status_code,
        "detail": detail,
    }


async def _compose_restart_action(*, timeout: float) -> dict[str, object]:
    command = ("docker", "compose", "-f", "docker/docker-compose.yml", "restart")
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(_project_root()),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return {
            "container": "runtime",
            "action": "restart",
            "succeeded": False,
            "status_code": 127,
            "detail": "未找到 docker 命令",
        }

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return {
            "container": "runtime",
            "action": "restart",
            "succeeded": False,
            "status_code": 408,
            "detail": f"执行超时（{timeout:.0f}s）",
        }

    stdout_text = stdout.decode("utf-8", errors="ignore").strip()
    stderr_text = stderr.decode("utf-8", errors="ignore").strip()
    succeeded = process.returncode == 0
    detail = stdout_text or stderr_text
    if not detail:
        detail = (
            "执行成功"
            if succeeded
            else f"执行失败（退出码 {process.returncode if process.returncode is not None else -1}）"
        )
    return {
        "container": "runtime",
        "action": "restart",
        "succeeded": succeeded,
        "status_code": process.returncode if process.returncode is not None else -1,
        "detail": detail,
    }


async def _restart_runtime_via_docker_api(settings, *, timeout: float) -> dict[str, object]:
    steps: list[dict[str, object]] = []
    ib_container = settings.ib_gateway_docker_container or "ib-gateway"
    if ib_container:
        ib_host = _normalize_docker_host(settings.ib_gateway_docker_host)
        result = await _docker_container_action(
            host=ib_host, container_id=ib_container, action="restart", timeout=timeout
        )
        result["step"] = "ib-gateway"
        steps.append(result)

    for service in settings.managed_services:
        if service.name == "api":
            continue
        if not service.docker_container:
            continue
        host = _normalize_docker_host(service.docker_host)
        result = await _docker_container_action(
            host=host,
            container_id=service.docker_container,
            action="restart",
            timeout=timeout,
        )
        result["step"] = service.name
        steps.append(result)

    app_service = next(
        (service for service in settings.managed_services if service.name == "api"),
        None,
    )
    if app_service and app_service.docker_container:
        host = _normalize_docker_host(app_service.docker_host)
        result = await _docker_container_action(
            host=host,
            container_id=app_service.docker_container,
            action="restart",
            timeout=timeout,
        )
        result["step"] = "api"
        steps.append(result)

    succeeded = all(step.get("succeeded") for step in steps) if steps else False
    failed_steps = [
        str(step.get("step"))
        for step in steps
        if not step.get("succeeded") and step.get("step")
    ]
    detail = (
        "已通过 Docker API 重启系统容器"
        if succeeded
        else f"Docker API 重启失败：{', '.join(failed_steps) if failed_steps else '未知步骤'}"
    )
    return {
        "container": "runtime",
        "action": "restart",
        "succeeded": succeeded,
        "status_code": 200 if succeeded else 503,
        "detail": detail,
        "steps": steps,
    }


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
    ib_host = _normalize_docker_host(settings.ib_gateway_docker_host)
    app_service = next(
        (service for service in settings.managed_services if service.name == "api"),
        None,
    )
    app_container = app_service.docker_container if app_service else None
    app_host = _normalize_docker_host(
        app_service.docker_host if app_service else None
    )

    app_payload: dict[str, object]
    if app_container:
        app_payload = await _fetch_container_status(
            host=app_host, container_id=app_container, timeout=timeout
        )
    else:
        app_payload = {
            "container": None,
            "running": None,
            "exists": False,
            "status": None,
        }

    ib_payload: dict[str, object]
    if ib_container:
        try:
            ib_payload = await _fetch_container_status(
                host=ib_host, container_id=ib_container, timeout=timeout
            )
        except Exception:
            ib_payload = {
                "container": ib_container,
                "running": None,
                "exists": False,
                "status": "unknown",
            }
    else:
        ib_payload = {
            "container": None,
            "running": None,
            "exists": False,
            "status": None,
        }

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
    host = _normalize_docker_host(settings.ib_gateway_docker_host)
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    return await _docker_container_action(
        host=host, container_id=container_id, action="start", timeout=timeout
    )


@router.post("/runtime/ib-gateway/stop", summary="Stop ib-gateway container")
async def stop_ib_gateway(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    container_id = settings.ib_gateway_docker_container or "ib-gateway"
    if not container_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="未配置 IB Gateway 容器",
        )
    host = _normalize_docker_host(settings.ib_gateway_docker_host)
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    return await _docker_container_action(
        host=host, container_id=container_id, action="stop", timeout=timeout
    )


@router.post("/runtime/ib-gateway/restart", summary="Restart ib-gateway container")
async def restart_ib_gateway(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    container_id = settings.ib_gateway_docker_container or "ib-gateway"
    if not container_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="未配置 IB Gateway 容器",
        )
    host = _normalize_docker_host(settings.ib_gateway_docker_host)
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    return await _docker_container_action(
        host=host, container_id=container_id, action="restart", timeout=timeout
    )


@router.post("/runtime/restart", summary="Restart runtime containers")
async def restart_runtime(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    timeout = max(float(getattr(settings, "service_restart_timeout", 5.0)), 60.0)
    result = await _compose_restart_action(timeout=timeout)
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
        ib_host = _normalize_docker_host(settings.ib_gateway_docker_host)
        result = await _docker_container_action(
            host=ib_host, container_id=ib_container, action="stop", timeout=timeout
        )
        result["step"] = "ib-gateway"
        steps.append(result)

    for service in settings.managed_services:
        if service.name == "api":
            continue
        if not service.docker_container:
            continue
        host = _normalize_docker_host(service.docker_host)
        result = await _docker_container_action(
            host=host,
            container_id=service.docker_container,
            action="stop",
            timeout=timeout,
        )
        result["step"] = service.name
        steps.append(result)

    app_service = next(
        (service for service in settings.managed_services if service.name == "api"),
        None,
    )
    if app_service and app_service.docker_container:
        host = _normalize_docker_host(app_service.docker_host)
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
