"""FastAPI application factory for the OKX core backend."""

from __future__ import annotations

import logging
from typing import Iterable, Sequence

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# ``algo-okx`` is stored with a hyphenated directory name to align with the
# project specification.  The import below gracefully falls back to the local
# source layout so the package works without installation.
try:  # pragma: no cover - optional package path when installed
    from algo_okx.config.settings import Settings  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - fallback for source tree
    import sys
    from pathlib import Path

    _PACKAGE_ROOT = Path(__file__).resolve().parents[2]
    if str(_PACKAGE_ROOT) not in sys.path:
        sys.path.append(str(_PACKAGE_ROOT))

    _SHARED_PACKAGES_ROOT = _PACKAGE_ROOT / "packages"
    if _SHARED_PACKAGES_ROOT.is_dir() and str(_SHARED_PACKAGES_ROOT) not in sys.path:
        sys.path.append(str(_SHARED_PACKAGES_ROOT))
    from config.settings import Settings  # type: ignore

from .dependencies import AppDependencies
from .events import register_event_handlers
from .routes import router as core_router

__all__ = ["create_app", "AppDependencies"]


LOGGER = logging.getLogger(__name__)


def _default_cors_allow_origins() -> Sequence[str]:
    return ("*",)


def _default_cors_allow_methods() -> Sequence[str]:
    return ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


def _default_cors_allow_headers() -> Sequence[str]:
    return ("*",)


def _configure_middleware(app: FastAPI) -> None:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(_default_cors_allow_origins()),
        allow_methods=list(_default_cors_allow_methods()),
        allow_headers=list(_default_cors_allow_headers()),
        allow_credentials=True,
    )


def _include_routes(app: FastAPI) -> None:
    app.include_router(core_router, prefix="/api")


def create_app(
    *,
    settings: Settings | None = None,
    dependencies: AppDependencies | None = None,
    middlewares: Iterable[type[object]] | None = None,
) -> FastAPI:
    """Application factory used by tests and ASGI servers."""

    settings = settings or Settings()
    dependencies = dependencies or AppDependencies()

    app = FastAPI(title="Algo Trader OKX Core", version="0.1.0")
    app.state.settings = settings
    app.state.dependencies = dependencies

    _configure_middleware(app)
    if middlewares:
        for middleware in middlewares:
            app.add_middleware(middleware)

    _include_routes(app)
    register_event_handlers(app)

    LOGGER.debug("Application created with dependencies: %s", dependencies.as_dict())
    return app
