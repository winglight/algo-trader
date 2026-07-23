from __future__ import annotations

from fastapi import Request

from ati_shared_sdk.common.license_state import (
    default_cloud_gateway_url,
    default_cloud_session_cookie_name,
    default_cloud_session_token,
    default_cloud_studio_url,
)
from src.server.license import get_license_manager


def cloud_gateway_url_from_request(request: Request) -> str:
    del request
    return default_cloud_gateway_url()


def cloud_gateway_service_url_from_request(request: Request) -> str:
    return cloud_gateway_url_from_request(request)


def cloud_studio_url_from_request(request: Request) -> str:
    del request
    return default_cloud_studio_url()


def cloud_session_token_from_request(request: Request) -> str:
    manager = get_license_manager(request)
    context = manager.cloud_authorization_context()
    session_token = str(context.get("session_token") or "").strip()
    return session_token or default_cloud_session_token()


def cloud_session_headers_from_request(request: Request) -> dict[str, str]:
    manager = get_license_manager(request)
    context = manager.cloud_authorization_context()
    headers = context.get("headers")
    return dict(headers) if isinstance(headers, dict) else {}


def cloud_context_headers_from_request(request: Request) -> dict[str, str]:
    token = cloud_session_token_from_request(request)
    headers: dict[str, str] = {}
    if token:
        headers["x-ati-cloud-session-token"] = token
        headers["x-ati-cloud-session-cookie-name"] = default_cloud_session_cookie_name()
    return headers
