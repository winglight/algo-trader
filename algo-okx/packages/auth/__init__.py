"""Authentication helpers shared across Algo Trader services."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

__all__ = [
    "AuthenticationError",
    "InvalidTokenError",
    "ExpiredTokenError",
    "AuthenticatedIdentity",
    "JWTAuthenticator",
    "extract_bearer_token",
]


class AuthenticationError(RuntimeError):
    """Base exception raised when authentication fails."""


class InvalidTokenError(AuthenticationError):
    """Raised when the provided token cannot be decoded."""


class ExpiredTokenError(AuthenticationError):
    """Raised when the decoded token has expired."""


@dataclass(frozen=True, slots=True)
class AuthenticatedIdentity:
    """Represents the authenticated principal embedded in a JWT token."""

    subject: str
    roles: tuple[str, ...]
    issued_at: datetime
    expires_at: datetime

    @property
    def is_expired(self) -> bool:
        return datetime.now(timezone.utc) >= self.expires_at


def _b64decode(data: str) -> bytes:
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _decode_segment(segment: str) -> dict[str, object]:
    try:
        return json.loads(_b64decode(segment))
    except (json.JSONDecodeError, ValueError) as exc:  # pragma: no cover - defensive
        raise InvalidTokenError("Malformed token segment") from exc


def extract_bearer_token(header: str | None) -> str | None:
    """Extract the bearer token from an ``Authorization`` header."""

    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


class JWTAuthenticator:
    """Validate JSON Web Tokens signed with the HS256 algorithm."""

    def __init__(self, *, secret: str, algorithms: Sequence[str] | None = None) -> None:
        if not secret:
            raise ValueError("JWT secret must be provided")
        self._secret = secret
        self._algorithms = tuple(algorithms or ("HS256",))

    def _decode(self, token: str) -> dict[str, object]:
        try:
            header_segment, payload_segment, signature_segment = token.split(".")
        except ValueError as exc:  # pragma: no cover - defensive
            raise InvalidTokenError("Token structure is invalid") from exc

        header = _decode_segment(header_segment)
        algorithm = str(header.get("alg", ""))
        if algorithm not in self._algorithms:
            raise InvalidTokenError("Unsupported JWT algorithm")

        signing_input = f"{header_segment}.{payload_segment}".encode("ascii")
        expected_signature = hmac.new(
            self._secret.encode("utf-8"),
            signing_input,
            hashlib.sha256,
        ).digest()

        provided_signature = _b64decode(signature_segment)
        if not hmac.compare_digest(expected_signature, provided_signature):
            raise InvalidTokenError("Signature verification failed")

        payload = _decode_segment(payload_segment)
        exp = payload.get("exp")
        if not isinstance(exp, int):
            raise InvalidTokenError("Token payload missing expiration")
        expires_at = datetime.fromtimestamp(exp, tz=timezone.utc)
        if datetime.now(timezone.utc) >= expires_at:
            raise ExpiredTokenError("Token has expired")

        return payload

    def authenticate(self, token: str) -> AuthenticatedIdentity:
        """Decode a JWT token and return the authenticated identity."""

        payload = self._decode(token)

        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject:
            raise InvalidTokenError("Token payload missing subject")

        roles_raw: Iterable[object] = payload.get("roles", [])  # type: ignore[assignment]
        roles: list[str] = []
        for entry in roles_raw:
            if isinstance(entry, str) and entry:
                roles.append(entry)

        issued_at_value = payload.get("iat")
        if not isinstance(issued_at_value, int):
            raise InvalidTokenError("Token payload missing issued-at timestamp")

        issued_at = datetime.fromtimestamp(issued_at_value, tz=timezone.utc)
        expires_at_value = payload.get("exp")
        if not isinstance(expires_at_value, int):
            raise InvalidTokenError("Token payload missing expiration timestamp")
        expires_at = datetime.fromtimestamp(expires_at_value, tz=timezone.utc)

        identity = AuthenticatedIdentity(
            subject=subject,
            roles=tuple(roles),
            issued_at=issued_at,
            expires_at=expires_at,
        )
        if identity.is_expired:
            raise ExpiredTokenError("Token has expired")
        return identity
