from __future__ import annotations

import asyncio
import logging

import pytest

from ati_shared_sdk.redis_client.service_registry import (
    ServiceRegistrar,
    ServiceRegistrationConfig,
    ServiceRegistrationError,
)


class _DummyManager:
    pass


@pytest.mark.parametrize(
    ("raw_name", "expected_name"),
    (
        ("market_data", "market-data"),
        ("market-data", "market-data"),
        ("risk-service", "risk"),
        ("risk_service", "risk"),
    ),
)
def test_registration_name_is_normalized_to_canonical(raw_name: str, expected_name: str) -> None:
    config = ServiceRegistrationConfig(name=raw_name)
    assert config.name == expected_name


@pytest.mark.asyncio
async def test_heartbeat_loop_uses_exponential_retry_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registrar = ServiceRegistrar(
        _DummyManager(),  # type: ignore[arg-type]
        ServiceRegistrationConfig(name="strategy", heartbeat_interval=0.05),
        retry_initial_delay=0.01,
        retry_max_delay=0.04,
        retry_multiplier=2.0,
        retry_jitter=0.0,
    )

    loop = asyncio.get_running_loop()
    call_times: list[float] = []

    async def _write_registration() -> None:
        call_times.append(loop.time())
        if len(call_times) < 4:
            raise ServiceRegistrationError("simulated registration failure")
        registrar._stop_event.set()

    registrar._write_registration = _write_registration  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(registrar._heartbeat_loop(0.05), timeout=1.0)

    assert len(call_times) >= 4
    messages = [
        record.getMessage()
        for record in caplog.records
        if "Failed to refresh service registration" in record.getMessage()
    ]
    assert any("retrying in 0.01s" in message for message in messages)
    assert any("retrying in 0.02s" in message for message in messages)
    assert any("retrying in 0.04s" in message for message in messages)


@pytest.mark.asyncio
async def test_stop_ignores_cancelled_heartbeat_task_and_unregisters() -> None:
    registrar = ServiceRegistrar(
        _DummyManager(),  # type: ignore[arg-type]
        ServiceRegistrationConfig(name="strategy", heartbeat_interval=0.05),
    )

    async def _heartbeat() -> None:
        await asyncio.sleep(3600)

    task = asyncio.create_task(_heartbeat())
    registrar._task = task  # type: ignore[attr-defined]
    task.cancel()

    removed: list[bool] = []

    async def _remove_registration() -> None:
        removed.append(True)

    registrar._remove_registration = _remove_registration  # type: ignore[method-assign]

    await registrar.stop()

    assert removed == [True]
