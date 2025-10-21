"""Authentication routes for the FastAPI backend."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from datetime import timedelta

from ..security import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/auth", tags=["auth"])
public_router = APIRouter(tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=1, max_length=255)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


@public_router.post("/login", response_model=TokenResponse, summary="Authenticate user")
async def login(payload: LoginRequest, request: Request) -> TokenResponse:
    _ = request  # Login is disabled; keep signature compatibility.

    # With authentication disabled we simply hand out a dummy token that never expires.
    expires_in = int(timedelta(days=365 * 10).total_seconds())
    dummy_token = "login-disabled"

    return TokenResponse(access_token=dummy_token, expires_in=expires_in)


@router.get("/me", response_model=dict, summary="Return current user details")
async def current_user(user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    return {
        "username": user.username,
        "roles": list(user.roles),
        "expires_at": user.expires_at.isoformat(),
    }
