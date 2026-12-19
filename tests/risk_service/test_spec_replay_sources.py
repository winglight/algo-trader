import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.risk_service.spec_replay import run_spec_replay
from src.strategy_spec_service.api import router as strategy_spec_router
from tests.orders.test_options_journal_push import Signals, until


@pytest.mark.asyncio
async def test_registration_failure_waits_for_its_actual_dependency_recovery():
    signals = Signals()
    replay = AsyncMock(side_effect=RuntimeError('dependency unavailable'))
    task = asyncio.create_task(run_spec_replay(signals,replay))
    try:
        await until(lambda: replay.await_count == 1)
        signals.queue.put_nowait([('service.registry','account'),('risk.strategy.policy','*')])
        await asyncio.sleep(.03)
        assert replay.await_count == 1
        signals.queue.put_nowait([('service.registry','strategy-spec')])
        await until(lambda: replay.await_count == 2)
        await asyncio.sleep(.03)
        assert replay.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


@pytest.mark.asyncio
async def test_runner_reconnect_replays_failed_calendar_registrations_once():
    signals = Signals()
    replay = AsyncMock(side_effect=[RuntimeError('Runner qualification unavailable'), None])
    task = asyncio.create_task(run_spec_replay(signals, replay))
    try:
        await until(lambda: replay.await_count == 1)
        signals.queue.put_nowait([('runner.connection', '*')])
        await until(lambda: replay.await_count == 2)
        signals.queue.put_nowait([('runner.connection', '*')])
        await asyncio.sleep(.03)
        assert replay.await_count == 2
        assert all(not call.kwargs for call in replay.await_args_list)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_first_usable_spec_probe_recovers_after_early_registration_failure():
    signals = Signals()
    replay = AsyncMock(side_effect=[
        ConnectionError("SPEC has no route yet"),
        ConnectionError("SPEC registered before startup completed"),
        None,
    ])
    app = FastAPI()
    app.include_router(strategy_spec_router)
    app.state.readiness_signals = SimpleNamespace(
        notify=lambda topic, subject: signals.queue.put_nowait([(topic, subject)])
    )
    task = asyncio.create_task(run_spec_replay(signals, replay))
    try:
        await until(lambda: replay.await_count == 1)
        signals.queue.put_nowait([("service.registry", "strategy-spec")])
        await until(lambda: replay.await_count == 2)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://spec") as client:
            assert (await client.get("/healthz")).json() == {"status": "ok"}
            assert (await client.get("/readyz")).json() == {"status": "ready"}
            assert (await client.get("/healthz")).json() == {"status": "ok"}
        await until(lambda: replay.await_count == 3)
        assert replay.await_args.kwargs == {"fresh_discovery": True}
        assert signals.queue.empty()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_risk_listener_ready_retries_only_a_failed_callback():
    from src.risk_service.routes.system import router

    signals = Signals()
    replay = AsyncMock(side_effect=[ConnectionError("Risk callback refused"), None])
    app = FastAPI()
    app.include_router(router)
    app.state.readiness_signals = SimpleNamespace(
        notify=lambda topic, subject: signals.queue.put_nowait([(topic, subject)]))
    task = asyncio.create_task(run_spec_replay(signals, replay))
    try:
        await until(lambda: replay.await_count == 1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://risk") as client:
            await client.get("/healthz")
            await until(lambda: replay.await_count == 2)
            await client.get("/healthz")
            signals.queue.put_nowait([("service.ready", "risk")])
            await asyncio.sleep(.03)
            assert replay.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
