"""Authentication routes for the FastAPI backend."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import datetime, timedelta
import hmac
import logging
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi import HTTPException, status
from pydantic import BaseModel, Field

from ati_shared_sdk.common.http_security import AuthenticatedUser, create_access_token, get_current_user
from src.server.browser_sessions import (
    AUTH_CACHE_HEADERS, COOKIE_NAME, COOKIE_PATH, RefreshInvalid, SessionUnavailable, cookie_secure,
    create_browser_access, get_session_store, require_browser_origin, set_refresh_cookie,
    refresh_failure_reason,
)
from ati_shared_sdk.common.user_preferences import get_user_preferences_repository

router = APIRouter(prefix="/auth", tags=["auth"])
public_router = APIRouter(tags=["auth"])
compat_router = APIRouter(prefix="/api", tags=["auth"], include_in_schema=False)
compat_public_router = APIRouter(prefix="/api", tags=["auth"], include_in_schema=False)
LOGGER = logging.getLogger(__name__)


def _log_refresh_rejection(reason: str, status_code: int, *, storage_reason: str | None = None) -> None:
    LOGGER.warning("browser_session.refresh_rejected", extra={
        "event": "browser_session.refresh_rejected",
        "reason": refresh_failure_reason(reason), "status_code": status_code,
        **({"storage_reason": storage_reason} if storage_reason else {}),
    })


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
async def login(payload: LoginRequest, request: Request, response: Response) -> TokenResponse:
    settings = getattr(request.app.state, "settings", None)
    browser = request.headers.get("x-ati-client") == "browser"
    if browser:
        require_browser_origin(request, csrf=False)
        cookie_secure(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    expected_username = str(getattr(settings, "admin_username", "admin") or "")
    expected_password = str(getattr(settings, "admin_password", "admin") or "")
    if not (
        hmac.compare_digest(payload.username, expected_username)
        and hmac.compare_digest(payload.password, expected_password)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid username or password",
            headers=AUTH_CACHE_HEADERS,
        )
    if browser:
        try:
            session = await asyncio.to_thread(lambda: get_session_store(request.app).create(settings))
            token, expires_in = create_browser_access(settings, session)
        except SessionUnavailable as exc:
            raise HTTPException(503, detail={"code": "auth_unavailable"}, headers=AUTH_CACHE_HEADERS) from exc
        set_refresh_cookie(response, request, session)
        return TokenResponse(access_token=token, expires_in=expires_in)
    secret = getattr(settings, "jwt_secret", "change-me")
    expiry_minutes = getattr(settings, "token_expire_minutes", 60)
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
async def compat_login(payload: LoginRequest, request: Request, response: Response) -> TokenResponse:
    return await login(payload, request, response)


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



# The bundled Nginx removes /api before forwarding. Keep the browser-facing
# /api/auth cookie path while serving both supported upstream route shapes.
@public_router.post("/auth/refresh", response_model=TokenResponse)
@compat_public_router.post("/auth/refresh", response_model=TokenResponse)
async def refresh(request: Request, response: Response) -> TokenResponse:
    require_browser_origin(request)
    cookie_secure(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        _log_refresh_rejection("refresh_cookie_missing", 401)
        raise HTTPException(401, detail={"code": "refresh_invalid"}, headers=AUTH_CACHE_HEADERS)
    try:
        session = await asyncio.to_thread(lambda: get_session_store(request.app).refresh(token, request.app.state.settings))
        access, seconds = create_browser_access(request.app.state.settings, session)
    except RefreshInvalid as exc:
        _log_refresh_rejection(getattr(exc, "reason", "refresh_invalid"), 401)
        # Never delete/set a cookie on failed refresh: a newer concurrent login wins.
        raise HTTPException(401, detail={"code": "refresh_invalid"}, headers=AUTH_CACHE_HEADERS) from exc
    except SessionUnavailable as exc:
        _log_refresh_rejection("store_unavailable", 503, storage_reason=exc.storage_reason)
        raise HTTPException(503, detail={"code": "auth_unavailable"}, headers=AUTH_CACHE_HEADERS) from exc
    if session.refresh_token != token:
        set_refresh_cookie(response, request, session)
    return TokenResponse(access_token=access, expires_in=seconds)


@public_router.post("/auth/logout", status_code=204)
@compat_public_router.post("/auth/logout", status_code=204)
async def logout(request: Request) -> Response:
    require_browser_origin(request)
    secure = cookie_secure(request)
    try:
        await asyncio.to_thread(lambda: get_session_store(request.app).revoke(
            request.cookies.get(COOKIE_NAME), request.app.state.settings,
            sid=getattr(request.state, "browser_session_id", None)))
    except SessionUnavailable as exc:
        raise HTTPException(503, detail={"code": "auth_unavailable"}, headers=AUTH_CACHE_HEADERS) from exc
    hub = getattr(request.app.state, "websocket_hub", None)
    close_invalid = getattr(hub, "close_invalid_browser_clients", None)
    if callable(close_invalid):
        await close_invalid()
    response = Response(status_code=204, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
    response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH, secure=secure, httponly=True, samesite="lax")
    return response
