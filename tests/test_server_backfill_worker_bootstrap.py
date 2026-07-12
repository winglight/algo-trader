"""Backfill worker bootstrap coverage."""

from __future__ import annotations

import logging

from fastapi.testclient import TestClient

from src.server.application import create_app
from src.server.config import AppSettings


def test_backfill_worker_uses_configured_market_data_url(caplog) -> None:
    """A static service URL must work when service discovery is disabled."""

    caplog.set_level(logging.WARNING, logger="src.server.application")
    app = create_app(
        settings=AppSettings(
            allow_anonymous_access=True,
            service_discovery_enabled=False,
            market_data_service_url="http://market-data:8102",
            backfill_queue_name="backfill",
        )
    )

    assert app.state.backfill_worker is not None
    assert not any(
        "backfill worker not started" in record.message.lower()
        for record in caplog.records
    )


def test_backfill_worker_starts_inside_lifespan(monkeypatch) -> None:
    """The lifespan owns worker startup when a custom lifespan is configured."""

    class _Worker:
        def __init__(self, *_args, **_kwargs) -> None:
            self.started = False
            self.stopped = False

        async def start(self) -> None:
            self.started = True

        async def stop(self) -> None:
            self.stopped = True

    monkeypatch.delenv("MARIADB_URL", raising=False)
    monkeypatch.setattr("src.server.application.MarketDataBackfillWorker", _Worker)
    app = create_app(
        settings=AppSettings(
            allow_anonymous_access=True,
            service_discovery_enabled=False,
            market_data_service_url="http://market-data:8102",
            backfill_queue_name="backfill",
        )
    )
    worker = app.state.backfill_worker

    with TestClient(app):
        assert worker.started is True

    assert worker.stopped is True
