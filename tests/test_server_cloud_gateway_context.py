from __future__ import annotations

from types import SimpleNamespace

from src.server.routes import cloud_gateway


class _LicenseManager:
    def __init__(self, context: dict[str, object]) -> None:
        self._context = context

    def cloud_authorization_context(self) -> dict[str, object]:
        return self._context


def test_cloud_context_forwards_runtime_authorization(monkeypatch) -> None:
    manager = _LicenseManager(
        {
            "headers": {"Authorization": "Bearer runtime-token"},
            "session_token": "",
        }
    )
    monkeypatch.setattr(cloud_gateway, "get_license_manager", lambda request: manager)

    headers = cloud_gateway.cloud_context_headers_from_request(SimpleNamespace())

    assert headers == {"x-ati-cloud-authorization": "Bearer runtime-token"}


def test_cloud_session_headers_include_trusted_runtime_user_agent(monkeypatch) -> None:
    manager = _LicenseManager(
        {
            "headers": {"Authorization": "Bearer runtime-token"},
            "session_token": "",
        }
    )
    monkeypatch.setattr(cloud_gateway, "get_license_manager", lambda request: manager)

    headers = cloud_gateway.cloud_session_headers_from_request(SimpleNamespace())

    assert headers == {
        "Authorization": "Bearer runtime-token",
        "User-Agent": "ATI-Local-Trading/1.0",
    }


def test_cloud_context_falls_back_to_session_token(monkeypatch) -> None:
    manager = _LicenseManager(
        {
            "headers": {"cookie": "ati_cloud_session=session-token"},
            "session_token": "session-token",
        }
    )
    monkeypatch.setattr(cloud_gateway, "get_license_manager", lambda request: manager)

    headers = cloud_gateway.cloud_context_headers_from_request(SimpleNamespace())

    assert headers == {
        "x-ati-cloud-session-token": "session-token",
        "x-ati-cloud-session-cookie-name": "ati_cloud_session",
    }
