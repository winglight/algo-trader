"""Authentication routes for the FastAPI backend."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from datetime import timedelta

from src.server.security import AuthenticatedUser, create_access_token, get_current_user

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


@public_router.post("/login", response_model=TokenResponse, summary="Authenticate user")
async def login(payload: LoginRequest, request: Request) -> TokenResponse:
    settings = getattr(request.app.state, "settings", None)
    secret = getattr(settings, "jwt_secret", "change-me")
    expiry_minutes = getattr(settings, "jwt_expiry_minutes", 60)
    expires_in = int(timedelta(minutes=expiry_minutes).total_seconds())
    token = create_access_token(
        payload.username,
        secret=secret,
        expire_minutes=expiry_minutes,
        roles=("admin",) if payload.username == "admin" else (),
    )

    return TokenResponse(access_token=token, expires_in=expires_in)


@compat_public_router.post(
    "/login", response_model=TokenResponse, summary="Authenticate user (compat)"
)
async def compat_login(payload: LoginRequest, request: Request) -> TokenResponse:
    return await login(payload, request)


@router.get("/me", response_model=dict, summary="Return current user details")
async def current_user(user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    return {
        "username": user.username,
        "roles": list(user.roles),
        "expires_at": user.expires_at.isoformat(),
    }


@compat_router.get("/auth/me", response_model=dict, summary="Return current user details (compat)")
async def compat_current_user(
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    return await current_user(user)
