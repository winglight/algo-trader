from __future__ import annotations

from fastapi import Request

from ati_shared_sdk.common.license_state import (
    ATI_LOCAL_RUNTIME_USER_AGENT,
    default_cloud_gateway_url,
    default_cloud_session_cookie_name,
    default_cloud_session_token,
)
from src.server.license import get_license_manager


def cloud_gateway_url_from_request(request: Request) -> str:
    del request
    return default_cloud_gateway_url()


def cloud_gateway_service_url_from_request(request: Request) -> str:
    return cloud_gateway_url_from_request(request)


def cloud_session_token_from_request(request: Request) -> str:
    manager = get_license_manager(request)
    context = manager.cloud_authorization_context()
    session_token = str(context.get("session_token") or "").strip()
    return session_token or default_cloud_session_token()


def cloud_session_headers_from_request(request: Request) -> dict[str, str]:
    manager = get_license_manager(request)
    context = manager.cloud_authorization_context()
    headers = context.get("headers")
    resolved = dict(headers) if isinstance(headers, dict) else {}
    # Cloudflare allows authenticated Local Runtime traffic by this stable SDK
    # identity. Raw httpx defaults can otherwise be classified as bot traffic
    # and receive an HTML challenge before the request reaches Cloud Gateway.
    resolved.setdefault("User-Agent", ATI_LOCAL_RUNTIME_USER_AGENT)
    return resolved


def cloud_context_headers_from_request(request: Request) -> dict[str, str]:
    manager = get_license_manager(request)
    context = manager.cloud_authorization_context()
    cloud_headers = context.get("headers")
    headers: dict[str, str] = {}
    authorization = (
        str(cloud_headers.get("Authorization") or "").strip()
        if isinstance(cloud_headers, dict)
        else ""
    )
    if authorization:
        headers["x-ati-cloud-authorization"] = authorization
        return headers

    token = str(context.get("session_token") or default_cloud_session_token()).strip()
    if token:
        headers["x-ati-cloud-session-token"] = token
        headers["x-ati-cloud-session-cookie-name"] = default_cloud_session_cookie_name()
    return headers
