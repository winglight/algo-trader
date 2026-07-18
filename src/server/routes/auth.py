"""Authentication routes for the FastAPI backend."""

from __future__ import annotations

import hmac
from fastapi import APIRouter, Depends, Request
from fastapi import HTTPException, status
from pydantic import BaseModel, Field

from datetime import timedelta
from typing import Literal

from src.server.security import AuthenticatedUser, create_access_token, get_current_user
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


def _user_payload(user: AuthenticatedUser) -> dict:
    preferences = get_user_preferences_repository().get(user.username)
    return {
        "username": user.username,
        "roles": list(user.roles),
        "expires_at": user.expires_at.isoformat(),
        "language": preferences.language,
    }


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
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    try:
        get_user_preferences_repository().update(user.username, language=payload.language)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    return _user_payload(user)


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
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    return await update_preferences(payload, user)
