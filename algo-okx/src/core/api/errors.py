"""Exception handlers for the OKX core FastAPI application."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from packages.auth import AuthenticationError
from packages.security import PermissionDeniedError

__all__ = ["register_exception_handlers"]


LOGGER = logging.getLogger(__name__)


def _error_payload(
    *, code: str, message: str, details: Any | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "success": False,
        "error": {
            "code": code,
            "message": message,
        },
    }
    if details is not None:
        payload["error"]["details"] = details
    return payload


def _json_response(
    *,
    status_code: int,
    code: str,
    message: str,
    details: Any | None = None,
) -> JSONResponse:
    return JSONResponse(
        _error_payload(code=code, message=message, details=details),
        status_code=status_code,
    )


async def _handle_authentication_error(
    request: Request, exc: AuthenticationError
) -> JSONResponse:
    message = str(exc) or "Authentication failed"
    return _json_response(
        status_code=status.HTTP_401_UNAUTHORIZED,
        code="AUTHENTICATION_ERROR",
        message=message,
    )


async def _handle_permission_error(
    request: Request, exc: PermissionDeniedError
) -> JSONResponse:
    message = str(exc) or "Permission denied"
    return _json_response(
        status_code=status.HTTP_403_FORBIDDEN,
        code="PERMISSION_DENIED",
        message=message,
    )


async def _handle_validation_error(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    return _json_response(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        code="REQUEST_VALIDATION_ERROR",
        message="Request validation failed",
        details=exc.errors(),
    )


async def _handle_http_exception(
    request: Request, exc: HTTPException
) -> JSONResponse:
    details: Any | None = None
    if isinstance(exc.detail, dict):
        details = exc.detail
        message = str(
            exc.detail.get("message")
            or exc.detail.get("detail")
            or exc.detail.get("error")
            or ""
        )
    elif isinstance(exc.detail, list):
        details = exc.detail
        message = "; ".join(sorted({str(item) for item in exc.detail})) or "HTTP error"
    else:
        message = str(exc.detail or "")
    message = message or exc.__class__.__name__
    return _json_response(
        status_code=exc.status_code,
        code="HTTP_ERROR",
        message=message,
        details=details,
    )


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    LOGGER.exception("Unhandled application exception", exc_info=exc)
    return _json_response(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        code="INTERNAL_SERVER_ERROR",
        message="Internal server error",
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register the shared exception handlers on the FastAPI app."""

    app.add_exception_handler(AuthenticationError, _handle_authentication_error)
    app.add_exception_handler(PermissionDeniedError, _handle_permission_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(HTTPException, _handle_http_exception)
    app.add_exception_handler(Exception, _handle_unexpected_error)
