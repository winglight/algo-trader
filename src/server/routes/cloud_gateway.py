from __future__ import annotations

<<<<<<< HEAD
=======
import os
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit, urlunsplit

>>>>>>> ab70994c1c5080e04e18a76cbe9805eaddc0a7b7
from fastapi import Request

from src.common.license_state import (
    build_cloud_session_cookie_header,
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
    context = manager.cloud_authorization_context()
    gateway_url = str(context.get("gateway_url") or "").strip()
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
    context = manager.cloud_authorization_context()
    session_token = str(context.get("session_token") or "").strip()
    return session_token or default_cloud_session_token()


def cloud_session_headers_from_request(request: Request) -> dict[str, str]:
    token = cloud_session_token_from_request(request)
    if not token:
        return {}
    return {"cookie": build_cloud_session_cookie_header(token)}


def cloud_context_headers_from_request(request: Request) -> dict[str, str]:
    token = cloud_session_token_from_request(request)
    headers = {"x-ati-cloud-gateway-url": cloud_gateway_service_url_from_request(request)}
    if token:
        headers["x-ati-cloud-session-token"] = token
        headers["x-ati-cloud-session-cookie-name"] = default_cloud_session_cookie_name()
    return headers
