"""API routes for audit service."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from collections import Counter, defaultdict
from inspect import isawaitable
from typing import Any, Mapping, Sequence
from urllib import request as urllib_request
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, status

from src.config import load_project_env

from .ai import AUDIT_LLM_MODULE, AuditAiService
from .repository import AuditRepository
from .schemas import (
    AuditAiAnalyzeRequest,
    AuditAiReport,
    AuditAiReportsResponse,
    AuditAiReportDeleteResponse,
    AuditAiPromptTemplate,
    AuditAiPromptTemplateListResponse,
    AuditAiPromptTemplateUpdateRequest,
    AuditAiLogsResponse,
    AuditFunnelResponse,
    AuditFunnelExplainResponse,
    AuditIngestRequest,
    AuditIngestResponse,
    AuditCollectorStatsResponse,
    AuditToolDefinition,
    AuditToolListResponse,
    AuditToolRunRequest,
    AuditToolRunResponse,
    AuditStageRouteMetric,
    AuditSubscriptionFanout,
    AuditIssueListResponse,
    AuditIssueResolveResponse,
    AuditIssueBulkResolveResponse,
    AuditEventListResponse,
    AuditCounterfactualJobCreateRequest,
    AuditCounterfactualJobSummary,
    AuditCounterfactualJobResult,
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


def _build_strategy_fanout_url(api_url: str) -> str:
    query = urlencode({"compact": "true"})
    return f"{api_url.rstrip('/')}/strategies?{query}"


def _fetch_json_request(
    url: str,
    *,
    timeout_seconds: float,
    method: str = "GET",
    payload: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
) -> Mapping[str, Any]:
    body: bytes | None = None
    request_headers: dict[str, str] = {"Accept": "application/json"}
    if headers:
        request_headers.update(
            {str(key): str(value) for key, value in headers.items() if str(value).strip()}
        )
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib_request.Request(url, data=body, method=method.upper(), headers=request_headers)
    with urllib_request.urlopen(request, timeout=max(0.1, float(timeout_seconds))) as response:
        status_code = int(getattr(response, "status", response.getcode()))
        raw = response.read()
    if status_code >= 400:
        raise RuntimeError(f"http status={status_code}")
    if not raw:
        return {}
    decoded = json.loads(raw.decode("utf-8"))
    if not isinstance(decoded, Mapping):
        raise RuntimeError("response must be a JSON object")
    return decoded


def _fetch_json_request_value(
    url: str,
    *,
    timeout_seconds: float,
    method: str = "GET",
    payload: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
) -> Any:
    body: bytes | None = None
    request_headers: dict[str, str] = {"Accept": "application/json"}
    if headers:
        request_headers.update(
            {str(key): str(value) for key, value in headers.items() if str(value).strip()}
        )
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib_request.Request(url, data=body, method=method.upper(), headers=request_headers)
    with urllib_request.urlopen(request, timeout=max(0.1, float(timeout_seconds))) as response:
        status_code = int(getattr(response, "status", response.getcode()))
        raw = response.read()
    if status_code >= 400:
        raise RuntimeError(f"http status={status_code}")
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


def _service_base_url(service: Mapping[str, Any], default_base: str) -> str:
    health_url = _to_text(service.get("health_url"))
    if not health_url:
        return default_base.rstrip("/")
    parsed = urlparse(health_url)
    if not parsed.scheme or not parsed.netloc:
        return default_base.rstrip("/")
    path = parsed.path or ""
    if path.endswith("/healthz"):
        path = path[:-len("/healthz")]
    path = path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


_AUDIT_TOOLBOX_DEFINITIONS: list[AuditToolDefinition] = [
    AuditToolDefinition(
        id="strategy_subscription_runtime_check",
        title="策略订阅运行态自检",
        description="检查所有策略 runtime 的订阅目标、流状态和潜在重连异常。",
        category="diagnostics",
        default_params={"only_active": True, "runtime_refresh": False},
    ),
    AuditToolDefinition(
        id="services_healthz_check",
        title="服务健康自检",
        description="检查 managed services 健康状态，并补充核心功能接口可用性检查。",
        category="diagnostics",
        default_params={"check_functional": True},
    ),
    AuditToolDefinition(
        id="spec_strategy_signal_check",
        title="SPEC 策略交易信号自检",
        description="检查 SPEC deployment 的订阅、处理、信号、风控和订单链路，直接定位无交易原因。",
        category="diagnostics",
        default_params={"only_running": True, "event_limit": 20, "orders_page_size": 20},
    ),
    AuditToolDefinition(
        id="orders_sync_reconcile",
        title="订单同步与一致性修复",
        description="触发订单同步回填，统计本次回填影响，并完成订单/成交/持仓一致性复检。",
        category="repair",
        default_params={"symbol": "MES", "lookback_hours": 24, "wait_seconds": 2},
    ),
]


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


def _get_api_service_url(request: Request) -> str:
    base_url = str(getattr(request.app.state, "audit_api_service_url", "") or "").strip().rstrip("/")
    if not base_url:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="API service URL is not configured")
    return base_url


def _resolve_authorization_header(token: str | None) -> str | None:
    raw = str(token or "").strip()
    if not raw:
        return None
    parts = raw.split(" ", 1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return f"{parts[0].strip()} {parts[1].strip()}"
    return f"Bearer {raw}"


def _build_api_headers(request: Request) -> dict[str, str]:
    headers: dict[str, str] = {}
    incoming_authorization = request.headers.get("Authorization")
    authorization = _resolve_authorization_header(incoming_authorization)
    if not authorization:
        token = getattr(request.app.state, "audit_api_auth_token", None)
        authorization = _resolve_authorization_header(token)
    if authorization:
        headers["Authorization"] = authorization
    return headers


async def _call_llm_api(
    request: Request,
    *,
    method: str,
    path: str,
    params: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    base_url = _get_api_service_url(request)
    timeout = getattr(request.app.state, "audit_llm_api_timeout_seconds", 120.0)
    headers = _build_api_headers(request)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.request(
            method.upper(),
            f"{base_url}{path}",
            params=params,
            json=payload,
            headers=headers or None,
        )
    if response.status_code >= 400:
        detail = ""
        try:
            body = response.json()
            if isinstance(body, Mapping):
                detail = str(body.get("detail") or body.get("error") or "").strip()
        except Exception:
            detail = ""
        if not detail:
            detail = response.text.strip()
        raise HTTPException(
            status_code=response.status_code,
            detail=detail or "LLM API request failed",
        )
    body = response.json()
    if isinstance(body, Mapping):
        return body
    return {}


def _map_llm_template(payload: Mapping[str, Any]) -> AuditAiPromptTemplate | None:
    template_id = str(payload.get("id") or "").strip()
    name = str(payload.get("name") or "").strip()
    template = str(payload.get("template") or "").strip()
    if not template_id or not name or not template:
        return None
    return AuditAiPromptTemplate(
        id=template_id,
        name=name,
        template=template,
        description=str(payload.get("description") or "") or None,
        output_schema_hint=str(payload.get("output_schema_hint") or payload.get("outputSchemaHint") or "") or None,
        enabled=bool(payload.get("enabled", True)),
        updated_at=str(payload.get("updated_at") or payload.get("updatedAt") or "") or None,
    )


def _get_audit_session_factory(request: Request):
    session_factory = getattr(request.app.state, "audit_session_factory", None)
    if session_factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Audit database session is unavailable",
        )
    return session_factory


async def _consume_result_rows(result: Any, *, many: bool) -> list[dict[str, Any]]:
    if hasattr(result, "mappings"):
        mapping_result = result.mappings()
        rows = mapping_result.all() if many else [mapping_result.first()]
        if isawaitable(rows):
            rows = await rows
        if not many:
            rows = [item for item in rows if item is not None]
        return [dict(row) for row in rows]

    fetcher = result.fetchall if many else result.fetchone
    fetched = fetcher()
    if isawaitable(fetched):
        fetched = await fetched
    if not many:
        fetched = [] if fetched is None else [fetched]
    if not fetched:
        return []
    rows: list[dict[str, Any]] = []
    for row in fetched:
        if row is None:
            continue
        if isinstance(row, Mapping):
            rows.append(dict(row))
            continue
        if hasattr(row, "_mapping"):
            rows.append(dict(row._mapping))
            continue
        if hasattr(row, "keys") and callable(getattr(row, "keys")):
            keys = list(row.keys())
            rows.append({key: row[key] for key in keys})
            continue
        rows.append({})
    return rows


async def _db_execute(request: Request, sql: str, parameters: Sequence[Any] | None = None) -> None:
    session_factory = _get_audit_session_factory(request)
    async with session_factory() as session:
        await session.execute(sql, tuple(parameters or ()))
        await session.commit()


async def _db_fetch_all(
    request: Request, sql: str, parameters: Sequence[Any] | None = None
) -> list[dict[str, Any]]:
    session_factory = _get_audit_session_factory(request)
    async with session_factory() as session:
        result = await session.execute(sql, tuple(parameters or ()))
        return await _consume_result_rows(result, many=True)


async def _db_fetch_one(
    request: Request, sql: str, parameters: Sequence[Any] | None = None
) -> dict[str, Any] | None:
    rows = await _db_fetch_all(request, sql, parameters)
    return rows[0] if rows else None


async def _ensure_counterfactual_tables(request: Request) -> None:
    await _db_execute(
        request,
        """
        CREATE TABLE IF NOT EXISTS audit_counterfactual_jobs (
            job_id VARCHAR(191) PRIMARY KEY,
            status VARCHAR(32) NOT NULL,
            scenario VARCHAR(64) NOT NULL,
            request_json TEXT NULL,
            result_json TEXT NULL,
            rows_count INT NOT NULL DEFAULT 0,
            requested_by VARCHAR(191) NULL,
            error TEXT NULL,
            created_at DATETIME NOT NULL,
            started_at DATETIME NULL,
            finished_at DATETIME NULL,
            updated_at DATETIME NOT NULL
        )
        """,
    )


def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _map_llm_log(payload: Mapping[str, Any]) -> AuditAiLogEntry | None:
    entry_id = str(payload.get("id") or "").strip()
    timestamp = payload.get("timestamp")
    module = str(payload.get("module") or "").strip()
    if not entry_id or not timestamp or not module:
        return None
    return AuditAiLogEntry(
        id=entry_id,
        timestamp=timestamp,
        module=module,
        template_id=str(payload.get("template_id") or "").strip() or None,
        status=str(payload.get("status") or "unknown"),
        duration_ms=payload.get("duration_ms"),
        request_payload=payload.get("request_payload") if isinstance(payload.get("request_payload"), Mapping) else None,
        response_payload=payload.get("response_payload") if isinstance(payload.get("response_payload"), Mapping) else None,
        error=str(payload.get("error") or "") or None,
        model=str(payload.get("model") or "") or None,
        request_id=str(payload.get("request_id") or "") or None,
    )


def _state_service_url(request: Request, attr_name: str, fallback: str) -> str:
    raw = str(getattr(request.app.state, attr_name, "") or "").strip().rstrip("/")
    if raw:
        return raw
    return fallback.rstrip("/")


def _toolbox_timeout_seconds(request: Request) -> float:
    timeout_seconds = getattr(request.app.state, "audit_api_timeout_seconds", 2.0)
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError):
        timeout = 2.0
    return max(0.1, timeout)


def _coerce_bool_value(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off"}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _extract_subscription_targets(runtime_payload: Mapping[str, Any]) -> list[dict[str, str]]:
    runtime_section = runtime_payload.get("runtime")
    runtime_map = runtime_section if isinstance(runtime_section, Mapping) else runtime_payload
    market_data = runtime_map.get("market_data") if isinstance(runtime_map, Mapping) else None
    targets_raw: Any = None
    if isinstance(market_data, Mapping):
        targets_raw = market_data.get("subscription_targets")
        if not isinstance(targets_raw, list):
            targets_raw = market_data.get("targets")
        if not isinstance(targets_raw, list):
            targets_raw = market_data.get("subscriptions")
    if not isinstance(targets_raw, list):
        telemetry = runtime_map.get("telemetry") if isinstance(runtime_map, Mapping) else None
        if isinstance(telemetry, Mapping):
            targets_raw = telemetry.get("subscriptions")
    if not isinstance(targets_raw, list):
        return []
    targets: list[dict[str, str]] = []
    for item in targets_raw:
        if not isinstance(item, Mapping):
            continue
        symbol = _to_text(item.get("symbol"))
        interval = _to_text(item.get("interval") or item.get("timeframe"))
        state = _to_text(item.get("stream_state") or item.get("status") or item.get("state"))
        if not state:
            missing_streams = item.get("missing_streams")
            if isinstance(missing_streams, Sequence) and not isinstance(
                missing_streams, (str, bytes, bytearray)
            ):
                missing_items = [_to_text(entry) for entry in missing_streams if _to_text(entry)]
                if missing_items:
                    state = f"missing_streams:{','.join(missing_items)}"
            if not state:
                state = _to_text(item.get("last_failure_reason"))

        raw_streams = item.get("streams")
        stream_values: list[str] = []
        if isinstance(raw_streams, Sequence) and not isinstance(
            raw_streams, (str, bytes, bytearray)
        ):
            for entry in raw_streams:
                text = _to_text(entry)
                if text:
                    stream_values.append(text)
        else:
            stream = _to_text(item.get("stream") or item.get("stream_name") or item.get("channel"))
            if stream:
                stream_values.append(stream)
        if not stream_values:
            stream_values = [""]

        for stream in stream_values:
            targets.append(
                {
                    "symbol": symbol,
                    "interval": interval,
                    "stream": stream,
                    "state": state,
                }
            )
    return targets


def _is_unhealthy_subscription_state(state: str) -> bool:
    token = state.strip().lower()
    if not token:
        return False
    bad_keywords = ("linking", "disconnected", "failed", "error", "timeout", "stale", "missing")
    return any(keyword in token for keyword in bad_keywords)


def _tool_api_headers(request: Request) -> dict[str, str]:
    return _build_api_headers(request)


async def _run_strategy_subscription_runtime_check(
    request: Request,
    params: Mapping[str, Any],
) -> tuple[bool, str, list[str], dict[str, Any]]:
    output: list[str] = []
    api_base = _state_service_url(request, "audit_api_service_url", "http://algo-trader-backend:8000")
    timeout = _toolbox_timeout_seconds(request)
    headers = _tool_api_headers(request)
    only_active = _coerce_bool_value(params.get("only_active"), default=True)
    refresh = _coerce_bool_value(params.get("runtime_refresh"), default=False)
    output.append(f"[start] strategy_subscription_runtime_check api={api_base} only_active={only_active} refresh={refresh}")
    try:
        strategies_payload = await asyncio.to_thread(
            _fetch_json_request,
            f"{api_base}/strategies",
            timeout_seconds=timeout,
            method="GET",
            headers=headers,
        )
    except Exception as exc:
        output.append(f"[strategies] fetch failed: {exc}")
        return False, "策略列表获取失败", output, {"findings": ["策略列表获取失败"]}

    strategies_raw = strategies_payload.get("strategies")
    if not isinstance(strategies_raw, list):
        return False, "策略列表返回格式异常", output, {"findings": ["策略列表返回格式异常"]}

    findings: list[str] = []
    checked_items: list[dict[str, Any]] = []
    for item in strategies_raw:
        if not isinstance(item, Mapping):
            continue
        strategy_id = _to_text(item.get("id"))
        strategy_name = _to_text(item.get("name") or item.get("title") or item.get("runtime_name")) or strategy_id
        strategy_type = _to_text(item.get("strategy_type")).lower()
        is_screener = strategy_type == "screener" or item.get("screener_profile") is not None
        active = bool(item.get("active"))
        enabled = bool(item.get("enabled", True))
        if only_active and (not active or not enabled):
            continue
        if not strategy_id:
            continue
        runtime_url = f"{api_base}/strategies/{strategy_id}/runtime"
        if refresh:
            runtime_url = f"{runtime_url}?refresh=true"
        try:
            runtime_payload = await asyncio.to_thread(
                _fetch_json_request,
                runtime_url,
                timeout_seconds=timeout,
                method="GET",
                headers=headers,
            )
        except Exception as exc:
            msg = f"{strategy_name}({strategy_id}) runtime 获取失败: {exc}"
            findings.append(msg)
            output.append(f"[runtime] {msg}")
            checked_items.append(
                {
                    "id": strategy_id,
                    "name": strategy_name,
                    "active": active,
                    "enabled": enabled,
                    "runtime_ok": False,
                    "error": str(exc),
                    "subscription_targets": [],
                }
            )
            continue

        targets = _extract_subscription_targets(runtime_payload)
        symbols = sorted({target["symbol"] for target in targets if target["symbol"]})
        unhealthy_targets = [target for target in targets if _is_unhealthy_subscription_state(target.get("state", ""))]
        output.append(
            f"[runtime] {strategy_name}({strategy_id}) targets={len(targets)} symbols={','.join(symbols) or '-'} unhealthy={len(unhealthy_targets)}"
        )
        if active and (not is_screener) and len(targets) == 0:
            findings.append(f"{strategy_name}({strategy_id}) 运行中但未发现订阅目标")
        if unhealthy_targets:
            findings.append(f"{strategy_name}({strategy_id}) 存在 {len(unhealthy_targets)} 个异常订阅状态")
        if ("pair" in strategy_name.lower() or "pair" in strategy_type) and len(symbols) < 2:
            findings.append(f"{strategy_name}({strategy_id}) 疑似 Pair 策略但订阅 symbol 少于 2 个")

        checked_items.append(
            {
                "id": strategy_id,
                "name": strategy_name,
                "active": active,
                "enabled": enabled,
                "runtime_ok": True,
                "symbols": symbols,
                "subscription_targets": targets,
                "unhealthy_targets": unhealthy_targets,
            }
        )

    success = len(findings) == 0
    summary = "策略订阅运行态检查通过" if success else f"发现 {len(findings)} 个订阅/runtime 问题"
    for finding in findings[:50]:
        output.append(f"[finding] {finding}")
    return success, summary, output, {"checked": checked_items, "findings": findings}


async def _run_services_healthz_check(
    request: Request,
    params: Mapping[str, Any],
) -> tuple[bool, str, list[str], dict[str, Any]]:
    output: list[str] = []
    api_base = _state_service_url(request, "audit_api_service_url", "http://algo-trader-backend:8000")
    timeout = _toolbox_timeout_seconds(request)
    headers = _tool_api_headers(request)
    check_functional = _coerce_bool_value(params.get("check_functional"), default=True)
    output.append(f"[start] services_healthz_check api={api_base} functional={check_functional}")

    try:
        services_payload = await asyncio.to_thread(
            _fetch_json_request,
            f"{api_base}/services",
            timeout_seconds=timeout,
            method="GET",
            headers=headers,
        )
    except Exception as exc:
        output.append(f"[services] fetch failed: {exc}")
        return False, "服务列表获取失败", output, {"findings": ["服务列表获取失败"]}

    services_raw = services_payload.get("services")
    if not isinstance(services_raw, list):
        return False, "服务列表返回格式异常", output, {"findings": ["服务列表返回格式异常"]}

    findings: list[str] = []
    items: list[dict[str, Any]] = []
    for service in services_raw:
        if not isinstance(service, Mapping):
            continue
        name = _to_text(service.get("name") or "unknown")
        healthy = bool(service.get("healthy"))
        status_text = _to_text(service.get("status"))
        status_code = service.get("status_code")
        health_url = _to_text(service.get("health_url"))
        error_text = _to_text(service.get("error"))
        item: dict[str, Any] = {
            "name": name,
            "healthy": healthy,
            "status": status_text,
            "status_code": status_code,
            "health_url": health_url,
            "error": error_text or None,
            "functional_checks": [],
        }
        normalized_name = name.strip().lower().replace("_", "-")
        if normalized_name in {"ai-model-ops", "ai-model-ops-service", "ai", "news", "news-service"}:
            output.append(f"[service] {name} ignored")
            items.append(item)
            continue

        output.append(f"[service] {name} healthy={healthy} status={status_text} code={status_code}")
        if not healthy:
            findings.append(f"{name} 健康检查失败: {error_text or status_text or 'unknown'}")

        if check_functional:
            functional_checks = {
                "api": [
                    ("/healthz", "health"),
                    ("/strategies?limit=1", "object"),
                ],
                "account": [
                    ("/healthz", "health"),
                    ("/positions", "object"),
                ],
                "orders": [
                    ("/healthz", "health"),
                    ("/orders?limit=1", "object"),
                ],
                "market-data": [
                    ("/healthz", "health"),
                    ("/market/subscription", "array"),
                ],
                "risk": [
                    ("/healthz", "health"),
                    ("/risk/exit/summary?limit=1", "object"),
                ],
                "strategy": [
                    ("/healthz", "health"),
                    ("/strategies?limit=1", "object"),
                ],
                "simulation": [
                    ("/healthz", "health"),
                    ("/readyz", "health"),
                ],
                "strategy-studio": [
                    ("/healthz", "health"),
                ],
                "strategy-spec": [
                    ("/healthz", "health"),
                    ("/service-info", "object"),
                    ("/spec/runtime/summary", "object"),
                    ("/spec/deployments", "object"),
                ],
                "audit": [
                    ("/healthz", "health"),
                    ("/audit/funnel", "object"),
                ],
            }.get(normalized_name, [("/healthz", "health")])
            service_base = _service_base_url(service, api_base)
            for path, expected in functional_checks:
                url = f"{service_base}{path}"
                ok = True
                detail = "ok"
                code: int | None = None
                try:
                    payload = await asyncio.to_thread(
                        _fetch_json_request_value,
                        url,
                        timeout_seconds=timeout,
                        method="GET",
                        headers=headers,
                    )
                    code = 200
                    if expected == "health":
                        if not isinstance(payload, Mapping):
                            ok = False
                            detail = "health response must be a JSON object"
                        else:
                            status_value = _to_text(payload.get("status")).lower()
                            if status_value in {"offline", "error"}:
                                ok = False
                                detail = f"status={status_value}"
                            else:
                                detail = f"status={status_value or 'unknown'}"
                    elif expected == "object":
                        if not isinstance(payload, Mapping):
                            ok = False
                            detail = "response must be a JSON object"
                    elif expected == "array":
                        if not isinstance(payload, list):
                            ok = False
                            detail = "response must be a JSON array"
                    elif isinstance(payload, Mapping):
                        status_value = _to_text(payload.get("status")).lower()
                        if status_value in {"offline", "error"}:
                            ok = False
                            detail = f"status={status_value}"
                except Exception as exc:
                    ok = False
                    detail = str(exc)
                item["functional_checks"].append(
                    {"path": path, "ok": ok, "status_code": code, "detail": detail}
                )
                output.append(f"[func] {name} {path} ok={ok} detail={detail}")
                if not ok:
                    findings.append(f"{name} 功能检查失败: {path} ({detail})")
        items.append(item)

    success = len(findings) == 0
    summary = "服务健康检查通过" if success else f"发现 {len(findings)} 个健康/功能问题"
    for finding in findings[:80]:
        output.append(f"[finding] {finding}")
    return success, summary, output, {"services": items, "findings": findings}


def _event_payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
    payload = event.get("payload")
    return payload if isinstance(payload, Mapping) else {}


def _event_node_id(event: Mapping[str, Any]) -> str:
    payload = _event_payload(event)
    for value in (
        event.get("nodeId"),
        event.get("node_id"),
        payload.get("nodeId"),
        payload.get("node_id"),
        payload.get("signalNodeId"),
    ):
        text = _to_text(value)
        if text:
            return text
    return "unknown"


def _collect_reason_texts(value: Any, result: list[str]) -> None:
    if value is None:
        return
    if isinstance(value, str):
        text = value.strip()
        if text:
            result.append(text)
        return
    if isinstance(value, Mapping):
        for key in ("reason", "message", "detail", "error", "description", "explanation"):
            candidate = value.get(key)
            if isinstance(candidate, (str, Mapping, list, tuple)):
                _collect_reason_texts(candidate, result)
        for key in ("reasons", "events", "checks", "matchedRules", "issues", "diagnostics"):
            candidate = value.get(key)
            if isinstance(candidate, (list, tuple)):
                _collect_reason_texts(candidate, result)
        return
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
        for item in value:
            _collect_reason_texts(item, result)


def _event_reasons(event: Mapping[str, Any]) -> list[str]:
    raw: list[str] = []
    _collect_reason_texts(_event_payload(event), raw)
    deduped: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = " ".join(item.split())
        if not text or text in seen:
            continue
        seen.add(text)
        deduped.append(text[:240])
    return deduped


def _has_signal_action(event: Mapping[str, Any]) -> bool:
    payload = _event_payload(event)
    for key in ("action", "side", "latestSignalAction"):
        text = _to_text(payload.get(key)).upper()
        if text in {"BUY", "SELL", "LONG", "SHORT", "CLOSE"}:
            return True
    raw_signal = payload.get("rawSignal")
    if isinstance(raw_signal, Mapping):
        return _to_text(raw_signal.get("action")).upper() in {"BUY", "SELL", "LONG", "SHORT", "CLOSE"}
    return False


def _risk_decision(event: Mapping[str, Any]) -> str:
    payload = _event_payload(event)
    return _to_text(payload.get("riskDecision") or payload.get("decision") or payload.get("status")).lower()


def _order_failed(event: Mapping[str, Any]) -> bool:
    payload = _event_payload(event)
    name = _to_text(event.get("eventName") or event.get("event_name")).lower()
    status_text = _to_text(payload.get("status")).lower()
    return any(token in name or token in status_text for token in ("failed", "rejected", "blocked", "error"))


def _summarize_reason_list(reasons: Sequence[str], *, max_items: int = 3) -> str:
    if not reasons:
        return "未提供详细 reason"
    summary = "; ".join(reasons[:max_items])
    if len(reasons) > max_items:
        summary += f"; 另 {len(reasons) - max_items} 条"
    return summary


def _append_spec_issue(
    issues: list[dict[str, Any]],
    *,
    deployment_id: int,
    name: str,
    stage: str,
    title: str,
    detail: str,
    severity: str = "warning",
    node_id: str | None = None,
) -> None:
    issue = {
        "deployment_id": deployment_id,
        "deployment_name": name,
        "stage": stage,
        "severity": severity,
        "title": title,
        "detail": detail,
    }
    if node_id:
        issue["node_id"] = node_id
    issues.append(issue)


async def _run_spec_strategy_signal_check(
    request: Request,
    params: Mapping[str, Any],
) -> tuple[bool, str, list[str], dict[str, Any]]:
    output: list[str] = []
    api_base = _state_service_url(request, "audit_api_service_url", "http://algo-trader-backend:8000")
    timeout = _toolbox_timeout_seconds(request)
    headers = _tool_api_headers(request)
    only_running = _coerce_bool_value(params.get("only_running"), default=True)
    event_limit = max(1, min(50, _coerce_int(params.get("event_limit"), default=20)))
    orders_page_size = max(1, min(100, _coerce_int(params.get("orders_page_size"), default=20)))
    output.append(
        f"[start] spec_strategy_signal_check api={api_base} only_running={only_running} event_limit={event_limit}"
    )
    try:
        deployments_payload = await asyncio.to_thread(
            _fetch_json_request,
            f"{api_base}/specs/deployments",
            timeout_seconds=timeout,
            method="GET",
            headers=headers,
        )
    except Exception as exc:
        output.append(f"[spec-deployments] fetch failed: {exc}")
        return False, "SPEC deployment 列表获取失败", output, {"findings": ["SPEC deployment 列表获取失败"]}

    deployments = deployments_payload.get("items")
    if not isinstance(deployments, list):
        return False, "SPEC deployment 列表返回格式异常", output, {"findings": ["SPEC deployment 列表返回格式异常"]}

    findings: list[str] = []
    issues: list[dict[str, Any]] = []
    checked: list[dict[str, Any]] = []
    for deployment in deployments:
        if not isinstance(deployment, Mapping):
            continue
        deployment_id = _coerce_int(deployment.get("deploymentId") or deployment.get("deployment_id"))
        if deployment_id <= 0:
            continue
        name = _to_text(deployment.get("packageName") or deployment.get("package_name") or deployment.get("packageKey"))
        status_text = _to_text(deployment.get("status")).lower()
        if only_running and status_text != "running":
            output.append(f"[skip] deployment#{deployment_id} {name or '-'} status={status_text or '-'}")
            continue

        item_findings: list[str] = []
        item_issues: list[dict[str, Any]] = []
        try:
            log_groups = await asyncio.to_thread(
                _fetch_json_request,
                f"{api_base}/specs/deployments/{deployment_id}/runtime-log-groups?limit={event_limit}",
                timeout_seconds=timeout,
                method="GET",
                headers=headers,
            )
            performance = await asyncio.to_thread(
                _fetch_json_request,
                f"{api_base}/specs/deployments/{deployment_id}/performance?orders_page=1&orders_page_size={orders_page_size}",
                timeout_seconds=timeout,
                method="GET",
                headers=headers,
            )
        except Exception as exc:
            message = f"deployment#{deployment_id} {name or '-'} 运行详情获取失败: {exc}"
            findings.append(message)
            output.append(f"[deployment] {message}")
            checked.append({"deployment_id": deployment_id, "name": name, "status": status_text, "findings": [message]})
            continue

        subscription_events = log_groups.get("subscription") if isinstance(log_groups.get("subscription"), list) else []
        processing_events = log_groups.get("processing") if isinstance(log_groups.get("processing"), list) else []
        signal_events = log_groups.get("signal") if isinstance(log_groups.get("signal"), list) else []
        risk_events = log_groups.get("risk") if isinstance(log_groups.get("risk"), list) else []
        order_events = log_groups.get("order") if isinstance(log_groups.get("order"), list) else []
        filled_orders = _coerce_int(performance.get("filledOrderCount") or performance.get("filled_order_count"))
        trade_count = _coerce_int(performance.get("tradeCount") or performance.get("trade_count"))

        if status_text != "running":
            _append_spec_issue(
                item_issues,
                deployment_id=deployment_id,
                name=name,
                stage="deployment",
                severity="error",
                title="deployment 未运行",
                detail=f"当前状态为 {status_text or 'unknown'}，不会产生交易。",
            )
        if not subscription_events:
            _append_spec_issue(
                item_issues,
                deployment_id=deployment_id,
                name=name,
                stage="subscription",
                severity="error",
                title="未发现行情订阅事件",
                detail="信号链路停在数据订阅前。先确认 deployment 已启动并已向 market-data 注册订阅。",
            )
        else:
            bad_subscription_reasons: list[str] = []
            for event in subscription_events:
                if not isinstance(event, Mapping):
                    continue
                payload = _event_payload(event)
                status_value = _to_text(payload.get("status")).lower()
                reasons = _event_reasons(event)
                has_recovery_reason = any("未找到当前订阅" in reason or "自动恢复" in reason for reason in reasons)
                if status_value and status_value not in {"active", "ok", "ready", "healthy", "attached"}:
                    bad_subscription_reasons.extend(_event_reasons(event) or [f"subscription status={status_value}"])
                elif has_recovery_reason:
                    bad_subscription_reasons.extend(reasons)
            if bad_subscription_reasons:
                _append_spec_issue(
                    item_issues,
                    deployment_id=deployment_id,
                    name=name,
                    stage="subscription",
                    severity="warning",
                    title="行情订阅正在恢复或曾缺失",
                    detail=_summarize_reason_list(bad_subscription_reasons, max_items=2),
                )
        if subscription_events and not processing_events:
            _append_spec_issue(
                item_issues,
                deployment_id=deployment_id,
                name=name,
                stage="processing",
                severity="error",
                title="订阅后没有数据处理事件",
                detail="已有订阅事件，但未发现 runtime/processing 事件，链路停在数据处理前。",
            )

        generated_signals = [event for event in signal_events if isinstance(event, Mapping) and _has_signal_action(event)]
        not_generated = [
            event for event in signal_events
            if isinstance(event, Mapping)
            and _to_text(event.get("eventName") or event.get("event_name")) == "signal.not_generated"
        ]
        if processing_events and not signal_events:
            _append_spec_issue(
                item_issues,
                deployment_id=deployment_id,
                name=name,
                stage="signal",
                severity="error",
                title="数据已处理但没有信号事件",
                detail="已有处理事件，但未进入信号节点或未记录 signal 事件。",
            )
        has_trade_activity = bool(order_events) or filled_orders > 0 or trade_count > 0
        if signal_events and not generated_signals and not has_trade_activity:
            node_reasons: dict[str, list[str]] = defaultdict(list)
            for event in not_generated or [event for event in signal_events if isinstance(event, Mapping)]:
                node_reasons[_event_node_id(event)].extend(_event_reasons(event))
            if node_reasons:
                for node_id, reasons in list(node_reasons.items())[:5]:
                    title = "信号节点未生成交易信号"
                    detail = _summarize_reason_list(reasons)
                    if not reasons:
                        detail = "最近 signal 事件没有 BUY/SELL/CLOSE 动作，且事件 payload 未提供 reason。需要检查该节点运行输出是否写入 reason。"
                    _append_spec_issue(
                        item_issues,
                        deployment_id=deployment_id,
                        name=name,
                        stage="signal",
                        severity="warning",
                        title=title,
                        detail=detail,
                        node_id=None if node_id == "unknown" else node_id,
                    )
            else:
                _append_spec_issue(
                    item_issues,
                    deployment_id=deployment_id,
                    name=name,
                    stage="signal",
                    severity="warning",
                    title="信号事件没有交易动作",
                    detail="有 signal 事件但没有 BUY/SELL/CLOSE 动作，且未提供详细 reason。",
                )

        allowed_risk = any(_risk_decision(event) in {"allow", "passed", "pass", "ok"} for event in risk_events if isinstance(event, Mapping))
        blocked_risk = [event for event in risk_events if isinstance(event, Mapping) and _risk_decision(event) in {"block", "blocked", "fail", "failed", "reject", "rejected"}]
        if generated_signals and not risk_events:
            _append_spec_issue(
                item_issues,
                deployment_id=deployment_id,
                name=name,
                stage="risk",
                severity="error",
                title="信号后没有风控事件",
                detail="信号已生成，但未发现风控事件，链路停在 risk 前。",
            )
        for event in blocked_risk[:5]:
            _append_spec_issue(
                item_issues,
                deployment_id=deployment_id,
                name=name,
                stage="risk",
                severity="warning",
                title="近期有风控阻断",
                detail=_summarize_reason_list(_event_reasons(event)),
                node_id=_event_node_id(event) if _event_node_id(event) != "unknown" else None,
            )

        failed_orders = [event for event in order_events if isinstance(event, Mapping) and _order_failed(event)]
        if generated_signals and allowed_risk and not order_events and filled_orders <= 0:
            _append_spec_issue(
                item_issues,
                deployment_id=deployment_id,
                name=name,
                stage="order",
                severity="error",
                title="风控通过后没有订单事件",
                detail="信号和风控已通过，但未发现订单事件，链路停在下单前。",
            )
        for event in failed_orders[:5]:
            reason_text = _summarize_reason_list(_event_reasons(event))
            if any(issue.get("stage") == "risk" and issue.get("detail") == reason_text for issue in item_issues):
                continue
            _append_spec_issue(
                item_issues,
                deployment_id=deployment_id,
                name=name,
                stage="order",
                severity="warning",
                title="近期订单失败",
                detail=reason_text,
                node_id=_event_node_id(event) if _event_node_id(event) != "unknown" else None,
            )

        status_summary = (
            f"deployment#{deployment_id} {name or '-'} status={status_text or '-'} "
            f"sub={len(subscription_events)} proc={len(processing_events)} signal={len(signal_events)} "
            f"risk={len(risk_events)} order={len(order_events)} filled={filled_orders} trades={trade_count}"
        )
        item_findings = [
            f"{issue['title']}: {issue['detail']}"
            for issue in item_issues
        ]
        output.append(f"[spec] {status_summary} issues={len(item_issues)}")
        for issue in item_issues[:20]:
            node_suffix = f" node={issue['node_id']}" if issue.get("node_id") else ""
            full = f"{name or 'deployment'}#{deployment_id}: [{issue['stage']}] {issue['title']}{node_suffix} - {issue['detail']}"
            findings.append(full)
            issues.append(issue)
            output.append(f"[finding] {full}")
        checked.append(
            {
                "deployment_id": deployment_id,
                "name": name,
                "status": status_text,
                "event_counts": {
                    "subscription": len(subscription_events),
                    "processing": len(processing_events),
                    "signal": len(signal_events),
                    "risk": len(risk_events),
                    "order": len(order_events),
                },
                "filled_order_count": filled_orders,
                "trade_count": trade_count,
                "issues": item_issues,
                "findings": item_findings,
            }
        )

    success = len(findings) == 0
    summary = "SPEC 策略交易信号检查通过" if success else f"发现 {len(findings)} 个 SPEC 信号链路问题"
    if not checked:
        summary = "没有需要检查的 SPEC deployment"
        output.append("[result] 没有匹配的 SPEC deployment")
    return success, summary, output, {"checked": checked, "issues": issues, "findings": findings}


async def _trigger_orders_sync(request: Request) -> tuple[bool, list[str], Mapping[str, Any]]:
    output: list[str] = []
    timeout = _toolbox_timeout_seconds(request)
    orders_base = _state_service_url(
        request,
        "audit_orders_service_url",
        "http://algo-trader-orders:8101",
    )
    output.append(f"[sync] target={orders_base}/orders/sync")
    try:
        payload = await asyncio.to_thread(
            _fetch_json_request,
            f"{orders_base}/orders/sync",
            timeout_seconds=timeout,
            method="POST",
            payload={},
        )
    except Exception as exc:
        output.append(f"[sync] failed: {exc}")
        return False, output, {}
    accepted = bool(payload.get("accepted"))
    status_text = str(payload.get("status") or ("running" if accepted else "failed"))
    output.append(f"[sync] accepted={accepted} status={status_text} job_id={payload.get('job_id')}")
    return accepted, output, payload


def _toolbox_window_start(params: Mapping[str, Any]) -> datetime | None:
    lookback_hours = max(0, min(24 * 30, _coerce_int(params.get("lookback_hours"), default=24)))
    if lookback_hours <= 0:
        return None
    return datetime.now(timezone.utc) - timedelta(hours=lookback_hours)


async def _load_orders_snapshot(
    request: Request,
    *,
    symbol: str,
    limit: int,
    start_time: datetime | None = None,
) -> tuple[list[Mapping[str, Any]], list[str]]:
    output: list[str] = []
    timeout = _toolbox_timeout_seconds(request)
    orders_base = _state_service_url(
        request,
        "audit_orders_service_url",
        "http://algo-trader-orders:8101",
    )
    query = (
        f"{orders_base}/orders?symbol={symbol}&page=1&page_size={max(10, min(1000, limit))}"
        "&include_deleted=false&include_child_orders=true"
    )
    if start_time is not None:
        query += f"&start={start_time.isoformat()}"
    try:
        payload = await asyncio.to_thread(
            _fetch_json_request,
            query,
            timeout_seconds=timeout,
            method="GET",
        )
    except Exception as exc:
        output.append(f"[orders] fetch failed: {exc}")
        return [], output
    items = payload.get("items")
    if not isinstance(items, list):
        output.append("[orders] invalid response payload: items is not a list")
        return [], output
    records = [item for item in items if isinstance(item, Mapping)]
    filled_count = sum(1 for item in records if str(item.get("status") or "").lower() == "filled")
    output.append(f"[orders] fetched={len(records)} filled={filled_count}")
    return records, output


async def _load_account_position(
    request: Request,
    *,
    symbol: str,
) -> tuple[float | None, list[str]]:
    output: list[str] = []
    timeout = _toolbox_timeout_seconds(request)
    account_base = _state_service_url(
        request,
        "audit_account_service_url",
        "http://algo-trader-account:8100",
    )
    try:
        payload = await asyncio.to_thread(
            _fetch_json_request,
            f"{account_base}/positions",
            timeout_seconds=timeout,
            method="GET",
        )
    except Exception as exc:
        output.append(f"[account] fetch failed: {exc}")
        return None, output
    positions = payload.get("positions")
    if not isinstance(positions, list):
        output.append("[account] invalid response payload: positions is not a list")
        return None, output
    normalized_symbol = symbol.strip().upper()
    for item in positions:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("symbol") or "").strip().upper() != normalized_symbol:
            continue
        try:
            pos_value = float(item.get("position") or 0.0)
        except (TypeError, ValueError):
            pos_value = 0.0
        output.append(f"[account] {normalized_symbol} position={pos_value}")
        return pos_value, output
    output.append(f"[account] {normalized_symbol} position not found")
    return None, output


async def _query_order_consistency_db(
    symbol: str,
    *,
    start_time: datetime | None = None,
) -> tuple[dict[str, Any], list[str]]:
    output: list[str] = []
    try:
        from ati_shared_sdk.database.engine import create_async_engine
        from ati_shared_sdk.database.settings import DatabaseSettings
    except Exception as exc:  # pragma: no cover - defensive import guard
        output.append(f"[db] unavailable: {exc}")
        return {"available": False}, output

    load_project_env()
    try:
        settings = DatabaseSettings.from_env()
    except Exception as exc:
        output.append(f"[db] skipped: {exc}")
        return {"available": False}, output

    engine = create_async_engine(settings)
    normalized_symbol = symbol.strip().upper()
    start_filter = ""
    fill_params: list[Any] = [normalized_symbol]
    if start_time is not None:
        start_filter = " AND o.created_at >= ?"
        fill_params.append(start_time)
    try:
        async with engine.begin() as session:
            rows_result = await session.execute(
                f"""
                SELECT
                    o.id AS order_id,
                    o.action AS action,
                    o.status AS status,
                    o.adapter_order_id AS adapter_order_id,
                    o.quantity AS order_qty,
                    o.filled_quantity AS order_filled_qty,
                    o.realized_pnl AS order_realized_pnl,
                    o.commission AS order_commission,
                    o.created_at AS created_at,
                    COUNT(f.id) AS fill_count,
                    COALESCE(SUM(f.quantity), 0) AS fill_qty,
                    SUM(f.realized_pnl) AS fill_realized_pnl,
                    SUM(f.commission) AS fill_commission
                FROM orders o
                LEFT JOIN order_fills f ON f.order_id = o.id
                WHERE UPPER(o.symbol) = ?
                  AND UPPER(o.status) = 'FILLED'{start_filter}
                GROUP BY
                    o.id, o.action, o.status, o.adapter_order_id, o.quantity, o.filled_quantity,
                    o.realized_pnl, o.commission, o.created_at
                ORDER BY o.id DESC
                LIMIT 2000
                """,
                fill_params,
            )
            rows = list(rows_result.mappings().fetchall())

            net_result = await session.execute(
                """
                SELECT COALESCE(
                    SUM(
                        CASE
                            WHEN UPPER(o.action) = 'BUY' THEN COALESCE(f.quantity, 0)
                            ELSE -COALESCE(f.quantity, 0)
                        END
                    ),
                    0
                ) AS net_fill_position
                FROM order_fills f
                JOIN orders o ON o.id = f.order_id
                WHERE UPPER(o.symbol) = ?
                """,
                (normalized_symbol,),
            )
            net_row = net_result.mappings().fetchone() or {"net_fill_position": 0}
    except Exception as exc:
        output.append(f"[db] query failed: {exc}")
        return {"available": False, "reason": str(exc)}, output
    finally:
        await engine.dispose()

    missing_fill_ids: list[int] = []
    missing_adapter_order_id_ids: list[int] = []
    pnl_mismatch_ids: list[int] = []
    stale_metric_ids: list[int] = []
    for row in rows:
        order_id = int(row.get("order_id") or 0)
        fill_count = int(row.get("fill_count") or 0)
        adapter_order_id = str(row.get("adapter_order_id") or "").strip()
        order_realized = row.get("order_realized_pnl")
        fill_realized = row.get("fill_realized_pnl")
        if not adapter_order_id:
            missing_adapter_order_id_ids.append(order_id)
        if fill_count <= 0:
            missing_fill_ids.append(order_id)
            continue
        if order_realized is not None and fill_realized is None:
            stale_metric_ids.append(order_id)
            continue
        if order_realized is None or fill_realized is None:
            continue
        try:
            if abs(float(order_realized) - float(fill_realized)) > 1e-6:
                pnl_mismatch_ids.append(order_id)
        except (TypeError, ValueError):
            continue

    output.append(
        f"[db] filled_orders={len(rows)} missing_fills={len(missing_fill_ids)} "
        f"missing_adapter_order_id={len(missing_adapter_order_id_ids)} pnl_mismatch={len(pnl_mismatch_ids)}"
    )
    output.append(f"[db] stale_metric_orders={len(stale_metric_ids)}")
    if missing_fill_ids:
        output.append(f"[db] missing_fill_ids={missing_fill_ids[:20]}")
    if missing_adapter_order_id_ids:
        output.append(f"[db] missing_adapter_order_id_ids={missing_adapter_order_id_ids[:20]}")
    if pnl_mismatch_ids:
        output.append(f"[db] pnl_mismatch_ids={pnl_mismatch_ids[:20]}")
    if stale_metric_ids:
        output.append(f"[db] stale_metric_ids={stale_metric_ids[:20]}")

    return {
        "available": True,
        "symbol": normalized_symbol,
        "filled_orders": len(rows),
        "missing_fill_order_ids": missing_fill_ids,
        "missing_adapter_order_id_order_ids": missing_adapter_order_id_ids,
        "pnl_mismatch_order_ids": pnl_mismatch_ids,
        "stale_metric_order_ids": stale_metric_ids,
        "net_fill_position": float(net_row.get("net_fill_position") or 0.0),
    }, output


async def _query_orders_sync_impact_db(
    symbol: str,
    *,
    triggered_at: datetime,
) -> tuple[dict[str, Any], list[str]]:
    output: list[str] = []
    try:
        from ati_shared_sdk.database.engine import create_async_engine
        from ati_shared_sdk.database.settings import DatabaseSettings
    except Exception as exc:  # pragma: no cover - defensive import guard
        output.append(f"[db] unavailable: {exc}")
        return {"available": False}, output

    load_project_env()
    try:
        settings = DatabaseSettings.from_env()
    except Exception as exc:
        output.append(f"[db] skipped: {exc}")
        return {"available": False}, output

    engine = create_async_engine(settings)
    normalized_symbol = symbol.strip().upper()
    try:
        async with engine.begin() as session:
            orders_result = await session.execute(
                """
                SELECT
                    COUNT(*) AS updated_orders,
                    SUM(CASE WHEN UPPER(status) = 'FILLED' THEN 1 ELSE 0 END) AS updated_filled_orders,
                    SUM(
                        CASE
                            WHEN UPPER(status) = 'FILLED' AND (adapter_order_id IS NULL OR TRIM(adapter_order_id) = '') THEN 1
                            ELSE 0
                        END
                    ) AS missing_adapter_order_id_orders
                FROM orders
                WHERE UPPER(symbol) = ?
                  AND updated_at >= ?
                """,
                (normalized_symbol, triggered_at),
            )
            orders_row = orders_result.mappings().fetchone() or {}
            fills_result = await session.execute(
                """
                SELECT COUNT(*) AS new_fills
                FROM order_fills f
                JOIN orders o ON o.id = f.order_id
                WHERE UPPER(o.symbol) = ?
                  AND f.created_at >= ?
                """,
                (normalized_symbol, triggered_at),
            )
            fills_row = fills_result.mappings().fetchone() or {}
    except Exception as exc:
        output.append(f"[db] sync impact unavailable: {exc}")
        return {"available": False, "reason": str(exc)}, output
    finally:
        await engine.dispose()

    updated_orders = int(orders_row.get("updated_orders") or 0)
    updated_filled_orders = int(orders_row.get("updated_filled_orders") or 0)
    missing_adapter_order_id_orders = int(orders_row.get("missing_adapter_order_id_orders") or 0)
    new_fills = int(fills_row.get("new_fills") or 0)
    output.append(
        f"[sync-impact] updated_orders={updated_orders} "
        f"updated_filled_orders={updated_filled_orders} new_fills={new_fills} "
        f"missing_adapter_order_id_orders={missing_adapter_order_id_orders}"
    )
    return {
        "available": True,
        "symbol": normalized_symbol,
        "updated_orders": updated_orders,
        "updated_filled_orders": updated_filled_orders,
        "new_fills": new_fills,
        "missing_adapter_order_id_orders": missing_adapter_order_id_orders,
    }, output


async def _run_orders_consistency_check(
    request: Request,
    params: Mapping[str, Any],
) -> tuple[bool, str, list[str], dict[str, Any]]:
    symbol = str(params.get("symbol") or "MES").strip().upper() or "MES"
    order_limit = _coerce_int(params.get("order_limit"), default=500)
    start_time = _toolbox_window_start(params)
    output: list[str] = [f"[start] orders_consistency_check symbol={symbol} limit={order_limit}"]
    if start_time is not None:
        output.append(f"[window] start={start_time.isoformat()}")

    orders_snapshot, order_logs = await _load_orders_snapshot(
        request,
        symbol=symbol,
        limit=order_limit,
        start_time=start_time,
    )
    output.extend(order_logs)
    account_position, account_logs = await _load_account_position(request, symbol=symbol)
    output.extend(account_logs)
    db_result, db_logs = await _query_order_consistency_db(symbol, start_time=start_time)
    output.extend(db_logs)

    findings: list[str] = []
    if not orders_snapshot:
        findings.append("订单服务未返回订单数据")
    if not db_result.get("available"):
        findings.append("数据库检查不可用（仅完成接口侧检查）")
    else:
        if db_result.get("missing_fill_order_ids"):
            findings.append("存在 Filled 订单缺少 fill 明细")
        if db_result.get("missing_adapter_order_id_order_ids"):
            findings.append("存在 Filled 订单缺少 adapter_order_id（疑似旧订单占用已回收的 IB order id）")
        if db_result.get("pnl_mismatch_order_ids"):
            findings.append("存在订单级 realized_pnl 与 fill 聚合不一致")
    if account_position is not None and db_result.get("available"):
        net_fill_position = float(db_result.get("net_fill_position") or 0.0)
        if abs(account_position - net_fill_position) > 1e-6:
            findings.append(
                f"account 持仓与 fill 累计不一致（account={account_position}, fills={net_fill_position}）"
            )

    success = len(findings) == 0
    summary = "一致性检查通过" if success else f"发现 {len(findings)} 类问题"
    if findings:
        output.append(f"[result] {summary}")
        for item in findings:
            output.append(f"[finding] {item}")
    else:
        output.append("[result] 一致性检查通过，未发现异常")

    result = {
        "symbol": symbol,
        "orders_fetched": len(orders_snapshot),
        "account_position": account_position,
        "db": db_result,
        "findings": findings,
    }
    return success, summary, output, result


async def _run_orders_sync_reconcile(
    request: Request,
    params: Mapping[str, Any],
) -> tuple[bool, str, list[str], dict[str, Any]]:
    symbol = str(params.get("symbol") or "MES").strip().upper() or "MES"
    wait_seconds = max(0, min(30, _coerce_int(params.get("wait_seconds"), default=2)))
    output: list[str] = [f"[start] orders_sync_reconcile symbol={symbol}"]
    triggered_at = datetime.now(timezone.utc)
    sync_ok, sync_output, sync_payload = await _trigger_orders_sync(request)
    output.extend(sync_output)
    if wait_seconds > 0:
        output.append(f"[wait] sleep {wait_seconds}s before collecting sync impact")
        await asyncio.sleep(float(wait_seconds))
    sync_impact, sync_impact_logs = await _query_orders_sync_impact_db(
        symbol,
        triggered_at=triggered_at,
    )
    output.extend(sync_impact_logs)
    check_ok, check_summary, check_output, check_result = await _run_orders_consistency_check(
        request,
        params,
    )
    output.extend(check_output)

    findings = list(check_result.get("findings") or [])
    if sync_impact.get("available") and int(sync_impact.get("updated_orders") or 0) <= 0:
        findings.append("同步请求已触发，但未观察到新的订单/成交写入")

    success = bool(sync_ok and len(findings) == 0)
    summary = "订单同步与一致性检查通过" if success else f"订单同步与一致性检查失败: {check_summary}"
    return success, summary, output, {
        "symbol": symbol,
        "sync": sync_payload,
        "sync_impact": sync_impact,
        "check": check_result,
        "findings": findings,
    }


async def _run_toolbox_task(
    request: Request,
    tool_id: str,
    params: Mapping[str, Any],
) -> tuple[bool, str, list[str], dict[str, Any]]:
    if tool_id == "strategy_subscription_runtime_check":
        return await _run_strategy_subscription_runtime_check(request, params)

    if tool_id == "services_healthz_check":
        return await _run_services_healthz_check(request, params)

    if tool_id == "spec_strategy_signal_check":
        return await _run_spec_strategy_signal_check(request, params)

    if tool_id == "orders_sync_reconcile":
        return await _run_orders_sync_reconcile(request, params)

    if tool_id == "orders_sync_backfill":
        ok, output, payload = await _trigger_orders_sync(request)
        summary = "已触发订单同步回填" if ok else "触发订单同步回填失败"
        return ok, summary, output, {"sync": payload}

    if tool_id == "orders_consistency_check":
        return await _run_orders_consistency_check(request, params)

    if tool_id == "orders_repair_and_check":
        return await _run_orders_sync_reconcile(request, params)

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown toolbox tool: {tool_id}")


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

    def _aggregate() -> tuple[
        int,
        int,
        Counter[tuple[str, str]],
        Counter[tuple[str, str]],
    ]:
        strategy_route_counts: Counter[tuple[str, str]] = Counter()
        market_route_counts: Counter[tuple[str, str]] = Counter()
        strategy_total = 0
        market_total = 0
        for event in events:
            route = _coerce_route(event.params.get("route"))
            key = (event.service, route)
            if event.stage in {"strategy", "strategy_pipeline"}:
                strategy_total += 1
                strategy_route_counts[key] += 1
            elif event.stage in {"market_data", "market_data_pipeline"}:
                market_total += 1
                market_route_counts[key] += 1
        return strategy_total, market_total, strategy_route_counts, market_route_counts

    strategy_total, market_total, strategy_route_counts, market_route_counts = await asyncio.to_thread(
        _aggregate
    )
    ratio = round(strategy_total / market_total, 6) if market_total > 0 else None

    def _top_routes(counter: Counter[tuple[str, str]]) -> list[AuditStageRouteMetric]:
        return [
            AuditStageRouteMetric(service=service, route=route, total=int(total))
            for (service, route), total in counter.most_common(5)
        ]

    api_url = str(getattr(request.app.state, "audit_api_service_url", "") or "").strip().rstrip("/")
    api_timeout_seconds = getattr(request.app.state, "audit_api_timeout_seconds", 2.0)
    try:
        api_timeout = max(0.1, float(api_timeout_seconds))
    except (TypeError, ValueError):
        api_timeout = 2.0

    fanout: AuditSubscriptionFanout | None = None
    if api_url and (strategy_total > 0 or market_total > 0):
        try:
            payload = await asyncio.to_thread(_fetch_json, _build_strategy_fanout_url(api_url), api_timeout)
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
    from_time: datetime | None = Query(None, alias="from"),
    to_time: datetime | None = Query(None, alias="to"),
) -> AuditIssueListResponse:
    repository = _get_repository(request)
    items = await repository.list_issues(
        status=status_filter,
        severity=severity,
        stage=stage,
        from_time=from_time,
        to_time=to_time,
    )
    return AuditIssueListResponse(items=items, total=len(items))


@router.post("/audit/issues/{issue_id}/resolve", response_model=AuditIssueResolveResponse)
async def resolve_issue(issue_id: str, request: Request) -> AuditIssueResolveResponse:
    repository = _get_repository(request)
    try:
        issue = await repository.resolve_issue(issue_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found") from exc
    return AuditIssueResolveResponse(issue=issue)


@router.post("/audit/issues/resolve-all", response_model=AuditIssueBulkResolveResponse)
async def resolve_all_issues(
    request: Request,
    status_filter: str | None = Query("open", alias="status"),
    severity: str | None = Query(None),
    stage: str | None = Query(None),
) -> AuditIssueBulkResolveResponse:
    repository = _get_repository(request)
    items = await repository.resolve_all_issues(
        status=status_filter,
        severity=severity,
        stage=stage,
    )
    return AuditIssueBulkResolveResponse(items=items, total=len(items))


@router.get("/audit/events", response_model=AuditEventListResponse)
async def list_events(
    request: Request,
    from_time: datetime | None = Query(None, alias="from"),
    to_time: datetime | None = Query(None, alias="to"),
    strategy_id: str | None = Query(None),
    correlation_id: str | None = Query(None),
    stage: str | None = Query(None),
    event_name: str | None = Query(None),
    event_id: str | None = Query(None),
    upstream_event_id: str | None = Query(None),
    limit: int = Query(200, ge=1, le=2000),
) -> AuditEventListResponse:
    repository = _get_repository(request)
    items = await repository.list_events(
        from_time=from_time,
        to_time=to_time,
        strategy_id=strategy_id,
        correlation_id=correlation_id,
        stage=stage,
        event_name=event_name,
        event_id=event_id,
        upstream_event_id=upstream_event_id,
        limit=limit,
    )
    return AuditEventListResponse(items=items, total=len(items))


@router.post("/audit/ai/analyze", response_model=AuditAiReport)
async def analyze(payload: AuditAiAnalyzeRequest, request: Request) -> AuditAiReport:
    ai_service = _get_ai_service(request)
    try:
        return await ai_service.analyze(
            from_time=payload.from_time,
            to_time=payload.to_time,
            strategy_id=payload.strategy_id,
            prompt_id=payload.prompt_id,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/audit/ai/reports", response_model=AuditAiReportsResponse)
async def list_reports(request: Request) -> AuditAiReportsResponse:
    repository = _get_repository(request)
    items = await repository.list_reports()
    return AuditAiReportsResponse(items=items, total=len(items))


@router.delete("/audit/ai/reports/{report_id}", response_model=AuditAiReportDeleteResponse)
async def delete_report(report_id: str, request: Request) -> AuditAiReportDeleteResponse:
    repository = _get_repository(request)
    deleted = await repository.delete_report(report_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
    return AuditAiReportDeleteResponse(deleted=True)


@router.get("/audit/ai/templates", response_model=AuditAiPromptTemplateListResponse)
async def list_ai_templates(request: Request) -> AuditAiPromptTemplateListResponse:
    payload = await _call_llm_api(request, method="GET", path="/llm/templates")
    items = payload.get("templates")
    templates = []
    if isinstance(items, Sequence):
        for item in items:
            if not isinstance(item, Mapping) or item.get("module") != AUDIT_LLM_MODULE:
                continue
            mapped = _map_llm_template(item)
            if mapped is not None:
                templates.append(mapped)
    return AuditAiPromptTemplateListResponse(
        templates=templates,
        updated_at=str(payload.get("updated_at") or payload.get("updatedAt") or "") or None,
    )


@router.put("/audit/ai/templates", response_model=AuditAiPromptTemplateListResponse)
async def update_ai_templates(
    payload: AuditAiPromptTemplateUpdateRequest,
    request: Request,
) -> AuditAiPromptTemplateListResponse:
    existing_payload = await _call_llm_api(request, method="GET", path="/llm/templates")
    existing_items = existing_payload.get("templates")
    preserved: list[dict[str, Any]] = []
    if isinstance(existing_items, Sequence):
        for item in existing_items:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("module") or "") != AUDIT_LLM_MODULE:
                preserved.append(dict(item))
    now = datetime.now(timezone.utc).isoformat()
    audit_templates = [
        {
            "id": entry.id.strip(),
            "module": AUDIT_LLM_MODULE,
            "name": entry.name.strip(),
            "template": entry.template,
            "description": entry.description,
            "output_schema_hint": entry.output_schema_hint,
            "enabled": bool(entry.enabled),
            "updated_at": entry.updated_at or now,
        }
        for entry in payload.templates
    ]
    saved_payload = await _call_llm_api(
        request,
        method="PUT",
        path="/llm/templates",
        payload={"templates": [*preserved, *audit_templates]},
    )
    saved_items = saved_payload.get("templates")
    filtered: list[AuditAiPromptTemplate] = []
    if isinstance(saved_items, Sequence):
        for item in saved_items:
            if not isinstance(item, Mapping) or item.get("module") != AUDIT_LLM_MODULE:
                continue
            mapped = _map_llm_template(item)
            if mapped is not None:
                filtered.append(mapped)
    return AuditAiPromptTemplateListResponse(
        templates=filtered,
        updated_at=str(saved_payload.get("updated_at") or saved_payload.get("updatedAt") or "") or None,
    )


@router.get("/audit/ai/logs", response_model=AuditAiLogsResponse)
async def list_ai_logs(
    request: Request,
    limit: int = Query(30, ge=1, le=200),
    day: date | None = Query(None),
    template_id: str | None = Query(None),
) -> AuditAiLogsResponse:
    selected_day = day or datetime.now().astimezone().date()
    params: dict[str, Any] = {
        "limit": limit,
        "day": selected_day.isoformat(),
        "module": AUDIT_LLM_MODULE,
    }
    if template_id:
        params["template_id"] = template_id
    payload = await _call_llm_api(request, method="GET", path="/llm/logs", params=params)
    items = payload.get("items")
    entries: list[AuditAiLogEntry] = []
    if isinstance(items, Sequence):
        for item in items:
            if not isinstance(item, Mapping):
                continue
            mapped = _map_llm_log(item)
            if mapped is not None:
                entries.append(mapped)
    return AuditAiLogsResponse(
        items=entries,
        total=int(payload.get("total") or len(entries)),
        day=selected_day.isoformat(),
    )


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
            recent_forward_failures=(
                list(stats_payload.get("recent_forward_failures"))
                if isinstance(stats_payload.get("recent_forward_failures"), list)
                else []
            ),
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


@router.get("/audit/toolbox/tools", response_model=AuditToolListResponse)
async def list_toolbox_tools() -> AuditToolListResponse:
    return AuditToolListResponse(items=list(_AUDIT_TOOLBOX_DEFINITIONS), total=len(_AUDIT_TOOLBOX_DEFINITIONS))


@router.post("/audit/toolbox/run", response_model=AuditToolRunResponse)
async def run_toolbox_tool(payload: AuditToolRunRequest, request: Request) -> AuditToolRunResponse:
    started_at = datetime.now(timezone.utc)
    success, summary, output_lines, result = await _run_toolbox_task(
        request,
        payload.tool_id,
        payload.params,
    )
    finished_at = datetime.now(timezone.utc)
    return AuditToolRunResponse(
        tool_id=payload.tool_id,
        status="ok" if success else "failed",
        success=success,
        started_at=started_at,
        finished_at=finished_at,
        summary=summary,
        output_lines=output_lines[-400:],
        result=result,
    )


def _load_json_text(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    text = str(value).strip()
    if not text:
        return {}
    try:
        decoded = json.loads(text)
    except Exception:
        return {}
    return dict(decoded) if isinstance(decoded, Mapping) else {}


def _normalise_counterfactual_job(row: Mapping[str, Any]) -> AuditCounterfactualJobSummary:
    return AuditCounterfactualJobSummary(
        job_id=str(row.get("job_id") or ""),
        status=str(row.get("status") or "unknown"),
        scenario=str(row.get("scenario") or "default"),
        created_at=row.get("created_at"),
        started_at=row.get("started_at"),
        finished_at=row.get("finished_at"),
        requested_by=str(row.get("requested_by") or "") or None,
        rows_count=int(row.get("rows_count") or 0),
        error=str(row.get("error") or "") or None,
    )


def _build_counterfactual_result_rows(
    sim_rows: Sequence[Mapping[str, Any]],
    *,
    symbol_filter: str | None,
    strategy_filter: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    symbol_text = (symbol_filter or "").strip().upper()
    strategy_text = (strategy_filter or "").strip()
    items: list[dict[str, Any]] = []
    for row in sim_rows:
        trade_candidate = _load_json_text(row.get("trade_candidate_json"))
        summary = _load_json_text(row.get("summary_json"))
        recommendations = _load_json_text(row.get("recommendations_json"))
        fallback = recommendations.get("suggested_exec_plan", {})
        if not isinstance(fallback, Mapping):
            fallback = {}
        fallback_node = fallback.get("fallback", {})
        if not isinstance(fallback_node, Mapping):
            fallback_node = {}
        symbol = str(trade_candidate.get("symbol") or "-").strip().upper()
        strategy_id = str(trade_candidate.get("strategy_id") or "").strip()
        if symbol_text and symbol != symbol_text:
            continue
        if strategy_text and strategy_id != strategy_text:
            continue
        items.append(
            {
                "id": str(row.get("sim_run_id") or ""),
                "sim_run_id": str(row.get("sim_run_id") or ""),
                "decision_trace_id": str(row.get("decision_trace_id") or "-"),
                "symbol": symbol or "-",
                "strategy_id": strategy_id or "-",
                "delta_expected_pnl": summary.get("ev_pnl", summary.get("expected_value")),
                "delta_expected_slippage": summary.get("expected_slippage"),
                "delta_fill_prob": summary.get("fill_prob_30s", summary.get("fill_prob")),
                "delta_p_loss": summary.get("p_loss"),
                "market_fallback": str(fallback_node.get("order_type") or "").upper() == "MARKET",
                "created_at": row.get("created_at"),
            }
        )
        if len(items) >= limit:
            break
    return items


def _build_counterfactual_summary(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    def _avg(key: str) -> float | None:
        values: list[float] = []
        for row in items:
            value = row.get(key)
            if value is None:
                continue
            try:
                values.append(float(value))
            except (TypeError, ValueError):
                continue
        return (sum(values) / len(values)) if values else None

    return {
        "total": len(items),
        "avg_delta_expected_pnl": _avg("delta_expected_pnl"),
        "avg_delta_expected_slippage": _avg("delta_expected_slippage"),
        "avg_delta_fill_prob": _avg("delta_fill_prob"),
        "avg_delta_p_loss": _avg("delta_p_loss"),
        "market_fallback_ratio": (
            sum(1 for row in items if bool(row.get("market_fallback"))) / len(items)
            if items
            else None
        ),
    }


@router.post("/audit/counterfactual/jobs", response_model=AuditCounterfactualJobSummary)
async def create_counterfactual_job(
    payload: AuditCounterfactualJobCreateRequest,
    request: Request,
) -> AuditCounterfactualJobSummary:
    await _ensure_counterfactual_tables(request)
    now = _iso_utc_now()
    job_id = f"cfj_{uuid.uuid4().hex[:12]}"
    scenario = (payload.scenario or "default").strip() or "default"
    requested_by = request.headers.get("x-user-id") or request.headers.get("x-request-id")
    await _db_execute(
        request,
        """
        INSERT INTO audit_counterfactual_jobs (
            job_id, status, scenario, request_json, requested_by, created_at, started_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            "running",
            scenario,
            json.dumps(payload.model_dump(mode="json", by_alias=True), ensure_ascii=False),
            requested_by,
            now,
            now,
            now,
        ),
    )
    try:
        where_clauses: list[str] = []
        params: list[Any] = []
        if payload.from_time is not None:
            where_clauses.append("r.created_at >= ?")
            params.append(payload.from_time.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"))
        if payload.to_time is not None:
            where_clauses.append("r.created_at <= ?")
            params.append(payload.to_time.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"))
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        raw_rows = await _db_fetch_all(
            request,
            f"""
            SELECT
                r.sim_run_id,
                r.decision_trace_id,
                r.trade_candidate_json,
                r.created_at,
                s.summary_json,
                s.recommendations_json
            FROM sim_runs r
            LEFT JOIN sim_results s ON s.sim_run_id = r.sim_run_id
            {where_sql}
            ORDER BY r.created_at DESC, r.sim_run_id DESC
            LIMIT ?
            """,
            [*params, max(int(payload.limit or 200) * 3, 200)],
        )
        items = _build_counterfactual_result_rows(
            raw_rows,
            symbol_filter=payload.symbol,
            strategy_filter=payload.strategy_id,
            limit=payload.limit,
        )
        summary = _build_counterfactual_summary(items)
        result_payload = {
            "summary": summary,
            "items": items,
        }
        await _db_execute(
            request,
            """
            UPDATE audit_counterfactual_jobs
            SET status = ?, result_json = ?, rows_count = ?, error = NULL, finished_at = ?, updated_at = ?
            WHERE job_id = ?
            """,
            (
                "completed",
                json.dumps(result_payload, ensure_ascii=False, default=str),
                len(items),
                now,
                now,
                job_id,
            ),
        )
    except Exception as exc:
        error_text = str(exc)
        await _db_execute(
            request,
            """
            UPDATE audit_counterfactual_jobs
            SET status = ?, error = ?, finished_at = ?, updated_at = ?
            WHERE job_id = ?
            """,
            ("failed", error_text, now, now, job_id),
        )
    row = await _db_fetch_one(
        request,
        """
        SELECT job_id, status, scenario, created_at, started_at, finished_at, requested_by, rows_count, error
        FROM audit_counterfactual_jobs
        WHERE job_id = ?
        """,
        (job_id,),
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Counterfactual job not found after creation")
    return _normalise_counterfactual_job(row)


@router.get("/audit/counterfactual/jobs/{job_id}", response_model=AuditCounterfactualJobSummary)
async def get_counterfactual_job(job_id: str, request: Request) -> AuditCounterfactualJobSummary:
    await _ensure_counterfactual_tables(request)
    row = await _db_fetch_one(
        request,
        """
        SELECT job_id, status, scenario, created_at, started_at, finished_at, requested_by, rows_count, error
        FROM audit_counterfactual_jobs
        WHERE job_id = ?
        """,
        (job_id,),
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Counterfactual job not found")
    return _normalise_counterfactual_job(row)


@router.get("/audit/counterfactual/jobs/{job_id}/result", response_model=AuditCounterfactualJobResult)
async def get_counterfactual_job_result(job_id: str, request: Request) -> AuditCounterfactualJobResult:
    await _ensure_counterfactual_tables(request)
    row = await _db_fetch_one(
        request,
        """
        SELECT
            job_id, status, scenario, created_at, started_at, finished_at,
            requested_by, rows_count, error, result_json
        FROM audit_counterfactual_jobs
        WHERE job_id = ?
        """,
        (job_id,),
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Counterfactual job not found")
    payload = _load_json_text(row.get("result_json"))
    items = payload.get("items")
    summary = payload.get("summary")
    return AuditCounterfactualJobResult(
        job=_normalise_counterfactual_job(row),
        summary=dict(summary) if isinstance(summary, Mapping) else {},
        items=[dict(item) for item in items if isinstance(item, Mapping)] if isinstance(items, list) else [],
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
