"""Middleware components used by the FastAPI backend."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
import os
from typing import Mapping, Sequence

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp
from ati_shared_sdk.common.request_id_middleware import RequestIdMiddleware

from .browser_sessions import AUTH_CACHE_HEADERS, SessionUnavailable, browser_eula_accepted, verify_trading_access

from .license import load_request_license_snapshot, subscription_upgrade_detail
from .security import (
    AuthenticatedUser,
    InvalidTokenError,
    TokenExpiredError,
    parse_authorization_header,
)

__all__ = [
    "RequestIdMiddleware",
    "AuthMiddleware",
    "CredentialedWildcardCORSMiddleware",
    "DemoModeMiddleware",
    "LocalFeatureEntitlementMiddleware",
    "MembershipAccessMiddleware",
]

LOGGER = logging.getLogger(__name__)


DEMO_MODE_BLOCKED_DETAIL = "Demo mode is read-only. This operation is disabled."


def _is_demo_mode_enabled() -> bool:
    return os.environ.get("APP_ENV", "").strip().lower() == "demo"


def _normalize_request_path(path: str) -> str:
    normalized = path or "/"
    if len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized.rstrip("/")
    if normalized == "/api":
        return "/"
    if normalized.startswith("/api/"):
        return normalized[4:] or "/"
    return normalized


def _starts_with_any(path: str, prefixes: Sequence[str]) -> bool:
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes)


async def _call_next_allowing_client_disconnect(request, call_next):
    """Handle Starlette's sentinel only when the HTTP client really disconnected."""

    try:
        return await call_next(request)
    except RuntimeError as exc:
        if str(exc) != "No response returned.":
            raise
        try:
            disconnected = await request.is_disconnected()
        except BaseException:
            disconnected = False
        if not disconnected:
            raise
        LOGGER.debug(
            "Client disconnected before response: method=%s path=%s",
            request.method,
            request.url.path,
        )
        return Response(status_code=499)


class DemoModeMiddleware(BaseHTTPMiddleware):
    """Block user-triggered write operations when APP_ENV=demo."""

    _safe_methods = frozenset({"GET", "HEAD", "OPTIONS"})
    _write_block_prefixes = (
        "/admin",
        "/account",
        "/audit",
        "/config",
        "/data",
        "/indicators",
        "/license/cloud",
        "/license/onboarding",
        "/license/unbind",
        "/market",
        "/notifications",
        "/orders",
        "/risk",
        "/services",
        "/spec",
        "/specs",
        "/system/runtime",
        "/trade_logs",
    )
    _write_block_exact_paths = (
        "/app/subscription/change-billing-interval",
        "/app/subscription/checkout",
        "/app/subscription/trial/request",
        "/license/activate",
        "/license/eula/accept",
        "/license/renew",
        "/license/waiting-list",
        "/orders/cancel_all",
        "/orders/sync",
    )
    _write_block_contains = (
        "/delete",
        "/llm/",
        "/manual-llm-evaluation",
    )

    async def dispatch(self, request, call_next):  # type: ignore[override]
        if not _is_demo_mode_enabled():
            return await call_next(request)

        method = request.method.upper()
        if method in self._safe_methods:
            return await call_next(request)

        path = _normalize_request_path(request.url.path)
        should_block = (
            method == "DELETE"
            or path in self._write_block_exact_paths
            or _starts_with_any(path, self._write_block_prefixes)
            or any(token in path for token in self._write_block_contains)
        )
        if not should_block:
            return await call_next(request)

        return JSONResponse(
            status_code=403,
            content={
                "detail": DEMO_MODE_BLOCKED_DETAIL,
                "code": "demo_mode_read_only",
            },
        )


class MembershipAccessMiddleware(BaseHTTPMiddleware):
    """Apply one local membership gate to every business API request."""

    _recovery_prefixes = (
        "/auth",
        "/license",
        "/app/subscription",
        "/admin/license",
        "/admin/plans",
        "/admin/stripe",
        "/admin/waiting-list",
        "/docs",
        "/redoc",
    )
    _recovery_paths = frozenset({
        "/",
        "/healthz",
        "/login",
        "/logout",
        "/openapi.json",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/options-api/v1/mcp",
        "/.well-known/oauth-authorization-server",
    })

    @classmethod
    def _is_recovery_request(cls, path: str, method: str) -> bool:
        if method.upper() in {"HEAD", "OPTIONS"}:
            return True
        if path in cls._recovery_paths:
            return True
        return _starts_with_any(path, cls._recovery_prefixes)

    async def dispatch(self, request, call_next):  # type: ignore[override]
        path = _normalize_request_path(request.url.path)
        if self._is_recovery_request(path, request.method):
            return await call_next(request)

        manager = getattr(request.app.state, "license_manager", None)
        if manager is None or not callable(getattr(manager, "snapshot", None)):
            return await call_next(request)
        snapshot = await load_request_license_snapshot(request, manager)
        if not bool(snapshot.get("activation_required")):
            return await call_next(request)

        onboarding_reason = str(snapshot.get("onboarding_reason") or "")
        cloud_authorization = snapshot.get("cloud_authorization")
        cloud_authorization_payload = (
            cloud_authorization if isinstance(cloud_authorization, Mapping) else {}
        )
        has_cloud_binding = bool(
            snapshot.get("environment_id")
            or isinstance(snapshot.get("runtime_lease"), Mapping)
            or cloud_authorization_payload.get("enabled")
            or cloud_authorization_payload.get("environment_id")
        )
        error_code = (
            "cloud_membership_expired"
            if has_cloud_binding
            else "cloud_binding_required"
        )
        message = (
            "This local environment must be bound to a Cloud account before membership validity can be checked."
            if error_code == "cloud_binding_required"
            else "The Cloud membership bound to this local environment has expired or is invalid."
        )
        detail = {
            "code": error_code,
            "message": message,
            "onboardingReason": onboarding_reason or None,
        }
        return JSONResponse(
            status_code=403,
            content={"detail": detail, "code": error_code},
        )


class LocalFeatureEntitlementMiddleware(BaseHTTPMiddleware):
    """Enforce local feature-page entitlements on their backing APIs."""

    _feature_by_prefix = (
        ("/risk/exit", "local_trading.exit_rules.enabled", "Exit Engine"),
        ("/system/logs", "local_trading.logs.enabled", "Logs"),
        ("/spec/runtime/reports", "local_trading.reports.enabled", "Strategy reports"),
        ("/spec/runtime/evaluation/reports", "local_trading.reports.enabled", "Strategy reports"),
        ("/spec/runtime/evaluation/settings", "local_trading.reports.enabled", "Strategy reports"),
        ("/spec/runtime/report-catalog", "local_trading.reports.enabled", "Strategy reports"),
        ("/specs/runtime/reports", "local_trading.reports.enabled", "Strategy reports"),
        ("/specs/runtime/evaluation/reports", "local_trading.reports.enabled", "Strategy reports"),
        ("/specs/runtime/evaluation/settings", "local_trading.reports.enabled", "Strategy reports"),
        ("/specs/runtime/report-catalog", "local_trading.reports.enabled", "Strategy reports"),
        ("/spec", "local_trading.spec_runtime.enabled", "SPEC Runtime"),
        ("/specs", "local_trading.spec_runtime.enabled", "SPEC Runtime"),
    )

    async def dispatch(self, request, call_next):  # type: ignore[override]
        if request.method.upper() in {"HEAD", "OPTIONS"}:
            return await call_next(request)
        path = _normalize_request_path(request.url.path)
        required = next(
            (
                (entitlement, label)
                for prefix, entitlement, label in self._feature_by_prefix
                if path == prefix or path.startswith(f"{prefix}/")
            ),
            None,
        )
        if required is None:
            return await call_next(request)
        manager = getattr(request.app.state, "license_manager", None)
        if manager is None or not callable(getattr(manager, "snapshot", None)):
            return await call_next(request)
        snapshot = await load_request_license_snapshot(request, manager)
        lease = snapshot.get("runtime_lease")
        if isinstance(lease, dict) and (
            lease.get("is_admin") is True
            or (lease.get("user_id") == "user_admin" and lease.get("tenant_id") == "tenant_admin")
        ):
            return await call_next(request)
        entitlements = lease.get("entitlements") if isinstance(lease, dict) else None
        entitlement, label = required
        if isinstance(entitlements, dict) and entitlements.get(entitlement) is True:
            return await call_next(request)
        return JSONResponse(
            status_code=403,
            content={
                "detail": subscription_upgrade_detail(
                    feature=label,
                    entitlement=entitlement,
                )
            },
        )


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
            return await _call_next_allowing_client_disconnect(request, call_next)

        if request.method == "OPTIONS":
            response = Response(status_code=200)
            self._set_preflight_headers(request.headers, response.headers, origin)
            return response

        response = await _call_next_allowing_client_disconnect(request, call_next)
        self._set_basic_headers(response.headers, origin)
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
        auth_response = (_normalize_request_path(request.url.path) == "/login"
                         or _starts_with_any(_normalize_request_path(request.url.path), ("/auth",)))
        if getattr(request.state, 'local_mcp_oauth', None) is not None:
            # Dedicated MCP middleware has already checked resource, scope,
            # current identity and native policy. Never fall back to legacy JWT.
            return await _call_next_allowing_client_disconnect(request, call_next)
        if request.url.path in self._exempt_paths:
            response = await _call_next_allowing_client_disconnect(request, call_next)
            if auth_response:
                response.headers.update(AUTH_CACHE_HEADERS)
            return response

        auth_header = request.headers.get("Authorization")
        token = parse_authorization_header(auth_header)
        token_source = "header" if token else None
        token_verified = False
        user_present = False
        auth_error_value: str | None = None
        if not token:
            token = request.cookies.get("access_token")
            if token:
                token_source = "cookie"
        if token:
            try:
                payload = await asyncio.to_thread(verify_trading_access, request.app, token, self._secret)
                if payload.get("sid"):
                    if token_source != "header":
                        raise InvalidTokenError("Browser access requires bearer header")
                    request.state.browser_session_id = payload["sid"]
                    request.state.browser_access_claims = payload
            except SessionUnavailable:
                return JSONResponse(status_code=503, content={"detail": {"code": "auth_unavailable"}},
                                    headers={"Cache-Control": "no-store"})
            except TokenExpiredError:
                auth_error_value = "Token expired"
            except InvalidTokenError:  # pragma: no cover - defensive
                auth_error_value = "Invalid token"
            else:
                token_verified = True
                username = payload.get("sub")
                issued_at = payload.get("iat")
                expires_at = payload.get("exp")
                if not isinstance(username, str) or not username.strip():
                    auth_error_value = "Token subject missing"
                elif not isinstance(expires_at, int):
                    auth_error_value = "Token expiration missing"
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
                    user_present = True
                    auth_error_value = None
        else:
            auth_error_value = "Not authenticated"

        request.state.auth_error = auth_error_value
        if user_present and getattr(request.state, "browser_session_id", None):
            path = _normalize_request_path(request.url.path)
            if not _starts_with_any(path, ("/auth", "/license")):
                try:
                    accepted = await asyncio.to_thread(browser_eula_accepted, request.app, request.state.user.username)
                except SessionUnavailable:
                    return JSONResponse(status_code=503, content={"detail": {"code": "auth_unavailable"}},
                                        headers=AUTH_CACHE_HEADERS)
                if not accepted:
                    return JSONResponse(status_code=403, content={"detail": {"code": "eula_acceptance_required"}},
                                        headers=AUTH_CACHE_HEADERS)

        response = await _call_next_allowing_client_disconnect(request, call_next)
        if auth_response:
            response.headers.update(AUTH_CACHE_HEADERS)
        if response.status_code == 401:
            auth_error = getattr(request.state, "auth_error", None)
            user = getattr(request.state, "user", None)
            user_is_valid = isinstance(user, AuthenticatedUser)
            user_name = user.username if user_is_valid else None
            user_name_header = None
            if isinstance(user_name, str):
                user_name_header = user_name if user_name.isascii() else "non-ascii"
            user_expires_at = user.expires_at.isoformat() if user_is_valid else None
            user_expired = user.is_expired if user_is_valid else None
            user_class = (
                f"{type(user).__module__}.{type(user).__name__}"
                if user_is_valid
                else "none"
            )
            response.headers.setdefault("X-Auth-Error", str(auth_error) if auth_error else "none")
            response.headers.setdefault("X-Auth-Header-Present", "true" if auth_header else "false")
            response.headers.setdefault(
                "X-Auth-Bearer-Present", "true" if parse_authorization_header(auth_header) else "false"
            )
            response.headers.setdefault("X-Auth-Token-Source", token_source or "none")
            response.headers.setdefault("X-Auth-Token-Verified", "true" if token_verified else "false")
            response.headers.setdefault("X-Auth-User-Present", "true" if user_present else "false")
            response.headers.setdefault("X-Auth-User-Expired", str(user_expired).lower() if user_is_valid else "none")
            response.headers.setdefault("X-Auth-User-Expires-At", user_expires_at or "none")
            response.headers.setdefault("X-Auth-User-Class", user_class)
            if user_name_header:
                response.headers.setdefault("X-Auth-User-Name", user_name_header)
            response.headers.setdefault("X-Auth-Path", request.url.path)
            response.headers.setdefault("X-Auth-Server-Time", datetime.now(timezone.utc).isoformat())
        return response

