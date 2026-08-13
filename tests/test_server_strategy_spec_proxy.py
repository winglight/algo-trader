from __future__ import annotations

from types import SimpleNamespace

from starlette.requests import Request

from src.server.config import load_app_settings
from src.server.routes.strategy_spec import _request_timeout


def _request(method: str, *, long_timeout: float = 60.0) -> Request:
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(strategy_spec_long_request_timeout=long_timeout)
        )
    )
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/specs/cloud/workflows/import",
            "query_string": b"",
            "headers": [],
            "app": app,
        }
    )


def test_cloud_workflow_import_uses_strategy_spec_long_timeout() -> None:
    request = _request("POST", long_timeout=75.0)

    assert _request_timeout(request, "/spec/cloud/workflows/import", 10.0) == 75.0


def test_strategy_spec_long_timeout_is_not_used_for_other_requests() -> None:
    request = _request("POST", long_timeout=75.0)

    assert _request_timeout(request, "/spec/packages", 10.0) == 10.0


def test_strategy_spec_long_timeout_never_shortens_default_timeout() -> None:
    request = _request("POST", long_timeout=5.0)

    assert _request_timeout(request, "/spec/cloud/workflows/import", 10.0) == 10.0


def test_strategy_spec_long_timeout_can_be_configured_from_environment() -> None:
    settings = load_app_settings(
        {
            "STRATEGY_SPEC_SERVICE_TIMEOUT": "12",
            "STRATEGY_SPEC_SERVICE_LONG_TIMEOUT": "90",
        }
    )

    assert settings.strategy_spec_request_timeout == 12.0
    assert settings.strategy_spec_long_request_timeout == 90.0
