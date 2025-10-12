"""Authentication routes for the FastAPI backend."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from ..security import AuthenticatedUser, create_access_token, get_current_user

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
@router.post("/login", response_model=TokenResponse, summary="Authenticate user")
async def login(payload: LoginRequest, request: Request) -> TokenResponse:
    settings = request.app.state.settings
    if payload.username != settings.admin_username or payload.password != settings.admin_password:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    expires_in = settings.token_expire_minutes * 60
    token = create_access_token(
        payload.username,
        secret=settings.jwt_secret,
        expire_minutes=settings.token_expire_minutes,
    )

    return TokenResponse(access_token=token, expires_in=expires_in)


@router.get("/me", response_model=dict, summary="Return current user details")
async def current_user(user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    return {
        "username": user.username,
        "roles": list(user.roles),
        "expires_at": user.expires_at.isoformat(),
    }
