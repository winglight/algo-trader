"""Documentation aggregation routes."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request

from src.server.documentation import (
    ServiceDocResult,
    ServiceDocsAggregator,
    summarise_openapi_spec,
    summarise_service_collection,
)

router = APIRouter(prefix="/system/docs", tags=["system"])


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
    cache = _get_service_docs_cache(request)
    # NOTE: `_merge_with_cache` preserves cached specs as stale entries when
    # downstream fetches fail, so future maintainers should keep merge logic in sync
    # with the expectations captured in the doc-aggregation tests.
    downstream_results = _merge_with_cache(downstream_results, cache)

    application_spec, cached_at = _get_cached_openapi(request)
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
