from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit, urlunsplit

from fastapi import Request

from src.common.license_state import (
    default_cloud_gateway_url,
    default_cloud_session_cookie_name,
    default_cloud_session_token,
)
from src.server.license import get_license_manager


def _running_inside_container() -> bool:
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def _localhost_gateway_to_container_url(gateway_url: str) -> str:
    parsed = urlsplit(gateway_url)
    host = (parsed.hostname or "").strip().lower()
    if host not in {"localhost", "127.0.0.1", "::1"}:
        return gateway_url
    port = parsed.port or 8200
    netloc = f"cloud-gateway:{port}"
    return urlunsplit((parsed.scheme or "http", netloc, parsed.path.rstrip("/"), "", ""))


def cloud_gateway_url_from_request(request: Request) -> str:
    manager = get_license_manager(request)
    state = manager.load_state()
    authorization = state.get("cloud_authorization")
    gateway_url = ""
    if isinstance(authorization, Mapping):
        gateway_url = str(authorization.get("gateway_url") or "").strip()
    return (gateway_url or default_cloud_gateway_url()).rstrip("/")


def cloud_gateway_service_url_from_request(request: Request) -> str:
    internal_url = (
        os.getenv("ATI_CLOUD_GATEWAY_INTERNAL_URL")
        or os.getenv("CLOUD_GATEWAY_INTERNAL_URL")
        or ""
    ).strip()
    if internal_url:
        return internal_url.rstrip("/")
    gateway_url = cloud_gateway_url_from_request(request)
    if _running_inside_container():
        return _localhost_gateway_to_container_url(gateway_url)
    return gateway_url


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
    headers = {"x-ati-cloud-gateway-url": cloud_gateway_service_url_from_request(request)}
    if token:
        headers["x-ati-cloud-session-token"] = token
        headers["x-ati-cloud-session-cookie-name"] = default_cloud_session_cookie_name()
    return headers
