"""Public identity endpoints for the FastAPI backend."""

from __future__ import annotations

from fastapi import APIRouter

from ..security import build_guest_user

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/me", summary="Return public visitor identity")
async def current_user() -> dict[str, object]:
    """Return a static guest identity for anonymous callers."""

    guest = build_guest_user()
    return {
        "username": guest.username,
        "roles": list(guest.roles),
        "issued_at": guest.issued_at.isoformat(),
        "expires_at": guest.expires_at.isoformat(),
    }
