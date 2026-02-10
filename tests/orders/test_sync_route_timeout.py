from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

import src.orders.routes.orders as orders_routes


class _DummyService:
    def __init__(self, started: bool) -> None:
        self.started = started
        self.last_kwargs: dict[str, object] | None = None

    async def start_manual_sync_with_broker(self, **kwargs: object):
        self.last_kwargs = dict(kwargs)
        return "sync-job-1", self.started


def _build_request(service: _DummyService) -> SimpleNamespace:
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(order_service=service)),
        state=SimpleNamespace(request_id="req-1"),
    )


@pytest.mark.asyncio
async def test_sync_orders_accepts_background_job():
    service = _DummyService(started=True)

    response = await orders_routes.sync_orders(_build_request(service))

    assert response["accepted"] is True
    assert response["job_id"] == "sync-job-1"
    assert response["started"] is True
    assert response["status"] == "running"
    assert isinstance(response["received_at"], str)
    assert service.last_kwargs is not None
    assert service.last_kwargs["lookback"] == timedelta(minutes=30)
    assert service.last_kwargs["match_window"] == timedelta(minutes=20)
    assert service.last_kwargs["include_stale"] is False
    assert service.last_kwargs["trigger"] == "api"
    assert service.last_kwargs["request_id"] == "req-1"


@pytest.mark.asyncio
async def test_sync_orders_reuses_existing_background_job():
    service = _DummyService(started=False)

    response = await orders_routes.sync_orders(_build_request(service))

    assert response["accepted"] is True
    assert response["job_id"] == "sync-job-1"
    assert response["started"] is False
    assert response["status"] == "already_running"
