"""FastAPI application factory for the OKX core backend."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Iterable, Sequence

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api.errors import register_exception_handlers
from .api.responses import configure_response_envelope
from .dependencies import AppDependencies
from .dependencies.auth import AuthenticationMiddleware, build_anonymous_identity
from .events import register_event_handlers
from .routes import router as core_router


def _ensure_local_package_paths() -> None:
    """Ensure local shared packages are importable when running from source."""

    package_root = Path(__file__).resolve().parents[2]
    shared_packages_root = package_root / "packages"

    for path in (package_root, shared_packages_root):
        str_path = str(path)
        if path.is_dir() and str_path not in sys.path:
            sys.path.append(str_path)

    return None


__all__ = ["create_app", "AppDependencies"]


LOGGER = logging.getLogger(__name__)


def _default_cors_allow_origins() -> Sequence[str]:
    return ("*",)


def _default_cors_allow_methods() -> Sequence[str]:
    return ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


def _default_cors_allow_headers() -> Sequence[str]:
    return ("*",)


def _configure_middleware(
    app: FastAPI, settings, dependencies: AppDependencies
) -> None:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(_default_cors_allow_origins()),
        allow_methods=list(_default_cors_allow_methods()),
        allow_headers=list(_default_cors_allow_headers()),
        allow_credentials=True,
    )

    anonymous_identity = None
    allow_anonymous = False
    try:
        allow_anonymous = bool(settings.auth.allow_anonymous)
    except Exception:
        allow_anonymous = False
    if allow_anonymous:
        try:
            anonymous_identity = build_anonymous_identity(
                settings.auth.anonymous_username,
                settings.auth.anonymous_roles,
            )
        except Exception:
            anonymous_identity = None

    app.add_middleware(
        AuthenticationMiddleware,
        authenticator=dependencies.authenticator,
        allow_anonymous=allow_anonymous,
        anonymous_identity=anonymous_identity,
    )



def _include_routes(app: FastAPI) -> None:
    app.include_router(core_router, prefix="/api")


def create_app(
    *,
    settings: object | None = None,
    dependencies: AppDependencies | None = None,
    middlewares: Iterable[type[object]] | None = None,
) -> FastAPI:
    """Application factory used by tests and ASGI servers."""

    _ensure_local_package_paths()
    try:  # pragma: no cover - optional package path when installed
        from algo_okx.config.settings import Settings  # type: ignore
    except ModuleNotFoundError:  # pragma: no cover - fallback for source tree
        from config.settings import Settings  # type: ignore
    from packages.auth import JWTAuthenticator
    from packages.security import RoleAuthorizer

    settings = settings or Settings()
    dependencies = dependencies or AppDependencies()

    if dependencies.authenticator is None:
        dependencies.authenticator = JWTAuthenticator(
            secret=settings.auth.jwt_secret
        )
    if dependencies.role_authorizer is None:
        dependencies.role_authorizer = RoleAuthorizer()

    app = FastAPI(title="Algo Trader OKX Core", version="0.1.0")
    app.state.settings = settings
    app.state.dependencies = dependencies

    configure_response_envelope(app)
    _configure_middleware(app, settings, dependencies)
    if middlewares:
        for middleware in middlewares:
            app.add_middleware(middleware)

    _include_routes(app)
    register_exception_handlers(app)
    register_event_handlers(app)

    LOGGER.debug("Application created with dependencies: %s", dependencies.as_dict())
    return app
