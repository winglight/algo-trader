"""Middleware components used by the FastAPI backend."""

from __future__ import annotations

import asyncio
import logging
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

LOGGER = logging.getLogger(__name__)


class CredentialedWildcardCORSMiddleware(BaseHTTPMiddleware):
    """Enhance CORS handling for credentialed and preflight requests."""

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

        requested_method = request_headers.get("access-control-request-method")
        if self._allow_all_methods:
            allow_methods_value = requested_method.upper() if requested_method else "OPTIONS"
        else:
            allow_methods_value = ", ".join(self._allow_methods)

        response_headers.setdefault("Access-Control-Allow-Methods", allow_methods_value)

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

        if request.method == "OPTIONS":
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
        response: Response | None = None
        try:
            response = await call_next(request)
        except asyncio.CancelledError:
            disconnected = False
            try:
                disconnected = await request.is_disconnected()
            except BaseException:
                disconnected = False
            if disconnected:
                # Preserve cancellation semantics when client already disconnected.
                raise
            LOGGER.warning(
                "Request cancelled before response: method=%s path=%s request_id=%s",
                request.method,
                request.url.path,
                request_id,
            )
            response = Response(status_code=503)
        except KeyboardInterrupt:
            raise
        except SystemExit as exc:
            LOGGER.critical(
                "Request aborted by SystemExit: method=%s path=%s request_id=%s code=%s",
                request.method,
                request.url.path,
                request_id,
                getattr(exc, "code", None),
            )
            response = Response(status_code=503)
        except Exception:
            LOGGER.exception(
                "Unhandled request exception: method=%s path=%s request_id=%s",
                request.method,
                request.url.path,
                request_id,
            )
            response = Response(status_code=500)
        except BaseException as exc:
            LOGGER.critical(
                "Unhandled request base exception: method=%s path=%s request_id=%s type=%s",
                request.method,
                request.url.path,
                request_id,
                type(exc).__name__,
            )
            response = Response(status_code=500)
        finally:
            self._manager.reset(token)
        if response is None:
            response = Response(status_code=500)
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

        auth_header = request.headers.get("Authorization")
        token = parse_authorization_header(auth_header)
        token_source = "header" if token else None
        if not token:
            token = request.cookies.get("access_token")
            if token:
                token_source = "cookie"
        if token:
            try:
                payload = verify_token(token, self._secret)
            except TokenExpiredError:
                request.state.auth_error = "Token expired"
            except InvalidTokenError:  # pragma: no cover - defensive
                request.state.auth_error = "Invalid token"
            else:
                username = payload.get("sub")
                issued_at = payload.get("iat")
                expires_at = payload.get("exp")
                if not isinstance(username, str) or not username.strip():
                    request.state.auth_error = "Token subject missing"
                elif not isinstance(expires_at, int):
                    request.state.auth_error = "Token expiration missing"
                else:
                    request.state.user = AuthenticatedUser(
                        username=username,
                        roles=tuple(payload.get("roles", ()) or ()),
                        issued_at=datetime.fromtimestamp(
                            int(issued_at) if isinstance(issued_at, int) else 0,
                            tz=timezone.utc,
                        ),
                        expires_at=datetime.fromtimestamp(expires_at, tz=timezone.utc),
                    )
                    request.state.auth_error = None
        else:
            request.state.auth_error = "Not authenticated"

        response = await call_next(request)
        if response.status_code == 401:
            auth_error = getattr(request.state, "auth_error", None)
            if auth_error:
                response.headers.setdefault("X-Auth-Error", str(auth_error))
            response.headers.setdefault("X-Auth-Header-Present", "true" if auth_header else "false")
            response.headers.setdefault(
                "X-Auth-Bearer-Present", "true" if parse_authorization_header(auth_header) else "false"
            )
            response.headers.setdefault("X-Auth-Token-Source", token_source or "none")
            response.headers.setdefault("X-Auth-Server-Time", datetime.now(timezone.utc).isoformat())
        return response
