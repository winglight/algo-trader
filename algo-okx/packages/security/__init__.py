"""Authorization helpers shared by Algo Trader services."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

__all__ = [
    "AuthorizationError",
    "PermissionDeniedError",
    "RoleAuthorizer",
]


class AuthorizationError(RuntimeError):
    """Base exception for authorization related failures."""


class PermissionDeniedError(AuthorizationError):
    """Raised when a principal does not satisfy the required permissions."""


@dataclass(frozen=True)
class RoleRequirement:
    """Describe the roles required to access a resource."""

    roles: tuple[str, ...]
    match_all: bool = False


class RoleAuthorizer:
    """Utility that validates role requirements for a principal."""

    def __init__(self, *, case_sensitive: bool = False) -> None:
        self._case_sensitive = case_sensitive

    def _normalise(self, value: str) -> str:
        return value if self._case_sensitive else value.lower()

    def ensure_authorized(
        self,
        *,
        principal_roles: Iterable[str],
        required_roles: Sequence[str] | None,
        match_all: bool = False,
    ) -> None:
        """Validate that the principal satisfies the role requirement."""

        if not required_roles:
            return

        principal = {self._normalise(role) for role in principal_roles if role}
        if not principal:
            raise PermissionDeniedError("Principal has no assigned roles")

        required = [self._normalise(role) for role in required_roles if role]
        if not required:
            return

        if match_all:
            missing = [role for role in required if role not in principal]
            if missing:
                raise PermissionDeniedError(
                    "Required roles are missing: " + ", ".join(sorted(set(missing)))
                )
        else:
            if not any(role in principal for role in required):
                raise PermissionDeniedError(
                    "Principal does not have any of the required roles"
                )
