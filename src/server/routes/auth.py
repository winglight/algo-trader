"""Authentication routes for the FastAPI backend."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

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
    raise HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Authentication is disabled",
    )


@router.get("/me", response_model=dict, summary="Return current user details")
async def current_user() -> dict:
    raise HTTPException(
        status.HTTP_404_NOT_FOUND,
        detail="Authentication is disabled",
    )
