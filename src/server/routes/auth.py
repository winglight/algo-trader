"""Authentication routes for the FastAPI backend."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
import hmac
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi import HTTPException, status
from pydantic import BaseModel, Field

from ati_shared_sdk.common.http_security import AuthenticatedUser, create_access_token, get_current_user
from ati_shared_sdk.common.user_preferences import get_user_preferences_repository

router = APIRouter(prefix="/auth", tags=["auth"])
public_router = APIRouter(tags=["auth"])
compat_router = APIRouter(prefix="/api", tags=["auth"], include_in_schema=False)
compat_public_router = APIRouter(prefix="/api", tags=["auth"], include_in_schema=False)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=1, max_length=255)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class UserPreferencesUpdate(BaseModel):
    language: Literal["en", "zh"]


def build_current_user_payload(
    *,
    username: str,
    roles: Iterable[str],
    expires_at: datetime | str,
) -> dict:
    preferences = get_user_preferences_repository().get(username)
    return {
        "username": username,
        "roles": list(roles),
        "expires_at": (
            expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at
        ),
        "language": preferences.language,
    }


def _user_payload(user: AuthenticatedUser) -> dict:
    return build_current_user_payload(
        username=user.username,
        roles=user.roles,
        expires_at=user.expires_at,
    )


@public_router.post("/login", response_model=TokenResponse, summary="Authenticate user")
async def login(payload: LoginRequest, request: Request) -> TokenResponse:
    settings = getattr(request.app.state, "settings", None)
    expected_username = str(getattr(settings, "admin_username", "admin") or "")
    expected_password = str(getattr(settings, "admin_password", "admin") or "")
    if not (
        hmac.compare_digest(payload.username, expected_username)
        and hmac.compare_digest(payload.password, expected_password)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid username or password",
        )
    secret = getattr(settings, "jwt_secret", "change-me")
    expiry_minutes = getattr(settings, "jwt_expiry_minutes", 60)
    expires_in = int(timedelta(minutes=expiry_minutes).total_seconds())
    token = create_access_token(
        payload.username,
        secret=secret,
        expire_minutes=expiry_minutes,
        roles=("admin",),
    )

    return TokenResponse(access_token=token, expires_in=expires_in)


@compat_public_router.post(
    "/login", response_model=TokenResponse, summary="Authenticate user (compat)"
)
async def compat_login(payload: LoginRequest, request: Request) -> TokenResponse:
    return await login(payload, request)


@router.get("/me", response_model=dict, summary="Return current user details")
async def current_user(user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    return _user_payload(user)


@router.put("/preferences", response_model=dict, summary="Update current user preferences")
async def update_preferences(
    payload: UserPreferencesUpdate,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    try:
        get_user_preferences_repository().update(user.username, language=payload.language)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    current = _user_payload(user)
    hub = getattr(request.app.state, "websocket_hub", None)
    broadcast_to_user = getattr(hub, "broadcast_to_user", None)
    if callable(broadcast_to_user):
        await broadcast_to_user("auth.current", current, username=user.username)
    return current


@compat_router.get("/auth/me", response_model=dict, summary="Return current user details (compat)")
async def compat_current_user(
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    return await current_user(user)


@compat_router.put(
    "/auth/preferences",
    response_model=dict,
    summary="Update current user preferences (compat)",
)
async def compat_update_preferences(
    payload: UserPreferencesUpdate,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    return await update_preferences(payload, request, user)
