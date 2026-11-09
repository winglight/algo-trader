"""Documentation aggregation routes."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from ati_shared_sdk.common.http_security import get_current_user

from src.server.documentation import (
    ServiceDocResult,
    ServiceDocsAggregator,
    summarise_openapi_spec,
    summarise_service_collection,
)

router = APIRouter(prefix="/system/docs", tags=["system"], dependencies=[Depends(get_current_user)])


def _get_cached_openapi(request: Request) -> tuple[dict, str]:
    state = request.app.state
    cached_spec = getattr(state, "_cached_openapi_document", None)
    cached_at = getattr(state, "_cached_openapi_cached_at", None)
    if cached_spec is None:
        cached_spec = request.app.openapi()
        cached_at = datetime.now(timezone.utc).isoformat()
        state._cached_openapi_document = cached_spec
        state._cached_openapi_cached_at = cached_at
    if not isinstance(cached_at, str):
        cached_at = datetime.now(timezone.utc).isoformat()
        state._cached_openapi_cached_at = cached_at
    return cached_spec, cached_at


def _get_service_docs_cache(request: Request) -> dict[str, ServiceDocResult]:
    state = request.app.state
    cache = getattr(state, "_cached_service_docs", None)
    if not isinstance(cache, dict):
        cache = {}
        state._cached_service_docs = cache
    return cache


def _merge_with_cache(
    results: list[ServiceDocResult],
    cache: dict[str, ServiceDocResult],
) -> list[ServiceDocResult]:
    merged: list[ServiceDocResult] = []
    for result in results:
        cached = cache.get(result.name)
        if result.status == "online" and result.openapi is not None:
            cache[result.name] = result
            merged.append(result)
            continue

        if cached is not None:
            merged.append(
                ServiceDocResult(
                    name=result.name,
                    url=result.url or cached.url,
                    status="stale",
                    openapi=cached.openapi,
                    error=result.error,
                    kind=cached.kind,
                    summary=cached.summary,
                    fetched_at=cached.fetched_at,
                )
            )
        else:
            merged.append(result)

    return merged


def _gateway_document(spec: dict, service_name: str) -> dict | None:
    """Document actual public gateway operations when release Swagger is off.

    This is a gateway contract, never a claim that downstream Swagger/health
    is online. Keep only the selected operations and their referenced schemas.
    """
    methods = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
    paths = {}
    for path, item in spec.get("paths", {}).items():
        selected = {method: operation for method, operation in item.items()
                    if method in methods and service_name in operation.get("tags", [])}
        if selected:
            paths[path] = {**{k: v for k, v in item.items() if k not in methods}, **selected}
    if not paths:
        return None
    components, pending, seen = {}, [paths], set()
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            ref = value.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/") and ref not in seen:
                seen.add(ref)
                parts = ref.split("/")
                if len(parts) == 4:
                    category, name = parts[2:]
                    source = spec.get("components", {}).get(category, {}).get(name)
                    if source is not None:
                        components.setdefault(category, {})[name] = source
                        pending.append(source)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return {"openapi": spec["openapi"], "info": {
        **spec.get("info", {}), "title": f"{service_name} · ATI Trading System gateway"},
        "paths": paths, "components": components,
        "x-ati-documentation-source": {"kind": "gateway", "service": service_name}}


@router.get("/aggregate", summary="Aggregate downstream and core OpenAPI specifications")
async def aggregate_docs(request: Request) -> dict:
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
    downstream_results = await aggregator.collect(include_spec=True)
    application_spec, cached_at = _get_cached_openapi(request)
    if request.app.openapi_url is None:
        for result in downstream_results:
            if result.http_status == 404:
                gateway = _gateway_document(application_spec, result.name)
                if gateway is not None:
                    result.openapi = gateway
                    result.summary = summarise_openapi_spec(gateway)
                    result.kind = "gateway"
                    result.status = "online"
                    result.error = None
                    result.url = None
                    result.fetched_at = cached_at
    cache = _get_service_docs_cache(request)
    # NOTE: `_merge_with_cache` preserves cached specs as stale entries when
    # downstream fetches fail, so future maintainers should keep merge logic in sync
    # with the expectations captured in the doc-aggregation tests.
    downstream_results = _merge_with_cache(downstream_results, cache)

    application_summary = summarise_openapi_spec(application_spec)
    application_result = ServiceDocResult(
        name=settings.app_name or getattr(request.app, "title", "application"),
        url=request.app.openapi_url,
        status="online",
        openapi=application_spec,
        error=None,
        kind="application",
        summary=application_summary,
        fetched_at=cached_at,
    )

    all_results = [application_result, *downstream_results]
    overall_summary = summarise_service_collection(all_results)
    generated_at = overall_summary.pop("generated_at", None)

    return {
        "generated_at": generated_at,
        "summary": overall_summary,
        "services": [result.to_payload() for result in all_results],
    }
