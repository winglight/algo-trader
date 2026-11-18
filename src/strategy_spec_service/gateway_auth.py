"""Resolve gateway-issued service credentials for routes that require a user."""

from datetime import datetime, timezone

from ati_shared_sdk.common.http_security import (
    AuthenticatedUser,
    InvalidTokenError,
    parse_authorization_header,
    verify_token,
)


def install_gateway_authentication(app, *, secret: str | None) -> None:
    @app.middleware("http")
    async def authenticate(request, call_next):
        path = request.url.path
        requires_user = path.startswith("/spec/copilot/") or (
            path == "/spec/screener-bindings" or path.startswith("/spec/screener-bindings/")
        )
        if requires_user:
            token = parse_authorization_header(request.headers.get("authorization"))
            try:
                if not secret or not token:
                    raise InvalidTokenError("Service credential required")
                claims = verify_token(token, secret)
                # Browser credentials must first pass the gateway's session and
                # audience checks and be exchanged for a short-lived service JWT.
                if any(key in claims for key in ("aud", "sid", "token_use", "iss")):
                    raise InvalidTokenError("Service credential required")
                username, roles = claims["sub"], claims.get("roles", [])
                if not isinstance(username, str) or not username.strip():
                    raise InvalidTokenError("Invalid subject")
                if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
                    raise InvalidTokenError("Invalid roles")
                request.state.user = AuthenticatedUser(
                    username=username,
                    roles=tuple(roles),
                    issued_at=datetime.fromtimestamp(claims["iat"], timezone.utc),
                    expires_at=datetime.fromtimestamp(claims["exp"], timezone.utc),
                )
            except (InvalidTokenError, KeyError, TypeError, ValueError, OverflowError, OSError):
                request.state.auth_error = "Invalid service credential"
        response = await call_next(request)
        if requires_user:
            response.headers["Cache-Control"] = "no-store"
        return response
