from __future__ import annotations

import json

import pytest

from ati_shared_sdk.common.broker_switch import (
    BrokerSwitchGateError,
    BrokerSwitchGateReader,
    BrokerSwitchOperation,
    BrokerSwitchStore,
)


class _Pipeline:
    def __init__(self, redis: "_Redis") -> None:
        self.redis = redis
        self.commands: list[tuple[str, tuple, dict]] = []

    def set(self, *args, **kwargs):
        self.commands.append(("set", args, kwargs))
        return self

    async def execute(self):
        return [await getattr(self.redis, name)(*args, **kwargs) for name, args, kwargs in self.commands]


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get(self, key: str):
        return self.values.get(key)

    async def set(self, key: str, value, *, nx=False, px=None, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = str(value)
        return True

    async def eval(self, script: str, _count: int, key: str, *args):
        if "pexpire" in script:
            return int(self.values.get(key) == str(args[0]))
        if "del" in script:
            if self.values.get(key) == str(args[0]):
                self.values.pop(key, None)
                return 1
            return 0
        previous, target = str(args[0]), str(args[1])
        current = self.values.get(key)
        if (current is None and not previous) or current == previous:
            self.values[key] = target
            return 1
        return 0

    def pipeline(self, *, transaction=True):
        return _Pipeline(self)


class _Manager:
    def __init__(self, redis: _Redis | None = None, *, error: Exception | None = None) -> None:
        self.redis = redis or _Redis()
        self.error = error

    async def get_client(self):
        if self.error:
            raise self.error
        return self.redis


@pytest.mark.asyncio
async def test_store_enforces_lock_gate_cas_and_idempotency() -> None:
    manager = _Manager()
    store = BrokerSwitchStore(manager)
    assert await store.acquire_lock("owner-1") is True
    assert await store.acquire_lock("owner-2") is False
    assert await store.renew_lock("owner-2") is False
    assert await store.renew_lock("owner-1") is True

    assert await store.compare_and_set_selection(None, "sim") is True
    assert await store.compare_and_set_selection("ibkr_paper", "alpaca_paper") is False
    assert await store.compare_and_set_selection("sim", "alpaca_paper") is True

    assert await store.read_execution_mode("projectx_topstep") is None
    assert await store.compare_and_set_execution_mode(
        "projectx_topstep", None, "dry_run"
    ) is True
    assert await store.read_execution_mode("projectx_topstep") == "dry_run"
    assert await store.compare_and_set_execution_mode(
        "projectx_topstep", None, "read_only"
    ) is False
    assert await store.compare_and_set_execution_mode(
        "projectx_topstep", "dry_run", "read_only"
    ) is True
    assert await store.compare_and_delete_execution_mode(
        "projectx_topstep", "dry_run"
    ) is False
    assert await store.compare_and_delete_execution_mode(
        "projectx_topstep", "read_only"
    ) is True

    gate = {"operation_id": "op-1", "correlation_id": "corr-1"}
    assert await store.create_gate(gate) is True
    assert await store.create_gate(gate) is False
    assert await store.clear_gate("op-2") is False
    assert await store.clear_gate("op-1") is True

    created, operation_id, target = await store.claim_idempotency("key-1", "sim", "op-1")
    assert (created, operation_id, target) == (True, "op-1", "sim")
    created, operation_id, target = await store.claim_idempotency("key-1", "sim", "op-new")
    assert (created, operation_id, target) == (False, "op-1", "sim")
    assert await store.release_idempotency("key-1", "sim", "op-new") is False
    assert await store.release_idempotency("key-1", "sim", "op-1") is True
    assert await store.release_lock("owner-2") is False
    assert await store.release_lock("owner-1") is True


@pytest.mark.asyncio
async def test_operation_round_trip_and_gate_reader_fail_closed() -> None:
    manager = _Manager()
    store = BrokerSwitchStore(manager)
    operation = BrokerSwitchOperation.create(
        operation_id="op-2",
        previous_adapter_id="sim",
        target_adapter_id="alpaca_paper",
        actor="tester",
        correlation_id="corr-2",
        idempotency_key="key-2",
    )
    await store.save_operation(operation)
    restored = await store.get_current_operation()
    assert restored is not None
    assert restored.to_dict() == operation.to_dict()

    await manager.redis.set(
        store.keys.gate,
        json.dumps({"operation_id": "op-2", "correlation_id": "corr-2"}),
    )
    reader = BrokerSwitchGateReader(manager, enabled=True)
    with pytest.raises(BrokerSwitchGateError) as exc_info:
        await reader.ensure_side_effect_allowed()
    assert exc_info.value.code == "broker_adapter_switch_in_progress"
    assert exc_info.value.operation_id == "op-2"

    unavailable = BrokerSwitchGateReader(
        _Manager(error=RuntimeError("redis down")), enabled=True
    )
    with pytest.raises(BrokerSwitchGateError) as unavailable_error:
        await unavailable.ensure_side_effect_allowed()
    assert unavailable_error.value.code == "broker_adapter_switch_gate_unavailable"


@pytest.mark.asyncio
async def test_disabled_gate_reader_has_no_redis_dependency() -> None:
    reader = BrokerSwitchGateReader(None, enabled=False)
    await reader.ensure_side_effect_allowed()
