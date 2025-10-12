"""Middleware components used by the FastAPI backend."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from importlib.util import find_spec
from typing import Sequence

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response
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

__all__ = [
    "RequestIdMiddleware",
    "AuthMiddleware",
    "CredentialedWildcardCORSMiddleware",
]


class CredentialedWildcardCORSMiddleware(BaseHTTPMiddleware):
    """Ensure wildcard CORS configurations work with credentialed requests."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allow_methods: Sequence[str],
        allow_headers: Sequence[str],
    ) -> None:
        super().__init__(app)
        normalized_methods = {method.upper() for method in allow_methods}
        self._allow_all_methods = "*" in normalized_methods
        self._allow_methods = tuple(
            sorted(method for method in normalized_methods if method != "*")
        )

        normalized_headers = {header.lower() for header in allow_headers}
        self._allow_all_headers = "*" in normalized_headers
        self._allow_headers = tuple(
            sorted(header for header in normalized_headers if header != "*")
        )

    @staticmethod
    def _set_basic_headers(headers, origin: str) -> None:
        headers.setdefault("Access-Control-Allow-Origin", origin)
        headers.setdefault("Access-Control-Allow-Credentials", "true")
        if hasattr(headers, "add_vary_header"):
            headers.add_vary_header("Origin")
        else:
            vary_headers = headers.get("Vary")
            if vary_headers:
                if "Origin" not in {item.strip() for item in vary_headers.split(",")}:
                    headers["Vary"] = f"{vary_headers}, Origin"
            else:
                headers["Vary"] = "Origin"

    def _set_preflight_headers(self, request_headers, response_headers, origin: str) -> None:
        self._set_basic_headers(response_headers, origin)

        if self._allow_all_methods:
            response_headers.setdefault(
                "Access-Control-Allow-Methods",
                request_headers.get("access-control-request-method", "GET").upper(),
            )
        else:
            response_headers.setdefault(
                "Access-Control-Allow-Methods",
                ", ".join(self._allow_methods),
            )

        requested_headers = request_headers.get("access-control-request-headers")
        if requested_headers:
            response_headers.setdefault(
                "Access-Control-Allow-Headers",
                requested_headers,
            )
        elif not self._allow_all_headers and self._allow_headers:
            response_headers.setdefault(
                "Access-Control-Allow-Headers",
                ", ".join(self._allow_headers),
            )

    async def dispatch(self, request, call_next):  # type: ignore[override]
        origin = request.headers.get("origin")
        if not origin:
            return await call_next(request)

        if (
            request.method == "OPTIONS"
            and "access-control-request-method" in request.headers
        ):
            response = Response(status_code=200)
            self._set_preflight_headers(request.headers, response.headers, origin)
            return response

        response = await call_next(request)
        self._set_basic_headers(response.headers, origin)
        return response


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
