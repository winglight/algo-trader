"""Event analysis helpers for audit service."""

from __future__ import annotations

from datetime import datetime
from typing import Iterable

from .schemas import AuditEvent, AuditIssue


_NON_ACTIONABLE_EVENT_NAMES = {
    "strategy.signal.waiting",
    "strategy.candle.payload_skipped",
    "strategy.candle.subscription_configured",
    "strategy.risk.mapping_missing",
    "strategy.risk.ready",
    "strategy.risk.loss_threshold_unset",
    "strategy.guardrail.config",
    "strategy.market_data.subscription_reused",
    "market_data.subscription.healthy",
    "market_data.subscription.stale",
}

_NON_ACTIONABLE_WARNING_MESSAGES = (
    "waiting for higher timeframe trend confirmation",
    "skipped bar payload after validation",
    "unified candle subscription configured",
    "debug_lifespan:",
)

_NON_ACTIONABLE_MESSAGE_FRAGMENTS = (
    "order queue suppressed during history replay",
    "skipping base exit due to stale position state",
    "historical backfill chunk",
    "historical backoff active",
    "market data request error for get /market/historical",
    "timed out seeding strategy market data subscriptions",
    "error sending analytics",
    "failed to send analytics",
    "projected position",
    "failed to subscribe to account service updates; positions may be stale",
    "account service is not ready",
    "strategy.client.rebuild",
    "strategy.client.init.rebuild_new",
    "strategy.client.retry",
)

_TRANSIENT_HTTP_STATUS_CODES = {502, 503, 504}
_TRANSIENT_FAILURE_CATEGORIES = {
    "dependency_not_ready_or_unavailable",
    "dependency_timeout",
    "service_not_ready",
    "upstream_timeout",
    "upstream_unavailable",
    "subscription_reensure_failed",
}
_NON_ACTIONABLE_HTTP_ROUTES = {
    ("GET", "/market/kline", 503),
    ("GET", "/risk/exit/templates", 503),
    ("GET", "/llm/templates", 503),
}
_BROWSER_USER_AGENT_TOKENS = (
    "mozilla/",
    "applewebkit/",
    "chrome/",
    "safari/",
    "firefox/",
    "edg/",
)


def detect_issues(events: Iterable[AuditEvent]) -> list[AuditIssue]:
    issues: list[AuditIssue] = []
    for event in events:
        if event.level.lower() not in {"error", "warn"}:
            continue
        if not _is_actionable_issue(event):
            continue
        severity = "high" if event.level.lower() == "error" else "medium"
        title = f"{event.service}::{event.event_name}"
        route = str(event.params.get("route") or "").strip() if isinstance(event.params, dict) else ""
        request_id = None
        caller_service = None
        if isinstance(event.params, dict):
            candidate = event.params.get("request_id")
            if isinstance(candidate, str) and candidate.strip() and candidate.strip() != "-":
                request_id = candidate.strip()
            caller = event.params.get("caller_service")
            if isinstance(caller, str) and caller.strip():
                caller_service = caller.strip()
        category, recommendation, fix_steps = _classify_issue(event)
        params_payload = _sanitize_params(event.params)
        signature = f"{event.stage}|{event.service}|{event.event_name}|{route or '-'}"
        issue = AuditIssue(
            id=f"issue:{event.event_id}",
            detected_at=event.event_time,
            stage=event.stage,
            severity=severity,
            title=title,
            status="open",
            event_id=event.event_id,
            details={
                "service": event.service,
                "level": event.level,
                "event_name": event.event_name,
                "signature": signature,
                "strategy_id": event.strategy_id,
                "symbols": list(event.symbols or []),
                "correlation_id": event.correlation_id,
                "request_id": request_id,
                "upstream_event_id": event.upstream_event_id,
                "caller_service": caller_service,
                "category": category,
                "params": params_payload,
                "recommendation": recommendation,
                "fix_steps": fix_steps,
            },
        )
        issues.append(issue)
    return issues


def _is_actionable_issue(event: AuditEvent) -> bool:
    name = (event.event_name or "").strip().lower()
    if name in _NON_ACTIONABLE_EVENT_NAMES:
        return False
    params = event.params if isinstance(event.params, dict) else {}
    telemetry_details = params.get("telemetry_details")
    telemetry_payload = telemetry_details if isinstance(telemetry_details, dict) else {}
    message = str(params.get("message") or "").strip().lower()
    cause_code = str(
        params.get("cause_code")
        or telemetry_payload.get("cause_code")
        or ""
    ).strip().lower()
    refresh_reason = str(
        params.get("refresh_reason")
        or telemetry_payload.get("refresh_reason")
        or ""
    ).strip().lower()
    coordinator_refresh_succeeded = bool(
        params.get("coordinator_refresh_succeeded")
        or telemetry_payload.get("coordinator_refresh_succeeded")
    )
    if (
        cause_code == "strategy/dom_refresh_rejected"
        and (coordinator_refresh_succeeded or refresh_reason == "awaiting first dom snapshot")
    ):
        return False
    if any(fragment in message for fragment in _NON_ACTIONABLE_MESSAGE_FRAGMENTS):
        return False
    block_message = str(params.get("block_message") or "").strip().lower()
    if block_message and any(fragment in block_message for fragment in _NON_ACTIONABLE_MESSAGE_FRAGMENTS):
        return False
    if message.startswith("debug_"):
        return False
    if "refreshing orders endpoint" in message or "orders endpoint refreshed" in message:
        return False
    if "http.request" in name:
        route = str(params.get("route") or "").strip().lower()
        method = str(params.get("method") or "").strip().upper()
        status_code = int(params.get("status_code") or 0)
        failure_category = str(params.get("failure_category") or "").strip().lower()
        error_detail = str(params.get("error_detail") or "").strip().lower()
        if (event.service == "account"
                and params.get("caller_service") in ("options", "orders", "risk")
                and route.startswith("/internal/options/v1/accounts/")
                and ((method == "POST" and route.endswith("/snapshots"))
                     or (method == "GET" and route.endswith("/positions")))):
            if status_code >= 500:
                return True
            if (status_code == 409 and params.get("error_code") == "ACCOUNT_SNAPSHOT_NOT_OBSERVED"
                    and (method == "GET" or params.get("snapshot_refresh") is False)):
                return False
        if status_code == 401:
            return False
        if _is_frontend_page_503(params):
            return False
        if (method, route, status_code) in _NON_ACTIONABLE_HTTP_ROUTES:
            return False
        if (
            status_code == 400
            and method == "POST"
            and route == "/orders"
            and "risk_global_halt" in error_detail
        ):
            return False
        if (
            status_code in _TRANSIENT_HTTP_STATUS_CODES
            and (
                failure_category in _TRANSIENT_FAILURE_CATEGORIES
                or "not ready" in error_detail
                or "timeout" in error_detail
                or "subscription_reensure_failed" in error_detail
            )
        ):
            return False
    if event.level.lower() == "warn" and any(token in message for token in _NON_ACTIONABLE_WARNING_MESSAGES):
        return False
    return True


def _is_frontend_page_503(params: dict) -> bool:
    status_code = int(params.get("status_code") or 0)
    if status_code != 503:
        return False
    request_id = str(params.get("request_id") or "").strip()
    correlation_id = str(params.get("correlation_id") or "").strip()
    caller_service = str(params.get("caller_service") or "").strip()
    user_agent = str(params.get("user_agent") or "").strip().lower()
    browser_user_agent = any(token in user_agent for token in _BROWSER_USER_AGENT_TOKENS)
    if caller_service:
        return False
    if browser_user_agent:
        return True
    return not request_id and not correlation_id


def _classify_issue(event: AuditEvent) -> tuple[str, str, list[str]]:
    name = (event.event_name or "").lower()
    stage = (event.stage or "").lower()
    params = event.params if isinstance(event.params, dict) else {}
    if "http.request" in name:
        status_code = params.get("status_code")
        route = params.get("route")
        method = params.get("method")
        failure_category = params.get("failure_category")
        category = "http_request_failure"
        recommendation = (
            f"接口调用异常：{method or 'UNKNOWN'} {route or '(unknown)'} status={status_code or '-'}。"
            "调用方应统一先检查 readiness，再按退避策略重试。"
        )
        return category, recommendation, [
            "确认下游服务健康状态与启动时序（healthz、依赖 DB/Redis）。",
            "统一使用服务客户端的 readiness + 重试封装，避免各处自行实现。",
            f"若 failure_category={failure_category or 'unknown'}，按该类别执行专项排查。",
        ]
    if name == "log.warning":
        message = str(params.get("message") or "").strip().lower()
        if "strategy.client.retry" in message or "strategy.client.unavailable" in message:
            return (
                "service_connectivity",
                "服务间通信不稳定，建议优先排查目标服务可用性与重试风暴。",
                [
                    "检查目标服务健康状态与启动顺序，确认 DNS/服务名可解析。",
                    "核对重试次数和退避时间，避免短周期高频重试。",
                    "确认网络与容器组连通性，必要时增加熔断与降级策略。",
                ],
            )
    if "subscription" in name or stage == "market_data_pipeline":
        return (
            "market_data_pipeline",
            "行情订阅/刷新链路异常，需确认订阅是否建立、推流是否新鲜、以及 recovery 是否成功。",
            [
                "核对 market_data 服务与 IB 连接状态，确认订阅 start/stop 响应。",
                "检查 stale_streams 与 inactivity_threshold，确认是否存在推流中断。",
                "结合上游事件链路定位是订阅失败、刷新超时还是策略未注册导致。",
            ],
        )
    if "order" in name or stage == "order_pipeline":
        return (
            "order_pipeline",
            "订单链路异常，需确认从创建到成交的状态推进是否中断。",
            [
                "检查订单参数（symbol/side/qty/price）与风控结果是否一致。",
                "核对 broker 回执状态：submitted/accepted/filled/rejected。",
                "若拒单，按 rejection reason 分类修复策略参数或交易时段配置。",
            ],
        )
    if "risk" in name or stage == "risk_pipeline":
        return (
            "risk_pipeline",
            "风控链路异常，建议先确认规则命中条件和阈值配置是否符合策略预期。",
            [
                "检查 risk rule 与策略参数映射是否缺失或过期。",
                "核对 projected_position、max_position、add_on_guard 等关键阈值。",
                "确认风控服务响应时延与可用性，避免误判为策略异常。",
            ],
        )
    if "log.error" in name:
        return (
            "service_error",
            "服务内部错误日志，建议优先定位异常堆栈并验证依赖可用性。",
            [
                "查看异常堆栈首个业务文件位置，确认触发参数。",
                "核对外部依赖（DB/Redis/HTTP 服务）连通性与超时。",
                "修复后回放最近 30 分钟同类请求验证是否复发。",
            ],
        )
    return (
        "generic",
        "需结合事件参数与上下游链路判断是否真实异常。",
        [
            "先确认该事件是否在预期流程内（启动期/恢复期常见）。",
            "若非预期，按 stage 排查上游输入与下游执行结果。",
            "修复后观察同签名事件在 30 分钟窗口内是否下降。",
        ],
    )


def format_ai_summary(
    *,
    from_time: datetime | None,
    to_time: datetime | None,
    strategy_id: str | None,
    total_events: int,
    total_errors: int,
    open_issues: int,
) -> tuple[str, list[str]]:
    parts = [
        f"events={total_events}",
        f"errors={total_errors}",
        f"open_issues={open_issues}",
    ]
    if strategy_id:
        parts.append(f"strategy={strategy_id}")
    if from_time:
        parts.append(f"from={from_time.isoformat()}")
    if to_time:
        parts.append(f"to={to_time.isoformat()}")

    summary = "Audit analysis: " + ", ".join(parts)
    suggestions = [
        "Prioritize high-severity order/risk errors with repeated correlation_id.",
        "Review market_data->strategy conversion for missing-stream spikes.",
        "Track post-fix error-rate trend over 24h windows.",
    ]
    return summary, suggestions


def _sanitize_params(params: dict | None) -> dict:
    if not isinstance(params, dict):
        return {}
    sanitized: dict = {}
    for key, value in params.items():
        if isinstance(value, str):
            sanitized[key] = _compact_error_text(value)
            continue
        if key in {"exception", "error_detail", "error"}:
            sanitized[key] = _compact_error_text(str(value))
            continue
        sanitized[key] = value
    return sanitized


def _compact_error_text(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    traceback_index = lowered.find("traceback")
    if traceback_index >= 0:
        prefix = cleaned[:traceback_index].strip()
        if prefix:
            cleaned = prefix
        else:
            lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
            cleaned = lines[0] if lines else cleaned
    if len(cleaned) > 400:
        return cleaned[:397].rstrip() + "..."
    return cleaned
