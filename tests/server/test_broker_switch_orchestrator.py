from __future__ import annotations

# ruff: noqa: E701, E702 - compact test doubles predate the Screener additions.

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from ati_shared_sdk.common.broker_switch import (
    BrokerSwitchBlocker,
    BrokerSwitchStatus,
    BrokerSwitchStoreError,
)
from src.server.broker_switch import (
    BrokerAdapterSwitchOrchestrator,
    BrokerSwitchConflict,
    HttpBrokerSwitchControl,
    _profile_blockers,
    _target_probe_blockers,
    build_perpetual_safety_summary,
)


class _Store:
    def __init__(self) -> None:
        self.selection = "sim"
        self.gate = None
        self.operations = {}
        self.current = None
        self.lock = None
        self.idempotency = {}
        self.execution_modes = {}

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
    async def read_execution_mode(self, profile_id):
        return self.execution_modes.get(profile_id)
    async def compare_and_set_execution_mode(self, profile_id, previous, target):
        if self.execution_modes.get(profile_id) != previous: return False
        self.execution_modes[profile_id] = target; return True
    async def compare_and_delete_execution_mode(self, profile_id, expected):
        if self.execution_modes.get(profile_id) != expected: return False
        self.execution_modes.pop(profile_id, None); return True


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
        self.risk_resets = 0
        self.risk_reset_targets = []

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
    async def reset_account_risk_state(self, target_adapter_id):
        self.risk_resets += 1
        self.risk_reset_targets.append(target_adapter_id)
    async def refresh_dependents(self):
        self.refreshes += 1
        if self.fail_refresh_once and self.refreshes == 1:
            raise RuntimeError("dependent refresh failed")


class _ModeControl(_Control):
    def __init__(self, *, fail_refresh_once=False) -> None:
        super().__init__(fail_refresh_once=fail_refresh_once)
        self.mode = "dry_run"
        self.validated_modes = []
        self.provider_confirmations = []
        self.verified_modes = []
        self.provider_state = {"armed": False, "killSwitch": True}

    async def profiles(self):
        return {
            "active_profile_id": "projectx_topstep",
            "profiles": [
                {
                    "profile_id": "projectx_topstep",
                    "enabled": True,
                    "installed": True,
                    "configured": True,
                    "execution_mode": self.mode,
                }
            ],
        }

    async def validate_execution_mode(
        self, profile_id, target_mode, *, provider_activation_confirmation=None
    ):
        self.validated_modes.append((profile_id, target_mode))
        self.provider_confirmations.append(provider_activation_confirmation)
        return {"valid": True}

    async def provider_status(self):
        return dict(self.provider_state)

    async def verify_execution_mode(self, profile_id, expected_mode):
        self.verified_modes.append((profile_id, expected_mode))
        self.mode = expected_mode


@pytest.mark.parametrize('execution_target,market_target,paper_only', [('okx-perpetual-demo-paper-1','okx-perpetual-demo-market-1',True),('third-execution-live','third-market',False)])
def test_perpetual_safety_summary_is_small_target_scoped_and_secret_free(execution_target,market_target,paper_only) -> None:
    now = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)
    timestamp = now.isoformat().replace("+00:00", "Z")
    summary = build_perpetual_safety_summary(
        manifest={
            "capabilities": {
                "native": {
                    "paperOnly": paper_only,
                    "executionTargets": {
                        "CRYPTO_PERPETUAL": execution_target
                    },
                    "marketDataTargets": {
                        "CRYPTO_PERPETUAL": market_target
                    },
                    "perpetualPolicy": {
                        "positionMode": "ONE_WAY",
                        "marginMode": "ISOLATED",
                        "fixedLeverage": 2,
                    },
                }
            }
        },
        connection={
            "diagnostics": {
                "contexts": {
                    "CRYPTO_PERPETUAL": {
                        "state": "trading_ready",
                        "reconciliationReady": True,
                    }
                }
            }
        },
        market_rows=[
            {
                "instrumentId": "crypto-perpetual:BTC-USDT:USDT:OKX",
                "marketDataTargetId": market_target,
                "objectType": kind,
                "availableAt": timestamp,
                "payload": (
                    {"fundingRateDecimal": "0.0001"}
                    if kind == "funding"
                    else {}
                ),
            }
            for kind in ("mark", "index", "funding")
        ],
        risk_rows=[
            {
                "instrumentId": "crypto-perpetual:BTC-USDT:USDT:OKX",
                "executionTargetId": execution_target,
                "signedContractsDecimal": "10",
                "markNotionalDecimal": "600",
                "liquidationDistanceDecimal": "0.5",
            }
        ],
        evaluated_at=now,
    )

    assert summary == {
        "paperOnly": paper_only,
        "executionTargetId": execution_target,
        "marketDataTargetId": market_target,
        "positionMode": "ONE_WAY",
        "marginMode": "ISOLATED",
        "leverageDecimal": "2",
        "readiness": "trading_ready",
        "reconciliationReady": True,
        "markAgeSeconds": 0.0,
        "indexAgeSeconds": 0.0,
        "fundingAgeSeconds": 0.0,
        "minimumLiquidationDistanceDecimal": "0.5",
        "fundingExposureDecimal": "-0.06",
    }
    assert "account" not in str(summary).lower()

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


def test_target_probe_timeout_is_independent_and_fails_fast() -> None:
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://broker-runner",
        watchdog_url="http://watchdog",
        service_urls={},
        timeout=45.0,
    )

    assert control.timeout == 45.0
    assert control.target_probe_timeout == 8.0
    assert control.crypto_target_probe_timeout == 45.0


@pytest.mark.asyncio
@pytest.mark.parametrize('adapter_id', ['ccxt_crypto','third_provider'])
async def test_crypto_target_probe_uses_cold_start_budget(monkeypatch, adapter_id) -> None:
    observed: dict[str, float] = {}

    class _Response:
        status_code = 200

        def json(self):
            return {"valid": True}

    class _Client:
        def __init__(self, *, timeout):
            observed["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _url):
            return _Response()

    monkeypatch.setattr("src.server.broker_switch.httpx.AsyncClient", _Client)
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://broker-runner",
        watchdog_url="http://watchdog",
        service_urls={},
    )

    control.profiles = AsyncMock(return_value={'profiles':[dict(profile_id=adapter_id,validation_timeout_seconds=45)]})
    assert await control.validate_target(adapter_id) == {"valid": True}
    assert observed["timeout"] == 45.0


@pytest.mark.asyncio
async def test_target_probe_timeout_is_a_structured_validation_blocker(
    monkeypatch,
) -> None:
    class _Client:
        def __init__(self, *, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, _url):
            raise httpx.ReadTimeout("read timed out")

    monkeypatch.setattr("src.server.broker_switch.httpx.AsyncClient", _Client)
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://broker-runner",
        watchdog_url="http://watchdog",
        service_urls={},
    )

    control.profiles = AsyncMock(return_value={'profiles':[dict(profile_id='ccxt_crypto',validation_timeout_seconds=45)]})
    result = await control.validate_target("ccxt_crypto")

    assert result == {
        "valid": False,
        "error": {
            "code": "broker_switch_target_probe_timeout",
            "message": "Target broker read-only probe exceeded 45 seconds",
        },
    }


@pytest.mark.asyncio
async def test_validate_reports_full_switch_preflight_with_counts() -> None:
    store = _Store()
    control = _Control(
        blockers=[
            BrokerSwitchBlocker(
                code="broker_switch_deployment_running",
                source="strategy-spec",
                message="Strategy Spec deployments are running",
                details={"count": 1},
            )
        ]
    )
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    result = await orchestrator.validate("alpaca_paper")

    assert result["valid"] is False
    assert result["blockers"] == [
        {
            "code": "broker_switch_deployment_running",
            "source": "strategy-spec",
            "message": "Strategy Spec deployments are running",
            "details": {"count": 1},
        }
    ]


@pytest.mark.asyncio
async def test_validate_passes_when_target_and_full_preflight_are_ready() -> None:
    store, control = _Store(), _Control()
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    result = await orchestrator.validate("alpaca_paper")

    assert result == {
        "adapter_id": "alpaca_paper",
        "valid": True,
        "blockers": [],
    }


def test_target_probe_connection_failure_is_diagnostic_not_a_blocker() -> None:
    blockers = _target_probe_blockers(
        {
            "valid": False,
            "error": {
                "code": "broker_connection_error",
                "message": "OKX Demo load_markets request failed",
            },
        }
    )

    assert blockers == []


def test_target_probe_does_not_block_non_zero_asset_holdings() -> None:
    blockers = _target_probe_blockers(
        {
            "valid": True,
            "manifest": {"adapter_id": "any", "protocol_version": "1.0"},
            "connection": {"connected": True},
            "open_orders": [],
            "positions": [{"symbol": "BTC/USDT", "position": 1}],
        }
    )

    assert blockers == []


def test_database_profile_selection_only_requires_local_configuration() -> None:
    base = {
        "profile_id": "alpaca_a",
        "enabled": True,
        "installed": True,
        "configured": True,
        "lifecycle_status": "ready",
        "current_broker_account_id": "account-a",
    }
    assert _profile_blockers({**base, "current_broker_account_id": None}, "alpaca_a") == []
    assert _profile_blockers(
        {
            **base,
            "fund_state": {
                "quality": "stale",
                "broker_observed_at": datetime.now(UTC).isoformat(),
            },
        },
        "alpaca_a",
    ) == []
    assert _profile_blockers(
        {
            **base,
            "fund_state": {
                "quality": "good",
                "broker_observed_at": datetime.now(UTC).isoformat(),
            },
        },
        "alpaca_a",
    ) == []


@pytest.mark.asyncio
async def test_switch_completes_when_target_connection_probe_fails() -> None:
    store = _Store()

    class _DisconnectedTargetControl(_Control):
        async def validate_target(self, target):
            return {
                "valid": False,
                "error": {
                    "code": "broker_connection_error",
                    "message": "Provider is offline",
                },
            }

    control = _DisconnectedTargetControl()
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    validation = await orchestrator.validate("alpaca_paper")
    operation, _ = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="offline-target",
        actor="test",
        correlation_id="offline-target",
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)

    assert validation["valid"] is True
    assert validation["blockers"] == []
    assert terminal.status is BrokerSwitchStatus.COMPLETED
    assert store.selection == "alpaca_paper"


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
    assert control.risk_resets == 1
    assert control.risk_reset_targets == ["alpaca_paper"]
    assert [item[0] for item in events][-1] == "broker.adapter.changed"


@pytest.mark.asyncio
async def test_switch_resets_account_risk_state_before_selection_changes() -> None:
    store = _Store()

    class _OrderingControl(_Control):
        async def reset_account_risk_state(self, target_adapter_id):
            assert store.selection == "sim"
            await super().reset_account_risk_state(target_adapter_id)

    control = _OrderingControl()
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)
    operation, _ = await orchestrator.activate(
        target="alpaca_paper",
        idempotency_key="idem-risk-reset-order",
        actor="test",
        correlation_id="corr-risk-reset-order",
    )

    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)

    assert terminal.status is BrokerSwitchStatus.COMPLETED
    assert control.risk_resets == 1
    assert store.selection == "alpaca_paper"


@pytest.mark.asyncio
async def test_projectx_execution_mode_change_is_gated_persisted_and_verified() -> None:
    store, control, events = _Store(), _ModeControl(), []
    store.selection = "projectx_topstep"
    orchestrator = BrokerAdapterSwitchOrchestrator(
        store=store,
        control=control,
        publish=lambda event, payload: _capture(events, event, payload),
    )

    result = await orchestrator.change_execution_mode(
        profile_id="projectx_topstep",
        target_mode="read_only",
        actor="tester",
        correlation_id="corr-mode-1",
    )

    assert result["status"] == "completed"
    assert result["execution_mode"] == "read_only"
    assert store.execution_modes == {"projectx_topstep": "read_only"}
    assert store.gate is None
    assert store.lock is None
    assert control.validated_modes == [("projectx_topstep", "read_only")]
    assert control.verified_modes == [("projectx_topstep", "read_only")]
    assert control.restarts == ["broker-runner"]
    assert events[-1][0] == "broker.execution_mode.changed"


@pytest.mark.asyncio
@pytest.mark.parametrize('adapter_type', ['projectx_topstep','third_provider'])
async def test_database_projectx_profile_instance_can_change_execution_mode(adapter_type) -> None:
    class _DatabaseModeControl(_ModeControl):
        async def profiles(self):
            return {
                "active_profile_id": "projectx_eval_a",
                "profiles": [
                    {
                        "profile_id": "projectx_eval_a",
                        "adapter_type": adapter_type,
                        "enabled": True,
                        "installed": True,
                        "configured": True,
                        "execution_mode": self.mode,
                    }
                ],
            }

    store, control = _Store(), _DatabaseModeControl()
    store.selection = "projectx_eval_a"
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    result = await orchestrator.change_execution_mode(
        profile_id="projectx_eval_a",
        target_mode="read_only",
        actor="tester",
        correlation_id="corr-db-mode",
    )

    assert result["status"] == "completed"
    assert store.execution_modes == {"projectx_eval_a": "read_only"}
    assert control.validated_modes == [("projectx_eval_a", "read_only")]


@pytest.mark.asyncio
async def test_adapter_without_execution_mode_capability_cannot_change_mode() -> None:
    class _AlpacaControl(_ModeControl):
        async def profiles(self):
            return {
                "active_profile_id": "alpaca_a",
                "profiles": [
                    {
                        "profile_id": "alpaca_a",
                        "adapter_type": "alpaca_paper",
                        "enabled": True,
                        "installed": True,
                        "configured": True,
                        "execution_mode": None,
                    }
                ],
            }

    store, control = _Store(), _AlpacaControl()
    store.selection = "alpaca_a"
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    with pytest.raises(BrokerSwitchConflict) as exc_info:
        await orchestrator.change_execution_mode(
            profile_id="alpaca_a",
            target_mode="read_only",
            actor="tester",
            correlation_id="corr-alpaca-mode",
        )

    assert exc_info.value.code == "broker_execution_mode_profile_unsupported"


@pytest.mark.asyncio
async def test_projectx_execution_mode_failure_restores_env_default() -> None:
    store, control = _Store(), _ModeControl(fail_refresh_once=True)
    store.selection = "projectx_topstep"
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    with pytest.raises(Exception) as exc_info:
        await orchestrator.change_execution_mode(
            profile_id="projectx_topstep",
            target_mode="read_only",
            actor="tester",
            correlation_id="corr-mode-2",
        )

    assert getattr(exc_info.value, "code", None) == "broker_execution_mode_change_failed"
    assert store.execution_modes == {}
    assert store.gate is None
    assert store.lock is None
    assert control.restarts == ["broker-runner", "broker-runner"]
    assert control.verified_modes == [
        ("projectx_topstep", "read_only"),
        ("projectx_topstep", "dry_run"),
    ]


@pytest.mark.asyncio
async def test_projectx_execution_mode_conflict_after_staging_is_rolled_back() -> None:
    class _ConflictControl(_ModeControl):
        async def verify_execution_mode(self, profile_id, expected_mode):
            if expected_mode == "read_only":
                raise BrokerSwitchConflict(
                    "broker_execution_mode_target_not_ready",
                    "target mode changed during restart",
                )
            await super().verify_execution_mode(profile_id, expected_mode)

    store, control = _Store(), _ConflictControl()
    store.selection = "projectx_topstep"
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    with pytest.raises(BrokerSwitchConflict) as exc_info:
        await orchestrator.change_execution_mode(
            profile_id="projectx_topstep",
            target_mode="read_only",
            actor="tester",
            correlation_id="corr-mode-conflict",
        )

    assert exc_info.value.code == "broker_execution_mode_change_failed"
    assert store.execution_modes == {}
    assert store.gate is None
    assert store.lock is None
    assert control.restarts == ["broker-runner", "broker-runner"]
    assert control.verified_modes == [("projectx_topstep", "dry_run")]


@pytest.mark.asyncio
async def test_projectx_provider_mode_requires_separate_scope_and_starts_disarmed() -> None:
    store, control = _Store(), _ModeControl()
    store.selection = "projectx_topstep"
    control.mode = "read_only"
    confirmation = {
        "account": "TOPSTEP-123",
        "contractId": "CON.F.US.MNQ.U26",
        "templateHash": "sha256:test",
        "quantity": 1,
        "localDeviceId": "mac-mini-local-1",
        "confirm": True,
    }
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    result = await orchestrator.change_execution_mode(
        profile_id="projectx_topstep",
        target_mode="provider_api",
        actor="tester",
        correlation_id="corr-provider-mode",
        allow_provider_api=True,
        provider_activation_confirmation=confirmation,
    )

    assert result["execution_mode"] == "provider_api"
    assert store.execution_modes["projectx_topstep"] == "provider_api"
    assert control.provider_confirmations == [confirmation]
    assert control.verified_modes == [("projectx_topstep", "provider_api")]


@pytest.mark.asyncio
async def test_projectx_provider_mode_cannot_exit_while_armed() -> None:
    store, control = _Store(), _ModeControl()
    store.selection = "projectx_topstep"
    store.execution_modes["projectx_topstep"] = "provider_api"
    control.mode = "provider_api"
    control.provider_state = {"armed": True, "killSwitch": False}
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    with pytest.raises(Exception) as exc_info:
        await orchestrator.change_execution_mode(
            profile_id="projectx_topstep",
            target_mode="read_only",
            actor="tester",
            correlation_id="corr-provider-exit",
            allow_provider_api=True,
        )

    assert getattr(exc_info.value, "code", None) == "broker_provider_deactivation_not_safe"
    assert control.restarts == []


@pytest.mark.asyncio
async def test_execution_mode_manual_intervention_keeps_gate_until_controlled_recovery() -> None:
    class _ManualRecoveryControl(_ModeControl):
        def __init__(self) -> None:
            super().__init__(fail_refresh_once=True)
            self.fail_previous_verify = True

        async def verify_execution_mode(self, profile_id, expected_mode):
            if expected_mode == "dry_run" and self.fail_previous_verify:
                raise RuntimeError("previous mode is not ready")
            await super().verify_execution_mode(profile_id, expected_mode)

    store, control = _Store(), _ManualRecoveryControl()
    store.selection = "projectx_topstep"
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)

    with pytest.raises(Exception) as exc_info:
        await orchestrator.change_execution_mode(
            profile_id="projectx_topstep",
            target_mode="read_only",
            actor="tester",
            correlation_id="corr-manual-mode",
        )

    assert getattr(exc_info.value, "code", None) == "broker_execution_mode_manual_intervention"
    assert store.gate is not None
    operation_id = store.gate["operation_id"]
    control.fail_previous_verify = False

    result = await orchestrator.recover_execution_mode(operation_id)

    assert result["status"] == "recovered"
    assert result["execution_mode"] == "dry_run"
    assert store.gate is None
    assert store.execution_modes == {}


@pytest.mark.asyncio
async def test_preflight_blocker_never_writes_selection_or_restarts() -> None:
    blocker = BrokerSwitchBlocker(
        code="broker_switch_strategy_running", source="strategy", message="running"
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
async def test_current_position_holdings_do_not_require_an_override() -> None:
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
        override_reason="legacy position override",
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)

    assert terminal.status is BrokerSwitchStatus.COMPLETED
    assert terminal.authorized_overrides == []
    assert terminal.override_reason is None


@pytest.mark.asyncio
async def test_dependent_refresh_waits_for_service_startup() -> None:
    from tests.orders.test_options_journal_push import Signals
    signals = Signals()
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://runner",
        watchdog_url="http://watchdog",
        signals=signals,
        service_urls={service: f"http://{service}" for service in (
            "account", "orders", "market-data", "risk", "strategy-spec"
        )},
    )
    restarts: list[str] = []
    attempts: dict[str, int] = {}

    async def restart(service: str) -> None:
        restarts.append(service)

    async def health(service: str):
        attempts[service] = attempts.get(service, 0) + 1
        if attempts[service] == 1:
            signals.queue.put_nowait([('service.registry',service)])
            raise ConnectionError("service is still starting")
        return []

    control.restart = restart  # type: ignore[method-assign]
    control._health_blockers = health  # type: ignore[method-assign]

    await control.refresh_dependents()

    assert restarts == [
        "account", "orders", "market-data", "risk", "strategy-spec"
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
async def test_current_preflight_allows_switching_away_from_disconnected_provider() -> None:
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://runner",
        watchdog_url="http://watchdog",
        service_urls={service: f"http://{service}" for service in (
            "orders", "strategy", "strategy-spec", "risk"
        )},
    )

    async def fake_get(url: str, **_kwargs):
        if url.endswith("/broker/manifest"):
            return {"adapter_id": "ibkr_paper"}
        if url.endswith("/broker/connection"):
            return {"connected": False, "state": "disconnected"}
        if url.endswith("/broker/orders/open"):
            raise httpx.ReadTimeout("disconnected provider did not answer")
        if url.endswith("/broker/streams/status"):
            return {"active_stream_count": 0, "blocker": None}
        if "/orders" in url:
            return {"total": 0}
        if url.endswith("/strategies"):
            return {"strategies": []}
        if url.endswith("/spec/deployments"):
            return {"items": []}
        if url.endswith("/healthz"):
            return {"status": "ok"}
        raise AssertionError(url)

    control._get = fake_get  # type: ignore[method-assign]

    assert await control.current_preflight("ibkr_paper") == []


@pytest.mark.asyncio
async def test_current_preflight_blocks_unavailable_order_check_when_connected() -> None:
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://runner",
        watchdog_url="http://watchdog",
        service_urls={service: f"http://{service}" for service in (
            "orders", "strategy", "strategy-spec", "risk"
        )},
    )

    async def fake_get(url: str, **_kwargs):
        if url.endswith("/broker/manifest"):
            return {"adapter_id": "ibkr_paper"}
        if url.endswith("/broker/connection"):
            return {"connected": True, "state": "connected"}
        if url.endswith("/broker/orders/open"):
            raise httpx.ReadTimeout("connected provider did not answer")
        if url.endswith("/broker/streams/status"):
            return {"active_stream_count": 0, "blocker": None}
        if "/orders" in url:
            return {"total": 0}
        if url.endswith("/strategies"):
            return {"strategies": []}
        if url.endswith("/spec/deployments"):
            return {"items": []}
        if url.endswith("/healthz"):
            return {"status": "ok"}
        raise AssertionError(url)

    control._get = fake_get  # type: ignore[method-assign]

    blockers = await control.current_preflight("ibkr_paper")

    assert [item.code for item in blockers] == [
        "broker_switch_preflight_unavailable"
    ]
    assert blockers[0].source == "current-broker"


@pytest.mark.asyncio
async def test_current_preflight_rejects_active_screener_streams() -> None:
    control = HttpBrokerSwitchControl(
        broker_runner_url="http://runner",
        watchdog_url="http://watchdog",
        service_urls={service: f"http://{service}" for service in (
            "orders", "strategy", "strategy-spec", "risk"
        )},
    )

    async def fake_get(url: str, **_kwargs):
        if url.endswith("/readyz"):
            return {"status": "ready"}
        if url.endswith("/broker/manifest"):
            return {"adapter_id": "ibkr_paper"}
        if url.endswith("/broker/orders/open"):
            return []
        if url.endswith("/broker/streams/status"):
            return {
                "adapter_change_allowed": False,
                "blocker": {
                    "code": "broker_switch_screener_running",
                    "message": "Active Screener subscriptions must be stopped",
                    "details": {"count": 2},
                },
            }
        raise AssertionError(url)

    async def no_blockers():
        return []

    async def healthy(_service: str):
        return []

    control._get = fake_get  # type: ignore[method-assign]
    control._orders_blockers = no_blockers  # type: ignore[method-assign]
    control._strategy_blockers = no_blockers  # type: ignore[method-assign]
    control._deployment_blockers = no_blockers  # type: ignore[method-assign]
    control._health_blockers = healthy  # type: ignore[method-assign]

    blockers = await control.current_preflight("ibkr_paper")

    assert [item.code for item in blockers] == ["broker_switch_screener_running"]
    assert blockers[0].details == {"count": 2}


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


@pytest.mark.asyncio
async def test_switch_does_not_require_target_validation_or_account_verification() -> None:
    class UnverifiedControl(_Control):
        async def validate_target(self, target):
            raise AssertionError("Target validation must not be a prerequisite")

    store, control = _Store(), UnverifiedControl()
    orchestrator = BrokerAdapterSwitchOrchestrator(store=store, control=control)
    assert (await orchestrator.validate("alpaca_paper"))["valid"] is True
    operation, _ = await orchestrator.activate(
        target="alpaca_paper", idempotency_key="unverified-target", actor="test", correlation_id="unverified-target"
    )
    terminal = await _wait_terminal(store, operation.operation_id, orchestrator)
    assert terminal.status is BrokerSwitchStatus.COMPLETED
    assert store.selection == "alpaca_paper"


@pytest.mark.asyncio
async def test_perpetual_summary_http_queries_only_adapter_declared_targets():
    control = HttpBrokerSwitchControl(broker_runner_url='http://runner',watchdog_url='http://watchdog',service_urls={})
    manifest=dict(adapter_id='third_provider',environment='LIVE',capabilities=dict(native=dict(
        executionTargets={'CRYPTO_PERPETUAL':'custom-execution'},marketDataTargets={'CRYPTO_PERPETUAL':'custom-market'})))
    async def get(url, **kwargs):
        if url.endswith('/manifest'):return manifest
        if url.endswith('/connection'):return {}
        return []
    control._get=AsyncMock(side_effect=get)
    summary=await control.perpetual_safety_summary()
    assert summary['executionTargetId']=='custom-execution' and summary['marketDataTargetId']=='custom-market'
    control._get.assert_any_await('http://runner/broker/v2/market-data-objects',params={'marketDataTargetId':'custom-market'})
    control._get.assert_any_await('http://runner/broker/v2/position-risk',params={'executionTargetId':'custom-execution'})


@pytest.mark.asyncio
async def test_slow_profile_metadata_does_not_escape_target_probe_budget():
    control=HttpBrokerSwitchControl(broker_runner_url='http://runner',watchdog_url='http://watchdog',service_urls={})
    control.target_probe_timeout=.01
    cancelled=[]
    async def blocked():
        try: await asyncio.Event().wait()
        finally: cancelled.append(True)
    control.profiles=blocked
    result=await asyncio.wait_for(control.validate_target('third_provider'),.1)
    assert result['error']['code']=='broker_switch_target_probe_timeout'
    assert cancelled==[True]
