from __future__ import annotations

from typing import Mapping

from fastapi import Request

from src.common.license_state import (
    default_cloud_gateway_url,
    default_cloud_session_cookie_name,
    default_cloud_session_token,
)
from src.server.license import get_license_manager


def cloud_gateway_url_from_request(request: Request) -> str:
    manager = get_license_manager(request)
    state = manager.load_state()
    authorization = state.get("cloud_authorization")
    gateway_url = ""
    if isinstance(authorization, Mapping):
        gateway_url = str(authorization.get("gateway_url") or "").strip()
    return (gateway_url or default_cloud_gateway_url()).rstrip("/")


def cloud_session_token_from_request(request: Request) -> str:
    manager = get_license_manager(request)
    state = manager.load_state()
    authorization = state.get("cloud_authorization")
    session_token = ""
    if isinstance(authorization, Mapping):
        session_token = str(authorization.get("session_token") or "").strip()
    return session_token or default_cloud_session_token()


def cloud_session_headers_from_request(request: Request) -> dict[str, str]:
    token = cloud_session_token_from_request(request)
    if not token:
        return {}
    return {"cookie": f"{default_cloud_session_cookie_name()}={token}"}


def cloud_context_headers_from_request(request: Request) -> dict[str, str]:
    token = cloud_session_token_from_request(request)
    headers = {"x-ati-cloud-gateway-url": cloud_gateway_url_from_request(request)}
    if token:
        headers["x-ati-cloud-session-token"] = token
        headers["x-ati-cloud-session-cookie-name"] = default_cloud_session_cookie_name()
    return headers
