"""System-level routes for the FastAPI backend."""

from __future__ import annotations

import asyncio
import logging
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping
from urllib.parse import urljoin

from anyio import to_thread
from fastapi import APIRouter, HTTPException, Query, Request, status
import httpx
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from ati_shared_sdk.common.env_shared import load_env_file
from src.server.documentation import ServiceDocsAggregator
from ati_shared_sdk.common.log_reader import (
    AggregateLogReader,
    LogQuery,
    LogReader,
    discover_log_files,
)
from ati_shared_sdk.common.notification_localization import (
    attach_localized_content,
    build_ib_gateway_restart_content,
)
from src.server.license import screeners_access_allowed
from src.server.log_details import decode_log_id, read_detail, require_log_admin, summary_entries
from ati_shared_sdk.common.retained_logs import RetainedLogBudget, RetainedLogError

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
    localized_content = build_ib_gateway_restart_content(
        succeeded=succeeded, occurred_at=occurred_at, reason=reason, error=error
    )
    try:
        notification = await manager.push(
            localized_content["zh"]["message"],
            level="warning" if not succeeded else "info",
            category="system",
            title="IB Gateway 连接组件通知",
            metadata=attach_localized_content({
                "service": "ib-gateway",
                "status": "succeeded" if succeeded else "failed",
                "reason": reason,
                "error": error if not succeeded else None,
                "source": source,
                "timestamp": occurred_at.isoformat(),
            }, localized_content),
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


def _broker_adapter_info_from_source(
    *,
    adapter_id: str | None = None,
    display_name: str | None = None,
    environment: str | None = None,
    adapter_version: str | None = None,
    protocol_version: str | None = None,
) -> dict[str, str | None]:
    normalized_id = str(adapter_id or "").strip().lower()
    normalized_environment = str(environment or "").strip().upper()
    if not normalized_id:
        return {
            "kind": "unknown",
            "label": "Broker Adapter Unavailable",
            "description": "Broker Runner manifest is unavailable; active adapter is unknown",
            "environment": None,
            "adapter_version": None,
            "protocol_version": None,
            "status": "unknown",
        }
    return {
        "kind": normalized_id,
        "label": str(display_name or adapter_id or normalized_id).strip(),
        "description": f"Active {normalized_environment or 'UNKNOWN'} broker adapter profile",
        "environment": normalized_environment or None,
        "adapter_version": str(adapter_version or "").strip() or None,
        "protocol_version": str(protocol_version or "").strip() or None,
        "status": "active",
    }


def _load_broker_runner_env() -> dict[str, str]:
    env_path = _project_root() / "config" / "broker_runner_service.env"
    return load_env_file(env_path)


def _broker_runner_url_from_env_file(env_map: Mapping[str, str]) -> str | None:
    raw_url = str(env_map.get("BROKER_RUNNER_SERVICE_REGISTRY_URL") or "").strip()
    if raw_url:
        return raw_url.rstrip("/")
    host = str(env_map.get("BROKER_RUNNER_SERVICE_REGISTRY_HOST") or "").strip()
    port = str(env_map.get("BROKER_RUNNER_SERVICE_REGISTRY_PORT") or "").strip()
    scheme = str(env_map.get("BROKER_RUNNER_SERVICE_REGISTRY_SCHEME") or "http").strip() or "http"
    if host and port:
        return f"{scheme}://{host}:{port}".rstrip("/")
    return None


def _candidate_broker_runner_urls(app) -> list[str]:
    candidates: list[str] = []
    discovery = getattr(app.state, "service_discovery", None)
    if discovery is not None:
        candidates.append("__discovery__")
    registry = getattr(app.state, "service_registry", None)
    for name in ("broker-runner", "broker_runner"):
        if registry is None:
            continue
        try:
            service = registry.get(name)
        except Exception:
            continue
        health_url = str(getattr(service, "health_url", "") or "").strip()
        if health_url.endswith("/healthz"):
            candidates.append(health_url[: -len("/healthz")])
        elif health_url:
            candidates.append(health_url)
    env_map = _load_broker_runner_env()
    for value in (
        os.environ.get("BROKER_RUNNER_URL"),
        os.environ.get("ACCOUNT_BROKER_RUNNER_URL"),
        os.environ.get("ORDERS_BROKER_RUNNER_URL"),
        os.environ.get("MARKET_DATA_BROKER_RUNNER_URL"),
        _broker_runner_url_from_env_file(env_map),
    ):
        text = str(value or "").strip()
        if text:
            candidates.append(text.rstrip("/"))
    if _is_docker_runtime():
        candidates.append("http://broker-runner-service:8115")
    candidates.append("http://127.0.0.1:8115")

    unique: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        unique.append(candidate)
    return unique


async def _discovered_broker_runner_url(app) -> str | None:
    discovery = getattr(app.state, "service_discovery", None)
    if discovery is not None:
        try:
            instance = await discovery.get_service("broker-runner")
            if instance is None:
                instance = await discovery.get_service("broker_runner")
        except Exception:
            instance = None
        if instance is not None and str(getattr(instance, "url", "") or "").strip():
            return str(instance.url).strip().rstrip("/")
    return None


async def _fetch_broker_runner_manifest(app) -> Mapping[str, object] | None:
    base_url = await _discovered_broker_runner_url(app)
    if base_url:
        manifest = await _fetch_broker_runner_manifest_from_url(base_url)
        if manifest is not None:
            return manifest

    urls = [url for url in _candidate_broker_runner_urls(app) if url != "__discovery__"]
    results = await asyncio.gather(
        *(_fetch_broker_runner_manifest_from_url(url) for url in urls[:4]),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, Mapping):
            return result
    return None


async def _fetch_broker_runner_manifest_from_url(base_url: str) -> Mapping[str, object] | None:
    try:
        timeout = httpx.Timeout(0.5, connect=0.2)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(urljoin(f"{base_url.rstrip('/')}/", "broker/manifest"))
        response.raise_for_status()
        payload = response.json()
    except Exception:
        return None
    return payload if isinstance(payload, Mapping) else None


async def _build_broker_adapter_info(app) -> dict[str, str | None]:
    manifest = await _fetch_broker_runner_manifest(app)
    if manifest is not None:
        return _broker_adapter_info_from_source(
            adapter_id=str(manifest.get("adapter_id") or ""),
            display_name=str(manifest.get("display_name") or ""),
            environment=str(manifest.get("environment") or ""),
            adapter_version=str(manifest.get("adapter_version") or ""),
            protocol_version=str(manifest.get("protocol_version") or ""),
        )
    return _broker_adapter_info_from_source()


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _build_unknown_container_status(container_id: str | None = None) -> dict[str, object]:
    return {
        "container": container_id,
        "running": None,
        "exists": False,
        "status": "unknown" if container_id else None,
    }


def _get_watchdog_url(settings) -> str:
    raw = getattr(settings, "service_watchdog_url", None)
    text = str(raw or "").strip()
    if not text:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service watchdog URL is not configured",
        )
    if "://" not in text:
        text = f"http://{text}"
    return text.rstrip("/")


async def _invoke_watchdog_action(
    settings,
    path: str,
    *,
    timeout: float,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    url = f"{_get_watchdog_url(settings)}{path}"
    try:
        async with httpx.AsyncClient(timeout=max(1.0, float(timeout))) as client:
            response = await client.post(url, json=payload or {})
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Service watchdog request failed: {exc}",
        ) from exc
    try:
        body = response.json()
    except ValueError:
        body = {"detail": response.text.strip()}
    if not isinstance(body, dict):
        body = {"detail": str(body)}
    if response.status_code >= 400:
        detail = body.get("detail") or body.get("error") or response.text.strip()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(detail or f"Service watchdog returned {response.status_code}"),
        )
    return dict(body)


async def _probe_ib_gateway(app, *, timeout: float) -> bool | None:
    discovered = await _discovered_broker_runner_url(app)
    candidates = [url for url in _candidate_broker_runner_urls(app) if url != "__discovery__"]
    base_url = discovered or candidates[0]
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{base_url}/broker/market/ibkr-research/ready")
            response.raise_for_status()
            connected = response.json().get("connected")
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    return connected if isinstance(connected, bool) else None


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


def _prepare_log_readers(logging_config, module_param: str | None, *, retained: bool = False) -> list[tuple[str, LogReader]]:
    log_path = logging_config.resolve_log_path()
    log_dir = Path(logging_config.log_dir)
    base_dir = log_dir.parent
    discovered = discover_log_files(base_dir)
    discovered.setdefault(logging_config.module_name, log_path)

    budget = RetainedLogBudget() if retained else None
    normalized = _normalize_module_param(module_param)
    if normalized is None:
        return [(logging_config.module_name, LogReader(log_path, retained_root=base_dir if retained else None, retained_budget=budget))]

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
    return [(name, LogReader(path, retained_root=base_dir if retained else None, retained_budget=budget)) for name, path in selected]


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
    app_env = os.environ.get("APP_ENV", "").strip()
    screeners_enabled = screeners_access_allowed(app)
    return {
        "name": settings.app_name,
        "version": settings.version,
        "app_env": app_env or None,
        "demo_mode": app_env.lower() == "demo",
        "display_version": display_version,
        "debug": settings.debug,
        "docs_url": settings.docs_url,
        "redoc_url": settings.redoc_url,
        "openapi_url": settings.openapi_url,
        "request_id": request_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "service_discovery": discovery_snapshot,
        "broker_adapter": await _build_broker_adapter_info(app),
        "features": {
            "screeners": {
                "enabled": screeners_enabled,
                "visible": screeners_enabled,
                "adminPreview": screeners_enabled,
            }
        },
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


async def _fetch_retained_page(reader, query, available_modules=()):
    try:
        return await to_thread.run_sync(reader.fetch, query)
    except RetainedLogError as exc:
        code = "log_query_" + exc.code
        http_status = 413 if exc.code in {"scan_limit", "record_too_large"} else 409
        if exc.code == "unsafe_path":
            http_status = 404
        detail = {"code": code}
        if available_modules:
            detail["available_modules"] = list(available_modules)
        if exc.code == "scan_limit":
            detail["message"] = (
                "Retained log query limit reached. Select one module in Logs "
                "or reduce page_size. The retained file count or returned-record "
                "budget was exceeded. "
                "No partial results were returned."
            )
        raise HTTPException(http_status, detail=detail) from None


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
    summary_only: bool = Query(False, description="Return lightweight summaries with lazy detail IDs"),
    progressive: bool = Query(True, description="Return a bounded recent page while the full index builds"),
    request_id: str | None = Query(None, max_length=255),
) -> dict:
    if summary_only is True:
        require_log_admin(request)
    elif isinstance(request_id, str) and request_id.strip():
        raise HTTPException(400, detail={"code": "request_id_requires_summary"})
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
    readers = _prepare_log_readers(logging_config, module, retained=summary_only is True)
    from ..log_index import IndexedLogQuery
    query = IndexedLogQuery(
        page=page,
        page_size=page_size,
        levels=tuple(levels),
        start=start,
        end=end,
        search=search,
        request_id=request_id,
    )
    if summary_only is True:
        from ..log_index import IndexedLogReader
        indexed = IndexedLogReader(readers, Path(logging_config.log_dir).parent,
                                   budget=readers[0][1]._retained_budget)
        if progressive is True:
            from ..log_preview import recent_page
            class RecentReader:
                def fetch(self, query):
                    return recent_page(readers, Path(logging_config.log_dir).parent, query)
            result, complete, index_error = await _fetch_retained_page(RecentReader(), query, available_modules)
        else:
            result = await _fetch_retained_page(indexed, query, available_modules)
            complete = True
            index_error = None
        entries = summary_entries(result.entries, readers, request)
        latest_sequence = next((entry.sequence for entry in result.entries if not entry.retained), None)
        source_payload = {
            "path": str(readers[0][1].path) if len(readers) == 1 else "multiple",
            "paths": [str(path) for path in result.source_paths],
            "updated_at": result.source_updated_at.isoformat() if result.source_updated_at else None,
        }
    elif len(readers) == 1:
        reader = readers[0][1]
        result = await _fetch_retained_page(reader, query, available_modules)
        entries = (summary_entries(result.entries, readers, request) if summary_only is True
                   else [entry.to_dict() for entry in result.entries])
        latest_sequence = next((entry.sequence for entry in result.entries if not entry.retained), None)
        source_path = str(result.source_path)
        updated_at = (
            result.source_updated_at.isoformat() if result.source_updated_at else None
        )
        source_payload = {"path": source_path, "updated_at": updated_at}
    else:
        aggregate = AggregateLogReader(readers)
        result = await _fetch_retained_page(aggregate, query, available_modules)
        entries = (summary_entries(result.entries, readers, request) if summary_only is True
                   else [entry.to_dict() for entry in result.entries])
        latest_sequence = next((entry.sequence for entry in result.entries if not entry.retained), None)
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
            "request_id": request_id.strip() if request_id else None,
        },
        "source": source_payload,
        "available_modules": available_modules,
        "generated_at": result.generated_at.isoformat(),
        "latest_sequence": latest_sequence,
        "query_status": {"complete": complete, "coverage": "complete" if complete else "recent",
                         "indexing": not complete and not index_error, "error": index_error}
                         if summary_only is True else {"complete": True},
    }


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
    summary_only: bool = Query(False, description="Return lightweight summaries with lazy detail IDs"),
) -> dict:
    if summary_only is True:
        require_log_admin(request)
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
        entries = (summary_entries(result.entries, readers, request) if summary_only is True
                   else [entry.to_dict() for entry in result.entries])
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
        entries = (summary_entries(result.entries, readers, request) if summary_only is True
                   else [entry.to_dict() for entry in result.entries])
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


@router.get("/logs/details/{log_id}", summary="Read one redacted log detail on demand")
async def log_detail(request: Request, log_id: str) -> JSONResponse:
    try:
        module, digest = decode_log_id(log_id, request)
        resources = getattr(request.app.state, "resources", None)
        logging_config = getattr(resources, "logging_config", None)
        if logging_config is None:
            raise HTTPException(503, detail={"code": "log_details_not_configured"})
        try:
            readers = [(name, reader) for name, reader in _prepare_log_readers(logging_config, "all") if name == module]
        except HTTPException as exc:
            if exc.status_code == 404:
                raise HTTPException(410, detail={"code": "log_detail_expired"}) from None
            raise
        if not readers:
            raise HTTPException(410, detail={"code": "log_detail_expired"})
        path = readers[0][1].path
        root = Path(logging_config.log_dir).parent
        payload = await to_thread.run_sync(read_detail, path, digest, root, log_id)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise


@router.get("/logs/events", summary="Subscribe to incremental log entries")
async def log_events(
    request: Request,
    after_sequence: int | None = Query(None, ge=0),
    limit: int = Query(100, ge=1, le=500),
    levels: list[str] = Query(default_factory=list, alias="level"),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    search: str | None = Query(None, min_length=1, max_length=200),
    module: str | None = Query(None),
    summary_only: bool = Query(False),
) -> StreamingResponse:
    # Validate before sending SSE headers so configuration errors remain HTTP errors.
    initial = await stream_logs(request, after_sequence, None, limit, levels, start, end, search, module, summary_only is True)

    async def events():
        from ..log_changes import log_changes
        payload = initial
        cursor = after_sequence
        async with log_changes(request,module) as changes:
            catchup = True
            while not await request.is_disconnected():
                yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
                cursor = payload.get("latest_sequence") or cursor
                if not payload.get("has_more") and not catchup:
                    await changes.wait()
                catchup = False
                payload = await stream_logs(request, cursor, None, limit, levels, start, end, search, module, summary_only is True)

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/runtime/status", summary="Fetch runtime container status")
async def runtime_status(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    app_payload = {
        "container": None,
        "running": None,
        "exists": None,
        "status": "managed-by-compose",
    }
    ib_payload = _build_unknown_container_status("ib-gateway")
    probe = await _probe_ib_gateway(request.app, timeout=timeout)
    if probe is not None:
        ib_payload["running"] = probe
        ib_payload["exists"] = probe
        ib_payload["status"] = "reachable" if probe else "unreachable"

    return {"app": app_payload, "ib_gateway": ib_payload}


@router.post("/runtime/ib-gateway/start", summary="Start ib-gateway container")
async def start_ib_gateway(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    return await _invoke_watchdog_action(
        settings,
        "/watchdog/actions/ib-gateway/start",
        timeout=timeout,
        payload={"reason": "manual ib-gateway start", "source": "api:manual"},
    )


@router.post("/runtime/ib-gateway/stop", summary="Stop ib-gateway container")
async def stop_ib_gateway(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    timeout = float(getattr(settings, "service_restart_timeout", 5.0))
    return await _invoke_watchdog_action(
        settings,
        "/watchdog/actions/ib-gateway/stop",
        timeout=timeout,
        payload={"reason": "manual ib-gateway stop", "source": "api:manual"},
    )


@router.post("/runtime/ib-gateway/restart", summary="Restart ib-gateway container")
async def restart_ib_gateway(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    # IB Gateway may need several minutes to finish GUI login and expose both
    # VNC and the native API. Keep this request alive for watchdog readiness.
    timeout = max(float(getattr(settings, "service_restart_timeout", 120.0)), 360.0)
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
        result = await _invoke_watchdog_action(
            settings,
            "/watchdog/actions/ib-gateway/restart",
            timeout=timeout,
            payload={"reason": reason, "source": source},
        )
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
    return await _invoke_watchdog_action(
        settings,
        "/watchdog/actions/services/restart-all",
        timeout=timeout,
        payload={"reason": "manual runtime restart", "source": "api:manual"},
    )


@router.post("/runtime/shutdown", summary="Shutdown runtime containers")
async def shutdown_runtime(request: Request) -> dict[str, object]:
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            "Runtime shutdown is disabled in the backend. "
            "Use docker compose down from the host."
        ),
    )
