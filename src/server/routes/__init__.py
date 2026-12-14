"""Route registration helpers for the FastAPI application."""

from __future__ import annotations

from fastapi import FastAPI
from ..local_mcp_oauth import router as local_mcp_oauth_router
from ..local_automation import router as local_automation_router

from . import (
    account,
    ai,
    agent,
    copilot,
    broker_runtime,
    broker_accounts,
    audit,
    license,
    auth,
    cloud_issues,
    data,
    docs,
    health,
    indicators,
    market,
    notifications,
    orders,
    options,
    pnl_shares,
    portfolio,
    risk,
    screeners,
    strategy_spec,
    trade_logs,
    services,
    system,
    websocket,
)

__all__ = ["include_routes"]


def include_routes(app: FastAPI) -> None:
    """Attach all routers to the application instance."""

    app.include_router(health.router)
    app.include_router(ai.router)
    app.include_router(agent.router)
    app.include_router(copilot.router)
    app.include_router(local_mcp_oauth_router)
    app.include_router(local_automation_router)
    app.include_router(indicators.router)
    app.include_router(indicators.compat_router)
    app.include_router(system.router)
    app.include_router(auth.public_router)
    app.include_router(auth.router)
    app.include_router(auth.compat_public_router)
    app.include_router(auth.compat_router)
    app.include_router(license.router)
    app.include_router(license.compat_router)
    app.include_router(cloud_issues.router)
    app.include_router(cloud_issues.compat_router)
    app.include_router(docs.router)
    app.include_router(data.router)
    app.include_router(notifications.router)
    app.include_router(audit.router)
    app.include_router(audit.compat_router)
    app.include_router(orders.router)
    app.include_router(orders.compat_router)
    if options.options_enabled():
        app.include_router(options.router)
    app.include_router(pnl_shares.router)
    app.include_router(portfolio.router)
    app.include_router(risk.router)
    app.include_router(risk.compat_router)
    app.include_router(screeners.router)
    app.include_router(screeners.compat_router)
    app.include_router(strategy_spec.router)
    app.include_router(strategy_spec.compat_router)
    app.include_router(market.router)
    app.include_router(market.compat_router)
    app.include_router(services.router)
    app.include_router(websocket.router)
    app.include_router(account.router)
    app.include_router(account.compat_router)
    app.include_router(broker_runtime.router)
    app.include_router(broker_accounts.router)
    app.include_router(trade_logs.router)
    app.include_router(trade_logs.compat_router)

