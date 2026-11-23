"""Router registration for the Orders service."""


from fastapi import FastAPI

from .orders import router as orders_router
from .system import router as system_router
from .trade_logs import router as trade_logs_router
from .options_leases import router as options_leases_router
from .options_events import router as options_events_router
from .options_ownership import router as options_ownership_router
from .options_lifecycle import router as options_lifecycle_router
from .options_fees import router as options_fees_router
from .options_protection import router as options_protection_router
from .options_groups import router as options_groups_router
from .exposure_dispatch import router as exposure_dispatch_router
from .copilot_conditional import router as copilot_conditional_router

__all__ = ["include_routes"]


def include_routes(app: FastAPI) -> None:
    """Attach all routers to the provided FastAPI application."""

    # Static protection routes precede future dynamic option group IDs.
    app.include_router(options_leases_router)
    app.include_router(options_events_router)
    app.include_router(options_ownership_router)
    app.include_router(options_lifecycle_router)
    app.include_router(options_fees_router)
    app.include_router(options_protection_router)
    app.include_router(options_groups_router)
    app.include_router(exposure_dispatch_router)
    app.include_router(copilot_conditional_router)
    app.include_router(orders_router)
    app.include_router(system_router)
    app.include_router(trade_logs_router)
