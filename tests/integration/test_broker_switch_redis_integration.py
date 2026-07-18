from __future__ import annotations

import os
from uuid import uuid4

import pytest

from ati_shared_sdk.common.broker_switch import BrokerSwitchStore, BrokerSwitchStoreKeys
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.settings import RedisSettings


@pytest.mark.asyncio
async def test_real_redis_lock_gate_and_selection_cas() -> None:
    port_raw = os.environ.get("BROKER_SWITCH_TEST_REDIS_PORT")
    if not port_raw:
        pytest.skip("BROKER_SWITCH_TEST_REDIS_PORT is not configured")
    prefix = f"test:broker-switch:{uuid4().hex}"
    keys = BrokerSwitchStoreKeys(
        selection=f"{prefix}:selection",
        lock=f"{prefix}:lock",
        gate=f"{prefix}:gate",
        current=f"{prefix}:current",
        operation_prefix=f"{prefix}:operation:",
        idempotency_prefix=f"{prefix}:idempotency:",
    )
    manager = RedisClientManager(
        RedisSettings(
            host="127.0.0.1",
            port=int(port_raw),
            db=0,
            retry_retries=1,
        )
    )
    store = BrokerSwitchStore(manager, keys=keys, lock_ttl_ms=5_000)
    try:
        assert await store.acquire_lock("owner-a") is True
        assert await store.acquire_lock("owner-b") is False
        assert await store.compare_and_set_selection(None, "sim") is True
        assert await store.compare_and_set_selection("sim", "alpaca_paper") is True
        assert await store.create_gate({"operation_id": "op-real"}) is True
        assert (await store.read_gate())["operation_id"] == "op-real"
        assert await store.clear_gate("op-real") is True
        assert await store.release_lock("owner-a") is True
    finally:
        client = await manager.get_client()
        async for key in client.scan_iter(match=f"{prefix}*"):
            await client.delete(key)
        await manager.close()
