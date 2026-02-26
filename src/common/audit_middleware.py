"""HTTP request middleware that emits audit events to watchdog collector."""

from __future__ import annotations

import time
from typing import Any

from fastapi import FastAPI, Request

from .audit import AuditEventReporter

__all__ = ["install_audit_http_middleware"]


def _derive_stage(path: str) -> str:
    token = path.lower()
    if token.startswith("/orders"):
        return "order"
    if token.startswith("/risk"):
        return "risk"
    if token.startswith("/market"):
        return "market_data"
    if token.startswith("/strateg"):
        return "strategy"
    if token.startswith("/news"):
        return "news"
    if token.startswith("/account") or token.startswith("/positions"):
        return "performance"
    return "infra"


def install_audit_http_middleware(
    app: FastAPI,
    *,
    service: str,
    reporter: AuditEventReporter | None,
) -> None:
    if reporter is None or not reporter.enabled:
        return

    @app.middleware("http")
    async def _audit_http_requests(request: Request, call_next):  # type: ignore[no-redef]
        start = time.perf_counter()
        correlation_id = request.headers.get("x-request-id") or request.headers.get("x-correlation-id")
        stage = _derive_stage(request.url.path)
        method = request.method.upper()
        route = request.url.path

        try:
            response = await call_next(request)
        except Exception as exc:
            latency_ms = (time.perf_counter() - start) * 1000.0
            reporter.emit_nowait(
                event_name="http.request.failed",
                stage=stage,
                level="error",
                correlation_id=correlation_id,
                params={
                    "method": method,
                    "route": route,
                    "status_code": 500,
                    "latency_ms": round(latency_ms, 3),
                    "error": str(exc),
                },
            )
            raise

        latency_ms = (time.perf_counter() - start) * 1000.0
        status_code = int(getattr(response, "status_code", 0) or 0)
        level = "error" if status_code >= 500 else "warn" if status_code >= 400 else "info"
        reporter.emit_nowait(
            event_name="http.request.completed",
            stage=stage,
            level=level,
            correlation_id=correlation_id,
            params={
                "method": method,
                "route": route,
                "status_code": status_code,
                "latency_ms": round(latency_ms, 3),
            },
        )
        return response
