"""API routes for audit service."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from collections import Counter, defaultdict
from typing import Any, Mapping
from urllib import request as urllib_request
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Query, Request, status

from .ai import AuditAiService
from .repository import AuditRepository
from .schemas import (
    AuditAiAnalyzeRequest,
    AuditAiReport,
    AuditAiReportsResponse,
    AuditFunnelResponse,
    AuditFunnelExplainResponse,
    AuditIngestRequest,
    AuditIngestResponse,
    AuditCollectorStatsResponse,
    AuditStageRouteMetric,
    AuditSubscriptionFanout,
    AuditIssueListResponse,
    AuditIssueResolveResponse,
)

router = APIRouter(tags=["audit"])


def _coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(float(text))
        except ValueError:
            return default
    return default


def _coerce_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off"}:
            return False
    return None


def _fetch_json(url: str, timeout_seconds: float) -> Mapping[str, Any]:
    request = urllib_request.Request(url, method="GET")
    with urllib_request.urlopen(request, timeout=max(0.1, float(timeout_seconds))) as response:
        status_code = int(getattr(response, "status", response.getcode()))
        payload = response.read()
    if status_code >= 400:
        raise RuntimeError(f"collector http status={status_code}")
    decoded = json.loads(payload.decode("utf-8")) if payload else {}
    if not isinstance(decoded, Mapping):
        raise RuntimeError("collector response must be an object")
    return decoded


def _coerce_route(value: Any) -> str:
    if isinstance(value, str):
        route = value.strip()
        if route:
            return route
    return "(unknown)"


def _coerce_symbols(value: Any) -> list[str]:
    if isinstance(value, str):
        token = value.strip()
        return [token] if token else []
    if isinstance(value, list):
        result: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                result.append(item.strip())
        return result
    return []


def _extract_symbols_from_strategy(payload: Mapping[str, Any]) -> list[str]:
    symbols: set[str] = set()
    direct_candidates = (
        payload.get("symbol"),
        payload.get("primary_symbol"),
        payload.get("secondary_symbol"),
    )
    for candidate in direct_candidates:
        for symbol in _coerce_symbols(candidate):
            if symbol not in {"--"}:
                symbols.add(symbol)

    parameters = payload.get("parameters")
    if isinstance(parameters, list):
        for item in parameters:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "").strip().lower()
            if name not in {"symbol", "symbol2", "symbols"}:
                continue
            for symbol in _coerce_symbols(item.get("value")):
                if symbol not in {"--"}:
                    symbols.add(symbol)
    return sorted(symbols)


def _build_subscription_fanout(
    strategies_payload: Mapping[str, Any],
) -> AuditSubscriptionFanout:
    raw_items = strategies_payload.get("strategies")
    if not isinstance(raw_items, list):
        return AuditSubscriptionFanout(
            available=False,
            detail="策略列表返回格式不正确",
        )

    symbol_to_strategies: dict[str, set[str]] = defaultdict(set)
    strategy_count = 0
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        strategy_id = str(item.get("id") or item.get("name") or "").strip()
        if not strategy_id:
            continue
        strategy_count += 1
        for symbol in _extract_symbols_from_strategy(item):
            symbol_to_strategies[symbol].add(strategy_id)

    if not symbol_to_strategies:
        return AuditSubscriptionFanout(
            available=False,
            strategy_count=strategy_count,
            detail="未解析到策略订阅 symbol",
        )

    unique_symbol_count = len(symbol_to_strategies)
    subscription_links = sum(len(strategy_ids) for strategy_ids in symbol_to_strategies.values())
    avg = round(subscription_links / unique_symbol_count, 6) if unique_symbol_count > 0 else None

    max_symbol = None
    max_symbol_strategies = 0
    for symbol, strategy_ids in symbol_to_strategies.items():
        size = len(strategy_ids)
        if size > max_symbol_strategies:
            max_symbol = symbol
            max_symbol_strategies = size

    return AuditSubscriptionFanout(
        available=True,
        strategy_count=strategy_count,
        unique_symbol_count=unique_symbol_count,
        subscription_links=subscription_links,
        avg_strategies_per_symbol=avg,
        max_symbol=max_symbol,
        max_symbol_strategies=max_symbol_strategies,
    )


def _candidate_collector_bases(configured_url: str) -> list[str]:
    base = configured_url.strip().rstrip("/")
    if not base:
        return []
    candidates = [base]
    parsed = urlparse(base)
    scheme = parsed.scheme or "http"
    host = parsed.hostname or ""
    port = parsed.port

    if not host:
        return candidates

    def _append(hostname: str) -> None:
        netloc = f"{hostname}:{port}" if port else hostname
        candidate = f"{scheme}://{netloc}"
        if candidate not in candidates:
            candidates.append(candidate)

    if host in {"service-watchdog", "service_watchdog"}:
        _append("127.0.0.1")
        _append("localhost")
    elif host in {"127.0.0.1", "localhost"}:
        _append("service-watchdog")

    return candidates


def _get_repository(request: Request) -> AuditRepository:
    repository = getattr(request.app.state, "audit_repository", None)
    if repository is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Audit repository unavailable")
    return repository


def _get_ai_service(request: Request) -> AuditAiService:
    service = getattr(request.app.state, "audit_ai_service", None)
    if service is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Audit AI service unavailable")
    return service


@router.post("/audit/events/ingest", response_model=AuditIngestResponse)
async def ingest_events(payload: AuditIngestRequest, request: Request) -> AuditIngestResponse:
    repository = _get_repository(request)
    accepted, dropped, issues_detected = await repository.ingest(payload.events)
    return AuditIngestResponse(accepted=accepted, dropped=dropped, issues_detected=issues_detected)


@router.get("/audit/funnel", response_model=AuditFunnelResponse)
async def get_funnel(
    request: Request,
    from_time: datetime | None = Query(None, alias="from"),
    to_time: datetime | None = Query(None, alias="to"),
    strategy_id: str | None = Query(None),
) -> AuditFunnelResponse:
    repository = _get_repository(request)
    return await repository.build_funnel(from_time=from_time, to_time=to_time, strategy_id=strategy_id)


@router.get("/audit/funnel/explain", response_model=AuditFunnelExplainResponse)
async def explain_funnel(
    request: Request,
    from_time: datetime | None = Query(None, alias="from"),
    to_time: datetime | None = Query(None, alias="to"),
    strategy_id: str | None = Query(None),
) -> AuditFunnelExplainResponse:
    repository = _get_repository(request)
    events = await repository.query_events(from_time=from_time, to_time=to_time, strategy_id=strategy_id)

    strategy_total = sum(1 for event in events if event.stage == "strategy")
    market_total = sum(1 for event in events if event.stage == "market_data")
    ratio = round(strategy_total / market_total, 6) if market_total > 0 else None

    strategy_route_counts: Counter[tuple[str, str]] = Counter()
    market_route_counts: Counter[tuple[str, str]] = Counter()
    for event in events:
        route = _coerce_route(event.params.get("route"))
        key = (event.service, route)
        if event.stage == "strategy":
            strategy_route_counts[key] += 1
        elif event.stage == "market_data":
            market_route_counts[key] += 1

    def _top_routes(counter: Counter[tuple[str, str]]) -> list[AuditStageRouteMetric]:
        items: list[AuditStageRouteMetric] = []
        for (service, route), total in counter.most_common(5):
            items.append(AuditStageRouteMetric(service=service, route=route, total=int(total)))
        return items

    api_url = str(getattr(request.app.state, "audit_api_service_url", "") or "").strip().rstrip("/")
    api_timeout_seconds = getattr(request.app.state, "audit_api_timeout_seconds", 2.0)
    try:
        api_timeout = max(0.1, float(api_timeout_seconds))
    except (TypeError, ValueError):
        api_timeout = 2.0

    fanout: AuditSubscriptionFanout | None = None
    if api_url:
        try:
            payload = await asyncio.to_thread(_fetch_json, f"{api_url}/strategies", api_timeout)
            fanout = _build_subscription_fanout(payload)
        except Exception as exc:
            fanout = AuditSubscriptionFanout(
                available=False,
                detail=f"获取策略订阅信息失败: {exc}",
            )

    insight = None
    if market_total > 0 and strategy_total > market_total:
        if fanout is not None and fanout.available and (fanout.avg_strategies_per_symbol or 0) > 1:
            insight = (
                "strategy 事件通常高于 market_data：除了行情入口事件，还包含策略运行态查询/控制接口请求；"
                f"当前平均每个 symbol 被 {fanout.avg_strategies_per_symbol:.2f} 个策略复用。"
            )
        else:
            insight = (
                "strategy 事件通常会高于 market_data：strategy 阶段统计的是策略相关请求与状态事件，"
                "不等价于单纯行情源事件数。"
            )

    return AuditFunnelExplainResponse(
        **{
            "from": from_time,
            "to": to_time,
            "strategy_total": strategy_total,
            "market_data_total": market_total,
            "strategy_vs_market_ratio": ratio,
            "strategy_unique_routes": len(strategy_route_counts),
            "market_data_unique_routes": len(market_route_counts),
            "strategy_top_routes": _top_routes(strategy_route_counts),
            "market_data_top_routes": _top_routes(market_route_counts),
            "subscription_fanout": fanout,
            "insight": insight,
        }
    )


@router.get("/audit/issues", response_model=AuditIssueListResponse)
async def list_issues(
    request: Request,
    status_filter: str | None = Query(None, alias="status"),
    severity: str | None = Query(None),
    stage: str | None = Query(None),
) -> AuditIssueListResponse:
    repository = _get_repository(request)
    items = await repository.list_issues(status=status_filter, severity=severity, stage=stage)
    return AuditIssueListResponse(items=items, total=len(items))


@router.post("/audit/issues/{issue_id}/resolve", response_model=AuditIssueResolveResponse)
async def resolve_issue(issue_id: str, request: Request) -> AuditIssueResolveResponse:
    repository = _get_repository(request)
    try:
        issue = await repository.resolve_issue(issue_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found") from exc
    return AuditIssueResolveResponse(issue=issue)


@router.post("/audit/ai/analyze", response_model=AuditAiReport)
async def analyze(payload: AuditAiAnalyzeRequest, request: Request) -> AuditAiReport:
    ai_service = _get_ai_service(request)
    return await ai_service.analyze(
        from_time=payload.from_time,
        to_time=payload.to_time,
        strategy_id=payload.strategy_id,
    )


@router.get("/audit/ai/reports", response_model=AuditAiReportsResponse)
async def list_reports(request: Request) -> AuditAiReportsResponse:
    repository = _get_repository(request)
    items = await repository.list_reports()
    return AuditAiReportsResponse(items=items, total=len(items))


@router.get("/audit/collector/stats", response_model=AuditCollectorStatsResponse)
async def get_collector_stats(request: Request) -> AuditCollectorStatsResponse:
    collector_url = str(getattr(request.app.state, "audit_collector_url", "") or "").strip()
    timeout_seconds = getattr(request.app.state, "audit_collector_timeout_seconds", 2.0)
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError):
        timeout = 2.0
    timeout = max(0.1, timeout)

    if not collector_url:
        return AuditCollectorStatsResponse(
            available=False,
            collector_url=None,
            detail="AUDIT_COLLECTOR_URL is not configured",
        )

    errors: list[str] = []
    for base in _candidate_collector_bases(collector_url):
        stats_url = f"{base}/watchdog/collect/stats"
        health_url = f"{base}/watchdog/collect/healthz"
        try:
            stats_payload, health_payload = await asyncio.gather(
                asyncio.to_thread(_fetch_json, stats_url, timeout),
                asyncio.to_thread(_fetch_json, health_url, timeout),
            )
        except Exception as exc:
            errors.append(f"{base}: {exc}")
            continue
        return AuditCollectorStatsResponse(
            available=True,
            collector_url=base,
            request_count=_coerce_int(stats_payload.get("request_count")),
            accepted=_coerce_int(stats_payload.get("accepted")),
            dropped=_coerce_int(stats_payload.get("dropped")),
            forwarded=_coerce_int(stats_payload.get("forwarded")),
            forward_failures=_coerce_int(stats_payload.get("forward_failures")),
            queue_size=_coerce_int(stats_payload.get("queue_size")),
            restored=_coerce_int(stats_payload.get("restored")),
            last_forward_at=str(stats_payload.get("last_forward_at") or "") or None,
            collector_enabled=_coerce_bool(health_payload.get("collector_enabled")),
            audit_ingest_url=str(stats_payload.get("audit_ingest_url") or "") or None,
            detail=None,
        )

    return AuditCollectorStatsResponse(
        available=False,
        collector_url=collector_url.rstrip("/"),
        detail=(
            "watchdog collector unreachable; "
            + "; ".join(errors[:2])
            + ("; ..." if len(errors) > 2 else "")
        ),
    )


@router.get("/healthz", summary="Health check")
async def health(request: Request) -> dict[str, object]:
    repository = getattr(request.app.state, "audit_repository", None)
    ai_service = getattr(request.app.state, "audit_ai_service", None)
    dependencies = {
        "repository": repository is not None,
        "ai": ai_service is not None,
    }
    return {
        "status": "ok" if all(dependencies.values()) else "degraded",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dependencies": dependencies,
    }
