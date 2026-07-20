"""Backfill worker removal coverage."""

from __future__ import annotations

from types import SimpleNamespace

from src.server.application import create_app
from src.server.config import AppSettings


def test_backfill_worker_is_not_created(monkeypatch) -> None:
    """The product runtime no longer exposes or runs backfill jobs."""

    license_manager = SimpleNamespace(snapshot=lambda: {"allowed_services": []})
    monkeypatch.setattr(
        "src.server.application.LocalLicenseManager.default",
        staticmethod(lambda: license_manager),
    )

    app = create_app(
        settings=AppSettings(
            allow_anonymous_access=True,
            service_discovery_enabled=False,
            market_data_service_url="http://market-data:8102",
            backfill_queue_name="backfill",
        )
    )

    assert app.state.backfill_manager is None
    assert getattr(app.state, "backfill_queue", None) is None
    assert app.state.backfill_worker is None
    assert app.state.backfill_publisher is None
    assert not any(route.path.startswith("/data/market/backfill") for route in app.routes)
