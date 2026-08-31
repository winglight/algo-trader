"""Route registration helpers for the FastAPI application."""

from __future__ import annotations

from fastapi import FastAPI

from . import (
    account,
    broker_runtime,
    broker_accounts,
    agents,
    audit,
    llm,
    license,
    ai_model_ops,
    auth,
    cloud_issues,
    config_center,
    data,
    docs,
    health,
    indicators,
    market,
    news,
    notifications,
    orders,
    pnl_shares,
    reports,
    risk,
    screeners,
    simulation,
    strategy_studio,
    strategy,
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
    app.include_router(indicators.router)
    app.include_router(system.router)
    app.include_router(auth.public_router)
    app.include_router(auth.router)
    app.include_router(auth.compat_public_router)
    app.include_router(auth.compat_router)
    app.include_router(license.router)
    app.include_router(license.compat_router)
    app.include_router(cloud_issues.router)
    app.include_router(cloud_issues.compat_router)
    app.include_router(config_center.router)
    app.include_router(config_center.compat_router)
    app.include_router(docs.router)
    app.include_router(data.router)
    app.include_router(notifications.router)
    app.include_router(agents.router)
    app.include_router(agents.compat_router)
    app.include_router(audit.router)
    app.include_router(audit.compat_router)
    app.include_router(llm.router)
    app.include_router(orders.router)
    app.include_router(orders.compat_router)
    app.include_router(pnl_shares.router)
    app.include_router(risk.router)
    app.include_router(risk.compat_router)
    app.include_router(screeners.router)
    app.include_router(screeners.compat_router)
    app.include_router(simulation.router)
    app.include_router(simulation.compat_router)
    app.include_router(strategy_studio.router)
    app.include_router(strategy_studio.compat_router)
    app.include_router(strategy_spec.router)
    app.include_router(strategy_spec.compat_router)
    app.include_router(strategy.router)
    app.include_router(strategy.compat_router)
    app.include_router(market.router)
    app.include_router(market.compat_router)
    app.include_router(services.router)
    app.include_router(websocket.router)
    app.include_router(account.router)
    app.include_router(account.compat_router)
    app.include_router(broker_runtime.router)
    app.include_router(broker_accounts.router)
    app.include_router(reports.router)
    app.include_router(ai_model_ops.router)
    app.include_router(ai_model_ops.compat_router)
    app.include_router(news.router)
    app.include_router(trade_logs.router)
    app.include_router(trade_logs.compat_router)
