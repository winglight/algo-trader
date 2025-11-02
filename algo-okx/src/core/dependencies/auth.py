"""Authentication and authorization utilities for FastAPI dependencies."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Sequence

from fastapi import Depends, Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from packages.auth import (
    AuthenticatedIdentity,
    AuthenticationError,
    ExpiredTokenError,
    InvalidTokenError,
    JWTAuthenticator,
    extract_bearer_token,
)
from packages.security import RoleAuthorizer

from . import AppDependencies, get_dependency_container

__all__ = [
    "AuthenticationMiddleware",
    "build_anonymous_identity",
    "get_authenticator",
    "get_role_authorizer",
    "get_current_user",
    "get_optional_user",
    "require_roles",
]


class AuthenticationMiddleware(BaseHTTPMiddleware):
    """Resolve the authenticated identity for each incoming request."""

    def __init__(
        self,
        app,
        *,
        authenticator: JWTAuthenticator,
        allow_anonymous: bool = False,
        anonymous_identity: AuthenticatedIdentity | None = None,
    ) -> None:
        super().__init__(app)
        self._authenticator = authenticator
        self._allow_anonymous = allow_anonymous
        self._anonymous_identity = anonymous_identity

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request.state.user = None
        request.state.auth_error = None

        header = request.headers.get("Authorization")
        token = extract_bearer_token(header)

        if token:
            try:
                request.state.user = self._authenticator.authenticate(token)
            except (ExpiredTokenError, InvalidTokenError) as exc:
                request.state.auth_error = exc
            except AuthenticationError as exc:  # pragma: no cover - safety net
                request.state.auth_error = exc
        else:
            if self._allow_anonymous and self._anonymous_identity is not None:
                request.state.user = self._anonymous_identity
            elif not self._allow_anonymous:
                request.state.auth_error = AuthenticationError(
                    "Missing authentication credentials"
                )

        return await call_next(request)


def build_anonymous_identity(
    username: str, roles: Sequence[str], *, lifetime_days: int = 3650
) -> AuthenticatedIdentity:
    """Create a long-lived identity used for anonymous access."""

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=lifetime_days)
    return AuthenticatedIdentity(
        subject=username or "anonymous",
        roles=tuple(role for role in roles if role),
        issued_at=now,
        expires_at=expires_at,
    )


def _ensure_authenticator(dependencies: AppDependencies) -> JWTAuthenticator:
    authenticator = getattr(dependencies, "authenticator", None)
    if authenticator is None:
        raise RuntimeError("JWT authenticator has not been configured")
    return authenticator


def _ensure_role_authorizer(dependencies: AppDependencies) -> RoleAuthorizer:
    authorizer = getattr(dependencies, "role_authorizer", None)
    if authorizer is None:
        raise RuntimeError("Role authorizer has not been configured")
    return authorizer


def get_authenticator(request: Request) -> JWTAuthenticator:
    """Resolve the shared JWT authenticator from the dependency container."""

    dependencies = get_dependency_container(request)
    return _ensure_authenticator(dependencies)


def get_role_authorizer(request: Request) -> RoleAuthorizer:
    """Resolve the role authorizer stored in the dependency container."""

    dependencies = get_dependency_container(request)
    return _ensure_role_authorizer(dependencies)


def get_current_user(request: Request) -> AuthenticatedIdentity:
    """Return the authenticated identity for the current request."""

    user = getattr(request.state, "user", None)
    if isinstance(user, AuthenticatedIdentity) and not user.is_expired:
        return user

    error = getattr(request.state, "auth_error", None)
    if isinstance(error, AuthenticationError):
        raise error

    raise AuthenticationError("Not authenticated")


def get_optional_user(request: Request) -> AuthenticatedIdentity | None:
    """Return the authenticated identity if available without raising errors."""

    try:
        return get_current_user(request)
    except AuthenticationError:
        return None


def require_roles(
    *roles: str, match_all: bool = False
) -> Callable[[AuthenticatedIdentity], AuthenticatedIdentity]:
    """Return a dependency that ensures the current user has required roles."""

    async def _dependency(
        user: AuthenticatedIdentity = Depends(get_current_user),
        authorizer: RoleAuthorizer = Depends(get_role_authorizer),
    ) -> AuthenticatedIdentity:
        authorizer.ensure_authorized(
            principal_roles=user.roles,
            required_roles=roles,
            match_all=match_all,
        )
        return user

    return _dependency
