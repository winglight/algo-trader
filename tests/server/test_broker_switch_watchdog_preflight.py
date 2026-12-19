"""Exercise Watchdog preflight through real HTTP control and orchestration.

Only the HTTP transport is substituted. The control's request, response,
validation, restart, and risk-reset implementations remain under test.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import httpx
import pytest

from ati_shared_sdk.common.broker_switch import BrokerSwitchOperation, BrokerSwitchStatus
from src.server.broker_switch import (
    BrokerAdapterSwitchOrchestrator,
    BrokerSwitchConflict,
    HttpBrokerSwitchControl,
)
from tests.server.test_broker_switch_orchestrator import _Store, _wait_terminal


_WATCHDOG_URL = "http://configured-watchdog.invalid:8129"
_HEALTH_PATH = "/watchdog/collect/healthz"
_PRIVATE_MARKER = "private-control-detail-must-not-escape"
_WATCHDOG_MESSAGE = (
    "Watchdog control HTTP listener is unavailable or returned an incompatible health response"
)
_FAULTS = (
    "dns",
    "connection_refused",
    "timeout",
    "http_500",
    "http_401",
    "http_404",
    "http_302",
    "invalid_json",
    "json_list",
    "json_null",
    "json_string",
    "missing_status",
    "missing_enabled",
    "bad_status",
    "disabled",
    "string_true",
    "integer_one",
)


def _watchdog_response(request: httpx.Request, fault: str | None) -> httpx.Response:
    detail = f"{_PRIVATE_MARKER}: {request.url}?token=do-not-persist"
    if fault in {"dns", "connection_refused"}:
        reason = "Name or service not known" if fault == "dns" else "Connection refused"
        raise httpx.ConnectError(f"{reason}: {detail}", request=request)
    if fault == "timeout":
        raise httpx.ReadTimeout(detail, request=request)
    if fault and fault.startswith("http_"):
        return httpx.Response(
            int(fault.removeprefix("http_")),
            json={"error": detail},
            headers={"Location": "https://unapproved-redirect.invalid/secret"},
        )
    if fault == "invalid_json":
        return httpx.Response(200, text=detail)
    invalid_payloads = {
        "json_list": [{"status": "ok", "collector_enabled": True}],
        "json_null": None,
        "json_string": detail,
        "missing_status": {"collector_enabled": True},
        "missing_enabled": {"status": "ok"},
        "bad_status": {"status": "unhealthy", "collector_enabled": True},
        "disabled": {"status": "ok", "collector_enabled": False},
        "string_true": {"status": "ok", "collector_enabled": "true"},
        "integer_one": {"status": "ok", "collector_enabled": 1},
    }
    if fault in invalid_payloads:
        return httpx.Response(200, content=json.dumps(invalid_payloads[fault]))
    assert fault is None, f"Unknown test fault: {fault}"
    return httpx.Response(
        200,
        json={
            "status": "ok",
            "collector_enabled": True,
            "timestamp": "2026-11-03T02:00:00Z",
        },
    )


class _AuditedStore(_Store):
    def __init__(self, selection: str | None = "sim") -> None:
        super().__init__()
        self.selection = selection
        self.effects: list[tuple] = []
        self.selection_cas: list[tuple] = []
        self.mode_cas: list[tuple] = []
        self.mode_deletes: list[tuple] = []
        self.fail_initialization = False

    async def compare_and_set_selection(self, previous, target):
        self.selection_cas.append((previous, target))
        self.effects.append(("selection_cas", previous, target))
        if previous is None and self.fail_initialization:
            self.selection = "concurrently-selected-profile"
            return False
        return await super().compare_and_set_selection(previous, target)

    async def compare_and_set_execution_mode(self, profile_id, previous, target):
        self.mode_cas.append((profile_id, previous, target))
        self.effects.append(("mode_cas", profile_id, previous, target))
        return await super().compare_and_set_execution_mode(profile_id, previous, target)

    async def compare_and_delete_execution_mode(self, profile_id, expected):
        self.mode_deletes.append((profile_id, expected))
        return await super().compare_and_delete_execution_mode(profile_id, expected)


class _HttpHarness:
    """An in-memory HTTP server, with real httpx request/response processing."""

    def __init__(
        self,
        monkeypatch,
        store: _AuditedStore,
        *,
        fault: str | None = None,
        active_profile: str = "sim",
    ) -> None:
        self.store = store
        self.fault = fault
        self.active_profile = active_profile
        self.mode = "dry_run"
        self.requests: list[httpx.Request] = []
        self.unexpected_requests: list[str] = []
        self.probes: list[httpx.Request] = []
        self.risk_resets: list[dict] = []
        self.restarts: list[str] = []
        self.restart_failures: list[bool] = []
        self.on_probe: Callable[[], None] | None = None
        self.probe_delay = 0.0
        self.probe_started = asyncio.Event()
        self.fail_watchdog_client_construction = False
        self.fail_next_client = False
        self.events: list[tuple[str, dict]] = []
        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(self.handle)

        def client_factory(*args, **kwargs):
            assert not kwargs.get("follow_redirects", False)
            assert kwargs.get("auth") is None
            if self.fail_next_client:
                self.fail_next_client = False
                raise ImportError(f"Optional HTTP client dependency failed: {_PRIVATE_MARKER}")
            return real_client(*args, transport=transport, **kwargs)

        monkeypatch.setattr("src.server.broker_switch.httpx.AsyncClient", client_factory)
        self.control = HttpBrokerSwitchControl(
            broker_runner_url="http://broker-runner.invalid/",
            watchdog_url=f"{_WATCHDOG_URL}/",
            service_urls={
                service: f"http://{service}.invalid/"
                for service in ("account", "orders", "market-data", "risk", "strategy-spec")
            },
            timeout=3.25,
        )
        self.orchestrator = BrokerAdapterSwitchOrchestrator(
            store=store, control=self.control, publish=self.publish
        )

    async def publish(self, event, payload):
        self.events.append((event, dict(payload)))

    async def handle(self, request: httpx.Request) -> httpx.Response:
        # Let the real lease task start during the HTTP preflight.
        await asyncio.sleep(0)
        self.requests.append(request)
        path = request.url.path
        if request.url.host == "configured-watchdog.invalid" and path == _HEALTH_PATH:
            self.probes.append(request)
            self.probe_started.set()
            self.store.effects.append(("watchdog_probe",))
            assert request.method == "GET"
            assert str(request.url) == f"{_WATCHDOG_URL}{_HEALTH_PATH}"
            assert not request.content
            assert "authorization" not in request.headers
            assert "x-api-key" not in request.headers
            assert "cookie" not in request.headers
            assert request.extensions["timeout"] == {
                kind: self.control.timeout for kind in ("connect", "read", "write", "pool")
            }
            await asyncio.sleep(self.probe_delay)
            if self.on_probe is not None:
                self.on_probe()
            return _watchdog_response(request, self.fault)
        if request.method == "POST" and path == "/risk/account-state/reset":
            self.risk_resets.append(json.loads(request.content))
            self.store.effects.append(("risk_reset",))
            return httpx.Response(200, json={"reset": True})
        if request.method == "POST" and path.startswith("/watchdog/actions/services/"):
            service = path.split("/")[-2]
            self.restarts.append(service)
            self.store.effects.append(("restart", service))
            if self.restart_failures and self.restart_failures.pop(0):
                return httpx.Response(500, json={"succeeded": False})
            if service == "broker-runner":
                self.active_profile = self.store.selection or self.active_profile
                self.mode = self.store.execution_modes.get(self.active_profile, "dry_run")
            return httpx.Response(200, json={"succeeded": True})
        if request.method == "POST" and path.endswith("/execution-mode/validate"):
            return httpx.Response(200, json={"valid": True})
        if request.method == "GET":
            if path == "/broker/profiles":
                return httpx.Response(200, json={
                    "active_profile_id": self.active_profile,
                    "profiles": [
                        {"profile_id": profile, "installed": True, "enabled": True,
                         "configured": True, "execution_mode": self.mode}
                        for profile in {"sim", "alpaca_paper", self.active_profile}
                    ],
                })
            if path == "/broker/manifest":
                return httpx.Response(200, json={
                    "profile_id": self.active_profile,
                    "capabilities": {"native": {"executionMode": self.mode}},
                })
            responses = {
                "/broker/connection": {"connected": True},
                "/broker/orders/open": [],
                "/broker/streams/status": {},
                "/orders/broker-switch/preflight": {"total": 0},
                "/spec/deployments": {"items": []},
                "/healthz": {"status": "ok"},
                "/readyz": {"status": "ready"},
            }
            if path in responses:
                if (
                    path == "/healthz" and request.url.host == "risk.invalid"
                    and self.fail_watchdog_client_construction
                ):
                    # The Watchdog client is constructed after the final
                    # concurrent read-only service checks have completed.
                    self.fail_next_client = True
                return httpx.Response(200, json=responses[path])
        self.unexpected_requests.append(f"{request.method} {request.url}")
        raise AssertionError(f"Unexpected HTTP request: {request.method} {request.url}")

    async def activate(self, *, key: str = "watchdog-preflight-test"):
        operation, started = await self.orchestrator.activate(
            target="alpaca_paper", idempotency_key=key,
            actor="test", correlation_id="watchdog-preflight-test",
        )
        if started:
            await asyncio.wait_for(self.orchestrator._tasks[operation.operation_id], timeout=1.0)
        terminal = await _wait_terminal(self.store, operation.operation_id, self.orchestrator)
        assert self.unexpected_requests == []
        return terminal, started

    def assert_no_business_writes(self):
        assert self.risk_resets == []
        assert self.store.selection_cas == []
        assert self.store.mode_cas == []
        assert self.store.mode_deletes == []
        assert self.restarts == []
        assert all(request.method == "GET" for request in self.requests)
        assert self.unexpected_requests == []


def _assert_watchdog_blocker(blockers):
    assert len(blockers) == 1
    blocker = blockers[0]
    assert blocker.code == "broker_switch_preflight_unavailable"
    assert blocker.source == "service-watchdog"
    assert blocker.message == _WATCHDOG_MESSAGE
    assert not blocker.details
    _assert_sanitized(blocker.to_dict())


def _assert_sanitized(payload):
    serialized = json.dumps(payload)
    for private_text in (
        _PRIVATE_MARKER, "configured-watchdog.invalid", "unapproved-redirect.invalid",
        "do-not-persist", "Connection refused", "Name or service not known",
    ):
        assert private_text not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", _FAULTS)
async def test_http_watchdog_preflight_rejects_failures_without_exposing_details(monkeypatch, fault):
    harness = _HttpHarness(monkeypatch, _AuditedStore(), fault=fault)

    blockers = await harness.control.current_preflight("sim")

    _assert_watchdog_blocker(blockers)
    assert len(harness.probes) == 1
    harness.assert_no_business_writes()


@pytest.mark.asyncio
async def test_http_watchdog_probe_uses_configured_listener_get_without_token(monkeypatch):
    harness = _HttpHarness(monkeypatch, _AuditedStore())

    assert await harness.control.current_preflight("sim") == []

    assert len(harness.probes) == 1
    harness.assert_no_business_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["sim", None])
async def test_invalid_watchdog_url_blocks_without_reset_cas_or_restart(monkeypatch, selection):
    store = _AuditedStore(selection)
    harness = _HttpHarness(monkeypatch, store)
    harness.control.watchdog_url = f"http://configured-watchdog.invalid:{_PRIVATE_MARKER}"

    terminal, _ = await harness.activate()

    assert terminal.status is BrokerSwitchStatus.BLOCKED
    _assert_watchdog_blocker(terminal.blockers)
    assert harness.probes == []
    assert store.selection == selection
    assert store.gate is None
    assert store.lock is None
    harness.assert_no_business_writes()
    _assert_sanitized(terminal.to_dict())
    _assert_sanitized(harness.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["sim", None])
async def test_slow_http_probe_has_total_deadline_and_blocks_without_writes(monkeypatch, selection):
    store = _AuditedStore(selection)
    harness = _HttpHarness(monkeypatch, store)
    # MockTransport does not enforce httpx socket timeouts. A real suspended
    # response proves the independent total preflight deadline is effective.
    harness.control.timeout = 0.01
    harness.probe_delay = 10.0

    terminal, _ = await harness.activate()

    assert terminal.status is BrokerSwitchStatus.BLOCKED
    _assert_watchdog_blocker(terminal.blockers)
    assert len(harness.probes) == 1
    assert store.selection == selection
    assert store.gate is None
    assert store.lock is None
    harness.assert_no_business_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["sim", None])
async def test_unexpected_watchdog_client_construction_failure_is_sanitized_and_blocks(
    monkeypatch, selection
):
    store = _AuditedStore(selection)
    harness = _HttpHarness(monkeypatch, store)
    harness.fail_watchdog_client_construction = True

    terminal, _ = await harness.activate()

    assert terminal.status is BrokerSwitchStatus.BLOCKED
    _assert_watchdog_blocker(terminal.blockers)
    assert harness.probes == []
    assert store.selection == selection
    assert store.gate is None
    assert store.lock is None
    harness.assert_no_business_writes()
    _assert_sanitized(terminal.to_dict())
    _assert_sanitized(harness.events)


@pytest.mark.asyncio
async def test_cancelling_http_preflight_is_not_converted_into_a_blocker(monkeypatch):
    harness = _HttpHarness(monkeypatch, _AuditedStore())
    harness.probe_delay = 10.0
    task = asyncio.create_task(harness.control.current_preflight("sim"))
    await asyncio.wait_for(harness.probe_started.wait(), timeout=1.0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(harness.probes) == 1
    harness.assert_no_business_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["sim", None])
@pytest.mark.parametrize("fault", _FAULTS)
async def test_failed_http_probe_blocks_switch_before_any_business_write(
    monkeypatch, selection, fault
):
    store = _AuditedStore(selection)
    harness = _HttpHarness(monkeypatch, store, fault=fault)

    terminal, started = await harness.activate()

    assert started is True
    assert terminal.status is BrokerSwitchStatus.BLOCKED
    _assert_watchdog_blocker(terminal.blockers)
    assert terminal.error_code == "broker_switch_preflight_unavailable"
    assert terminal.previous_adapter_id == "sim"
    assert store.selection == selection
    assert harness.active_profile == "sim"
    assert store.gate is None
    assert store.lock is None
    harness.assert_no_business_writes()
    _assert_sanitized(terminal.to_dict())
    _assert_sanitized(harness.events)

    repeated, restarted = await harness.activate()
    assert restarted is False
    assert repeated.operation_id == terminal.operation_id
    assert len(store.operations) == 1
    assert len(harness.probes) == 1
    harness.assert_no_business_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["sim", None])
async def test_execution_reprobes_after_successful_ui_validation(monkeypatch, selection):
    store = _AuditedStore(selection)
    harness = _HttpHarness(monkeypatch, store)

    validation = await harness.orchestrator.validate("alpaca_paper")
    assert validation["valid"] is True
    assert validation["blockers"] == []
    assert len(harness.probes) == 1
    harness.assert_no_business_writes()
    harness.fault = "connection_refused"

    terminal, _ = await harness.activate()

    assert terminal.status is BrokerSwitchStatus.BLOCKED
    _assert_watchdog_blocker(terminal.blockers)
    assert len(harness.probes) == 2
    assert store.selection == selection
    assert store.gate is None
    assert store.lock is None
    harness.assert_no_business_writes()


@pytest.mark.asyncio
async def test_first_switch_initializes_selection_only_after_http_probe(monkeypatch):
    store = _AuditedStore(None)
    harness = _HttpHarness(monkeypatch, store)

    terminal, _ = await harness.activate()

    assert terminal.status is BrokerSwitchStatus.COMPLETED
    assert store.selection == "alpaca_paper"
    assert store.selection_cas == [(None, "sim"), ("sim", "alpaca_paper")]
    assert store.effects[:5] == [
        ("watchdog_probe",), ("selection_cas", None, "sim"), ("risk_reset",),
        ("selection_cas", "sim", "alpaca_paper"), ("restart", "broker-runner"),
    ]
    assert harness.risk_resets == [{"target_adapter_id": "alpaca_paper"}]
    assert store.gate is None
    assert store.lock is None


@pytest.mark.asyncio
async def test_failed_initial_selection_cas_blocks_without_reset_or_restart(monkeypatch):
    store = _AuditedStore(None)
    store.fail_initialization = True
    harness = _HttpHarness(monkeypatch, store)

    terminal, _ = await harness.activate()

    assert terminal.status is BrokerSwitchStatus.BLOCKED
    assert terminal.error_code == "broker_switch_selection_changed"
    assert store.selection_cas == [(None, "sim")]
    assert store.selection == "concurrently-selected-profile"
    assert harness.risk_resets == []
    assert harness.restarts == []
    assert store.gate is None
    assert store.lock is None


@pytest.mark.asyncio
async def test_active_profile_change_before_initial_preflight_blocks_without_writes(monkeypatch):
    store = _AuditedStore(None)
    harness = _HttpHarness(monkeypatch, store)
    operation, _ = await harness.orchestrator.activate(
        target="alpaca_paper", idempotency_key="profile-race",
        actor="test", correlation_id="profile-race",
    )
    # activate captured sim, but its asynchronous execution has not started.
    harness.active_profile = "concurrently-active-profile"

    terminal = await _wait_terminal(store, operation.operation_id, harness.orchestrator)

    assert terminal.status is BrokerSwitchStatus.BLOCKED
    assert "broker_switch_selection_changed" in [item.code for item in terminal.blockers]
    assert store.selection is None
    assert store.gate is None
    assert store.lock is None
    harness.assert_no_business_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection,concurrent_selection", [(None, "sim"), ("sim", None)])
async def test_persisted_selection_change_during_http_preflight_is_not_normalized(
    monkeypatch, selection, concurrent_selection
):
    store = _AuditedStore(selection)
    harness = _HttpHarness(monkeypatch, store)
    harness.on_probe = lambda: setattr(store, "selection", concurrent_selection)

    terminal, _ = await harness.activate()

    assert terminal.status is BrokerSwitchStatus.BLOCKED
    assert terminal.error_code == "broker_switch_selection_changed"
    assert store.selection == concurrent_selection
    assert store.gate is None
    assert store.lock is None
    harness.assert_no_business_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["sim", None])
async def test_lease_loss_during_http_preflight_blocks_without_rollback(monkeypatch, selection):
    store = _AuditedStore(selection)
    harness = _HttpHarness(monkeypatch, store)

    async def lose_lease(_token, lease_lost):
        lease_lost.set()

    monkeypatch.setattr(harness.orchestrator, "_renew_lock", lose_lease)

    terminal, _ = await harness.activate()

    assert terminal.status is BrokerSwitchStatus.BLOCKED
    assert terminal.error_code == "broker_switch_in_progress"
    assert store.selection == selection
    assert store.gate is None
    assert store.lock is None
    harness.assert_no_business_writes()


@pytest.mark.asyncio
async def test_blocked_preflight_cannot_clear_another_operations_gate(monkeypatch):
    store = _AuditedStore()
    harness = _HttpHarness(monkeypatch, store, fault="timeout")
    foreign_gate = {"operation_id": "another-operation"}
    harness.on_probe = lambda: setattr(store, "gate", dict(foreign_gate))

    terminal, _ = await harness.activate()

    assert terminal.status is BrokerSwitchStatus.BLOCKED
    assert store.gate == foreign_gate
    assert store.lock is None
    harness.assert_no_business_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["dns", "http_401", "missing_enabled"])
async def test_execution_mode_http_preflight_failure_never_stages_or_restarts(monkeypatch, fault):
    store = _AuditedStore("projectx_topstep")
    harness = _HttpHarness(monkeypatch, store, fault=fault, active_profile="projectx_topstep")

    with pytest.raises(BrokerSwitchConflict) as failure:
        await harness.orchestrator.change_execution_mode(
            profile_id="projectx_topstep", target_mode="read_only",
            actor="test", correlation_id="mode-watchdog-preflight",
        )

    assert failure.value.code == "broker_switch_preflight_unavailable"
    assert str(failure.value) == _WATCHDOG_MESSAGE
    assert store.execution_modes == {}
    assert store.gate is None
    assert store.lock is None
    assert len(harness.probes) == 1
    harness.assert_no_business_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback_fails", [False, True])
async def test_successful_probe_does_not_claim_restart_or_rollback_readiness(
    monkeypatch, rollback_fails
):
    store = _AuditedStore()
    harness = _HttpHarness(monkeypatch, store)
    harness.restart_failures = [True, rollback_fails]

    terminal, _ = await harness.activate()

    expected = (
        BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION
        if rollback_fails else BrokerSwitchStatus.FAILED_ROLLED_BACK
    )
    assert terminal.status is expected
    assert len(harness.probes) == 1
    assert store.selection_cas == [("sim", "alpaca_paper"), ("alpaca_paper", "sim")]
    assert len(harness.risk_resets) == 1
    assert harness.restarts[:2] == ["broker-runner", "broker-runner"]
    assert store.selection == "sim"
    assert store.lock is None
    if rollback_fails:
        assert store.gate["operation_id"] == terminal.operation_id
    else:
        assert store.gate is None


@pytest.mark.asyncio
async def test_execution_mode_post_probe_rollback_failure_preserves_manual_gate(monkeypatch):
    store = _AuditedStore("projectx_topstep")
    harness = _HttpHarness(monkeypatch, store, active_profile="projectx_topstep")
    harness.restart_failures = [True, True]

    with pytest.raises(BrokerSwitchConflict) as failure:
        await harness.orchestrator.change_execution_mode(
            profile_id="projectx_topstep", target_mode="read_only",
            actor="test", correlation_id="mode-post-probe-failure",
        )

    assert failure.value.code == "broker_execution_mode_manual_intervention"
    assert len(harness.probes) == 1
    assert store.mode_cas == [("projectx_topstep", None, "read_only")]
    assert store.mode_deletes == [("projectx_topstep", "read_only")]
    assert store.gate["operation_type"] == "execution_mode_change"
    assert store.lock is None
    assert harness.restarts == ["broker-runner", "broker-runner"]


@pytest.mark.asyncio
async def test_profiles_catalog_remains_read_only_without_watchdog_probe(monkeypatch):
    store = _AuditedStore()
    harness = _HttpHarness(monkeypatch, store, fault="dns")

    profiles = await harness.orchestrator.profiles()

    assert profiles["active_profile_id"] == "sim"
    assert [request.url.path for request in harness.requests] == ["/broker/profiles"]
    assert harness.probes == []
    assert store.operations == {}
    assert store.gate is None
    assert store.lock is None
    harness.assert_no_business_writes()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [BrokerSwitchStatus.GATING, BrokerSwitchStatus.VALIDATING])
async def test_startup_recovery_does_not_infer_safety_from_uninitialized_selection(
    monkeypatch, status
):
    store = _AuditedStore(None)
    harness = _HttpHarness(monkeypatch, store)
    operation = BrokerSwitchOperation.create(
        operation_id="interrupted-first-switch", previous_adapter_id="sim",
        target_adapter_id="alpaca_paper", actor="test",
        correlation_id="interrupted-first-switch", idempotency_key="interrupted-first-switch",
    )
    operation.transition(status)
    await store.save_operation(operation)
    gate = {
        "operation_id": operation.operation_id,
        "previous_adapter_id": "sim", "target_adapter_id": "alpaca_paper",
    }
    await store.create_gate(gate)

    recovered = await harness.orchestrator.recover_incomplete_on_startup()

    assert recovered.status is BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION
    assert recovered.error_code == "broker_switch_rollback_failed"
    assert store.selection is None
    assert store.gate == gate
    assert harness.requests == []
    harness.assert_no_business_writes()
