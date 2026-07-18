from __future__ import annotations

import asyncio

import pytest

from ati_shared_sdk.common.broker_switch import (
    BrokerSwitchBlocker,
    BrokerSwitchStatus,
    BrokerSwitchStoreError,
)
from src.server.broker_switch import (
    BrokerAdapterSwitchOrchestrator,
    HttpBrokerSwitchControl,
)


class _Store:
    def __init__(self) -> None:
        self.selection = "sim"
        self.gate = None
        self.operations = {}
        self.current = None
        self.lock = None
        self.idempotency = {}

    async def read_selection(self): return self.selection
    async def acquire_lock(self, token):
        if self.lock is not None: return False
        self.lock = token; return True
    async def release_lock(self, token):
        if self.lock != token: return False
        self.lock = None; return True
    async def renew_lock(self, token): return self.lock == token
    async def create_gate(self, gate):
        if self.gate is not None: return False
        self.gate = dict(gate); return True
    async def read_gate(self): return self.gate
    async def clear_gate(self, operation_id):
        if self.gate and self.gate["operation_id"] != operation_id: return False
        self.gate = None; return True
    async def save_operation(self, operation):
        self.operations[operation.operation_id] = operation
        self.current = operation.operation_id
    async def get_operation(self, operation_id): return self.operations.get(operation_id)
    async def get_current_operation(self): return self.operations.get(self.current)
    async def compare_and_set_selection(self, previous, target):
        if self.selection != previous: return False
        self.selection = target; return True
    async def claim_idempotency(self, key, target, operation_id):
        if key not in self.idempotency:
            self.idempotency[key] = (operation_id, target)
            return True, operation_id, target
        existing = self.idempotency[key]
        return False, existing[0], existing[1]
    async def release_idempotency(self, key, target, operation_id):
        if self.idempotency.get(key) != (operation_id, target): return False
        self.idempotency.pop(key, None); return True


class _Control:
    def __init__(
        self,
        *,
        blockers=None,
        fail_target=False,
        fail_rollback=False,
        fail_target_restart=False,
        fail_refresh_once=False,
    ) -> None:
        self.blockers = list(blockers or [])
        self.fail_target = fail_target
        self.fail_rollback = fail_rollback
        self.fail_target_restart = fail_target_restart
        self.fail_refresh_once = fail_refresh_once
        self.restarts = []
        self.verified = []
        self.refreshes = 0

    async def profiles(self):
        return {
            "active_profile_id": "sim",
            "profiles": [
                {"profile_id": "sim", "enabled": True, "installed": True, "configured": True},
                {"profile_id": "alpaca_paper", "enabled": True, "installed": True, "configured": True},
            ],
        }
    async def current_preflight(self, expected): return list(self.blockers)
    async def validate_target(self, target):
        return {
            "valid": True,
            "manifest": {"adapter_id": target, "protocol_version": "1.0"},
            "connection": {"connected": True},
            "open_orders": [],
            "positions": [],
        }
    async def restart(self, service):
        self.restarts.append(service)
        if self.fail_target_restart and len(self.restarts) == 1:
            raise RuntimeError("target restart failed")
    async def verify_adapter(self, expected):
        self.verified.append(expected)
        if expected == "alpaca_paper" and self.fail_target:
            raise RuntimeError("target failed")
        if expected == "sim" and self.fail_rollback:
            raise RuntimeError("rollback failed")
    async def refresh_dependents(self):
        self.refreshes += 1
        if self.fail_refresh_once and self.refreshes == 1:
            raise RuntimeError("dependent refresh failed")


async def _wait_terminal(store: _Store, operation_id: str, orchestrator=None):
    for _ in range(100):
        operation = store.operations[operation_id]
        if operation.status.terminal:
            task = orchestrator._tasks.get(operation_id) if orchestrator else None  # noqa: SLF001
            if task is not None:
                await task
            return operation
        await asyncio.sleep(0)
    raise AssertionError("operation did not reach terminal state")


@pytest.mark.asyncio
async def test_switch_success_is_serialized_and_releases_gate() -> None:
    store, control, events = _Store(), _Control(), []
    orchestrator = BrokerAdapterSwitchOrchestrator(
        store=store,
        control=control,
        publish=lambda event, payload: _capture(events, event, payload),
    )
    operation, started = await orchestrator.activate(
        target="alpaca_paper", idempotency_key="idem-1", actor="test", correlation_id="corr-1"
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)
    assert started is True
    assert terminal.status is BrokerSwitchStatus.COMPLETED
    assert store.selection == "alpaca_paper"
    assert store.gate is None
    assert control.restarts == ["broker-runner"]
    assert control.verified == ["alpaca_paper"]
    assert [item[0] for item in events][-1] == "broker.adapter.changed"


@pytest.mark.asyncio
async def test_preflight_blocker_never_writes_selection_or_restarts() -> None:
    blocker = BrokerSwitchBlocker(
        code="broker_switch_positions_present", source="account", message="position"
    )
    store, control = _Store(), _Control(blockers=[blocker])
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)
    operation, _ = await orchestrator.activate(
        target="alpaca_paper", idempotency_key="idem-2", actor="test", correlation_id="corr-2"
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)
    assert terminal.status is BrokerSwitchStatus.BLOCKED
    assert store.selection == "sim"
    assert store.gate is None
    assert control.restarts == []


@pytest.mark.asyncio
async def test_first_switch_initializes_missing_selection_from_active_profile() -> None:
    store, control = _Store(), _Control()
    store.selection = None
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    operation, started = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="idem-first-switch",
        actor="test",
        correlation_id="corr-first-switch",
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)

    assert started is True
    assert operation.previous_adapter_id == "sim"
    assert terminal.status is BrokerSwitchStatus.COMPLETED
    assert store.selection == "alpaca_paper"


@pytest.mark.asyncio
async def test_authorized_current_position_override_keeps_other_blockers() -> None:
    current_position = BrokerSwitchBlocker(
        code="broker_switch_positions_present",
        source="current-broker",
        message="position",
    )
    account_position = BrokerSwitchBlocker(
        code="broker_switch_positions_present",
        source="account",
        message="position",
    )
    store, control = _Store(), _Control(
        blockers=[current_position, account_position]
    )
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    operation, _ = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="idem-position-override",
        actor="test",
        correlation_id="corr-position-override",
        authorized_overrides=("current_positions",),
        override_reason="market closed; approved switch test",
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)

    assert terminal.status is BrokerSwitchStatus.COMPLETED
    assert terminal.authorized_overrides == ["current_positions"]
    assert terminal.override_reason == "market closed; approved switch test"


@pytest.mark.asyncio
async def test_dependent_refresh_waits_for_service_startup() -> None:
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://runner",
        watchdog_url="http://watchdog",
        service_urls={service: f"http://{service}" for service in (
            "account", "orders", "market-data", "risk", "strategy", "strategy-spec"
        )},
    )
    restarts: list[str] = []
    attempts: dict[str, int] = {}

    async def restart(service: str) -> None:
        restarts.append(service)

    async def health(service: str):
        attempts[service] = attempts.get(service, 0) + 1
        if attempts[service] == 1:
            raise ConnectionError("service is still starting")
        return []

    control.restart = restart  # type: ignore[method-assign]
    control._health_blockers = health  # type: ignore[method-assign]

    await control.refresh_dependents()

    assert restarts == [
        "account", "orders", "market-data", "risk", "strategy", "strategy-spec"
    ]
    assert all(value == 2 for value in attempts.values())


@pytest.mark.asyncio
async def test_market_data_degraded_is_accepted_only_when_idle_and_core_dependencies_are_healthy() -> None:
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://runner",
        watchdog_url="http://watchdog",
        service_urls={"market-data": "http://market-data"},
    )

    async def idle_degraded(_url: str, **_kwargs):
        return {
            "status": "degraded",
            "dependencies": {"provider": True, "indexer": True, "streams": True, "ib": False},
            "upstream": {"active_subscription_count": 0},
        }

    control._get = idle_degraded  # type: ignore[method-assign]
    assert await control._health_blockers("market-data") == []

    async def active_degraded(_url: str, **_kwargs):
        return {
            "status": "degraded",
            "dependencies": {"provider": True, "indexer": True, "streams": True, "ib": False},
            "upstream": {"active_subscription_count": 1},
        }

    control._get = active_degraded  # type: ignore[method-assign]
    blockers = await control._health_blockers("market-data")
    assert [item.code for item in blockers] == ["broker_switch_preflight_unavailable"]


@pytest.mark.asyncio
async def test_target_failure_rolls_back_only_to_previous_adapter() -> None:
    store, control = _Store(), _Control(fail_target=True)
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)
    operation, _ = await orchestrator.activate(
        target="alpaca_paper", idempotency_key="idem-3", actor="test", correlation_id="corr-3"
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)
    assert terminal.status is BrokerSwitchStatus.FAILED_ROLLED_BACK
    assert store.selection == "sim"
    assert control.verified == ["alpaca_paper", "sim"]
    assert store.gate is None


@pytest.mark.asyncio
async def test_target_restart_failure_rolls_back_to_previous_adapter() -> None:
    store, control = _Store(), _Control(fail_target_restart=True)
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)
    operation, _ = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="idem-target-restart-failure",
        actor="test",
        correlation_id="corr-target-restart-failure",
    )

    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)

    assert terminal.status is BrokerSwitchStatus.FAILED_ROLLED_BACK
    assert terminal.error_message == "target restart failed"
    assert store.selection == "sim"
    assert store.gate is None


@pytest.mark.asyncio
async def test_dependent_refresh_failure_rolls_back_to_previous_adapter() -> None:
    store, control = _Store(), _Control(fail_refresh_once=True)
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)
    operation, _ = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="idem-dependent-refresh-failure",
        actor="test",
        correlation_id="corr-dependent-refresh-failure",
    )

    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)

    assert terminal.status is BrokerSwitchStatus.FAILED_ROLLED_BACK
    assert terminal.error_message == "dependent refresh failed"
    assert store.selection == "sim"
    assert control.refreshes == 2
    assert store.gate is None


@pytest.mark.asyncio
async def test_lost_lock_lease_fails_closed_and_rolls_back() -> None:
    class _YieldingControl(_Control):
        async def profiles(self):
            await asyncio.sleep(0)
            return await super().profiles()

    store, control = _Store(), _YieldingControl()
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    async def lose_lease(_token, lease_lost):
        lease_lost.set()

    orchestrator._renew_lock = lose_lease  # type: ignore[method-assign]  # noqa: SLF001
    operation, _ = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="idem-lease-lost",
        actor="test",
        correlation_id="corr-lease-lost",
    )

    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)

    assert terminal.status is BrokerSwitchStatus.FAILED_ROLLED_BACK
    assert terminal.error_code == "broker_switch_in_progress"
    assert store.selection == "sim"
    assert store.gate is None


@pytest.mark.asyncio
async def test_selection_store_unavailable_fails_before_gate_or_restart() -> None:
    class _UnavailableStore(_Store):
        async def read_selection(self):
            raise BrokerSwitchStoreError(
                "broker_switch_store_unavailable", "selection store unavailable"
            )

    store, control = _UnavailableStore(), _Control()
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    with pytest.raises(BrokerSwitchStoreError, match="selection store unavailable"):
        await orchestrator.activate(
            target="alpaca_paper",
            idempotency_key="idem-store-unavailable",
            actor="test",
            correlation_id="corr-store-unavailable",
        )

    assert store.gate is None
    assert store.operations == {}
    assert control.restarts == []


@pytest.mark.asyncio
async def test_rollback_failure_keeps_gate_for_manual_intervention() -> None:
    store, control = _Store(), _Control(fail_target=True, fail_rollback=True)
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)
    operation, _ = await orchestrator.activate(
        target="alpaca_paper", idempotency_key="idem-4", actor="test", correlation_id="corr-4"
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)
    assert terminal.status is BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION
    assert store.selection == "sim"
    assert store.gate["operation_id"] == operation.operation_id
    assert terminal.error_code == "broker_switch_rollback_failed"


@pytest.mark.asyncio
async def test_manual_intervention_recover_rolls_back_and_clears_gate() -> None:
    store, control = _Store(), _Control(fail_target=True, fail_rollback=True)
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)
    operation, _ = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="idem-recover",
        actor="test",
        correlation_id="corr-recover",
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)
    assert terminal.status is BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION

    control.fail_target = False
    control.fail_rollback = False
    recovered = await orchestrator.recover(operation.operation_id)

    assert recovered.status is BrokerSwitchStatus.FAILED_ROLLED_BACK
    assert recovered.recovery == {"completed": True}
    assert store.selection == "sim"
    assert store.gate is None


@pytest.mark.asyncio
async def test_same_idempotency_key_returns_original_operation() -> None:
    store, control = _Store(), _Control(
        blockers=[
            BrokerSwitchBlocker(
                code="broker_switch_strategy_running",
                source="strategy",
                message="running",
            )
        ]
    )
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)
    original, _ = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="idem-repeat",
        actor="test",
        correlation_id="corr-repeat",
    )
    await _wait_terminal(store, original.operation_id, orchestrator)

    repeated, started = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="idem-repeat",
        actor="test",
        correlation_id="corr-repeat-2",
    )

    assert started is False
    assert repeated.operation_id == original.operation_id


async def _capture(events, event, payload):
    events.append((event, dict(payload)))
