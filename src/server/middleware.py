"""Middleware components used by the FastAPI backend."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from importlib.util import find_spec
from typing import Sequence

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

if find_spec("app_logging") is not None:
    from app_logging.context import ContextRequestIdManager
else:  # pragma: no cover - fallback when executed as part of the src package
    from src.app_logging.context import ContextRequestIdManager
from .security import (
    AuthenticatedUser,
    InvalidTokenError,
    TokenExpiredError,
    parse_authorization_header,
    verify_token,
)

__all__ = ["RequestIdMiddleware", "AuthMiddleware"]


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Bind a request identifier to the logging context for each request."""

    def __init__(self, app: ASGIApp, header_name: str = "X-Request-ID") -> None:
        super().__init__(app)
        self._header_name = header_name
        self._manager = ContextRequestIdManager()

    async def dispatch(self, request, call_next):  # type: ignore[override]
        header_value = request.headers.get(self._header_name)
        request_id = header_value or uuid.uuid4().hex
        token = self._manager.set_request_id(request_id)
        request.state.request_id = request_id
        try:
            response = await call_next(request)
        finally:
            self._manager.reset(token)
        response.headers.setdefault(self._header_name, request_id)
        return response


class AuthMiddleware(BaseHTTPMiddleware):
    """Parse bearer tokens and populate the request state."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        secret: str,
        exempt_paths: Sequence[str] | None = None,
    ) -> None:
        super().__init__(app)
        self._secret = secret
        self._exempt_paths = tuple(exempt_paths or ())

    async def dispatch(self, request, call_next):  # type: ignore[override]
        if request.url.path in self._exempt_paths:
            return await call_next(request)

        token = parse_authorization_header(request.headers.get("Authorization"))
        if token:
            try:
                payload = verify_token(token, self._secret)
            except TokenExpiredError:
                request.state.auth_error = "Token expired"
            except InvalidTokenError:  # pragma: no cover - defensive
                request.state.auth_error = "Invalid token"
            else:
                username = payload.get("sub")
                if isinstance(username, str):
                    issued_at = payload.get("iat")
                    expires_at = payload.get("exp")
                    if isinstance(expires_at, int):
                        request.state.user = AuthenticatedUser(
                            username=username,
                            roles=tuple(payload.get("roles", ()) or ()),
                            issued_at=datetime.fromtimestamp(
                                int(issued_at) if isinstance(issued_at, int) else 0,
                                tz=timezone.utc,
                            ),
                            expires_at=datetime.fromtimestamp(expires_at, tz=timezone.utc),
                        )

        response = await call_next(request)
        return response
