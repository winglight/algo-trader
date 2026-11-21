from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import httpx
import pytest

from src.server.ib_account_mode import IBAccountModeCoordinator
from src.server.routes.broker_accounts import IBAccountModeRequest
from src.server.broker_switch import BrokerSwitchConflict
from ati_shared_sdk.common.broker_switch import BrokerSwitchOperation, BrokerSwitchStatus, BrokerSwitchBlocker
from tests.server.test_broker_switch_orchestrator import _Store
from src.broker_adapters.ib_account_mode import ib_account_mode_config
from tools.ib_account_mode import persist_gateway_mode, read_gateway_login, replacement_config


def fixture():
    gates = _Store(); store = _Store(); store.selection = None
    control = SimpleNamespace(current_preflight=AsyncMock(return_value=[]),
        restart=AsyncMock(), refresh_dependents=AsyncMock(), _get=AsyncMock(return_value=[]),
        broker_runner_url="http://runner")
    coordinator = object.__new__(IBAccountModeCoordinator)
    coordinator.gates = gates; coordinator.store = store; coordinator.control = control; coordinator.tasks = {}
    coordinator.owner = SimpleNamespace(_renew_mode_lock=AsyncMock(), publish=None)
    coordinator.snapshot = AsyncMock(return_value={"mode": "paper", "identity_hash": "native"})
    coordinator._gateway = AsyncMock(); coordinator._verify = AsyncMock()
    coordinator._gateway_configuration = AsyncMock()
    return coordinator


def request(mode="live", **kwargs):
    return IBAccountModeRequest(mode=mode, expected_mode="paper", expected_identity_hash="native", **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.RemoteProtocolError])
async def test_status_retains_pending_receipt_while_runner_restarts(error_type):
    c = fixture()
    del c.snapshot
    operation = BrokerSwitchOperation.create(operation_id="ibmode_test", previous_adapter_id="paper",
        target_adapter_id="live", actor="admin", correlation_id="trace", idempotency_key="one")
    await c.store.save_operation(operation)
    c.gates.gate = {"operation_type": "ib_account_mode", "operation_id": operation.operation_id}
    c.tasks[operation.operation_id] = object()
    c.control.profiles = AsyncMock(side_effect=error_type("runner restarting"))
    c._group = AsyncMock()

    result = await c.snapshot("ibkr_paper", allow_unavailable=True)

    assert result == {"profile_id": "ibkr_paper", "mode": None, "connected": False, "identity_hash": None,
        "operation": operation.to_dict(), "gate_active": True, "recovery_required": False}
    c._group.assert_not_awaited()
    with pytest.raises(error_type):
        await c.snapshot("ibkr_paper")


@pytest.mark.asyncio
async def test_status_skips_account_identity_while_runner_is_disconnected():
    c = fixture()
    del c.snapshot
    c.control.profiles = AsyncMock(return_value={"active_profile_id": "ibkr_paper"})
    c.control._get.side_effect = [{"environment": "LIVE"}, {"connected": False}]
    c._group = AsyncMock()

    result = await c.snapshot("ibkr_paper", allow_unavailable=True)

    assert result["mode"] is None and not result["connected"]
    assert result["identity_hash"] is None
    c._group.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_requires_explicit_confirmation_and_stale_account_rejected():
    c = fixture()
    with pytest.raises(BrokerSwitchConflict, match="real-money"):
        await c.start("ibkr_paper", request(), "one", "admin", "trace")
    c.snapshot.return_value["identity_hash"] = "changed"
    with pytest.raises(BrokerSwitchConflict, match="changed"):
        await c.start("ibkr_paper", request(confirm_live=True), "one", "admin", "trace")
    assert c.gates.gate is None and c.gates.lock is None
    c._gateway.assert_not_called()


@pytest.mark.asyncio
async def test_noop_paper_never_connects_live_or_restarts_services():
    c = fixture()
    result = await c.start("ibkr_paper", request("paper"), "one", "admin", "trace")
    assert result["status"] == "completed"
    c._gateway.assert_not_called(); c.control.restart.assert_not_called()
    assert c.gates.gate is None


@pytest.mark.asyncio
async def test_success_gates_during_mutation_and_idempotency_reuses_operation():
    c = fixture()
    c.control._get.return_value = [{"position": 0}]
    async def gateway(operation, mode):
        assert c.gates.gate["operation_id"] == operation.operation_id
        assert c.store.selection == mode
    c._gateway.side_effect = gateway
    result = await c.start("ibkr_paper", request(confirm_live=True), "one", "admin", "trace")
    await c.tasks[result["operation_id"]]
    assert (await c.store.get_current_operation()).status == BrokerSwitchStatus.COMPLETED
    repeated = await c.start("ibkr_paper", request(confirm_live=True), "one", "admin", "trace")
    assert repeated["operation_id"] == result["operation_id"]
    positions_request = call("http://runner/broker/account/positions")
    assert c.control._get.await_args_list == [positions_request, positions_request]
    assert c._gateway.await_count == 1
    assert c.gates.gate is None and c.gates.lock is None


@pytest.mark.asyncio
@pytest.mark.parametrize("block", ["strategies", "positions", "orders"])
async def test_exposure_or_running_strategy_blocks_before_gateway(block):
    c = fixture()
    if block == "positions": c.control._get.return_value = [{"quantity": 1}]
    else: c.control.current_preflight.return_value = [BrokerSwitchBlocker(block, "native", "Stop before switching")]
    result = await c.start("ibkr_paper", request(confirm_live=True), "one", "admin", "trace")
    await c.tasks[result["operation_id"]]
    assert (await c.store.get_current_operation()).status == BrokerSwitchStatus.BLOCKED
    assert c.store.selection is None
    c._gateway.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback_fails", [False, True])
async def test_failed_target_rolls_back_or_retains_admission_gate(rollback_fails):
    c = fixture()
    c._verify.side_effect = [RuntimeError("failed target"), RuntimeError("failed rollback") if rollback_fails else None]
    result = await c.start("ibkr_paper", request(confirm_live=True), "one", "admin", "trace")
    await c.tasks[result["operation_id"]]
    assert c.store.selection == "paper"
    assert c._gateway.await_args_list[0].args[1] == "live"
    assert c._gateway.await_args_list[1].args[1] == "paper"
    assert bool(c.gates.gate) is rollback_fails
    assert (await c.store.get_current_operation()).status == (BrokerSwitchStatus.FAILED_MANUAL_INTERVENTION if rollback_fails else BrokerSwitchStatus.FAILED_ROLLED_BACK)


def test_mode_config_clears_former_account_and_pins_ports():
    result = ib_account_mode_config({"ib_account": "old", "ib_gateway_host": "configured"}, "live", {})
    assert result == {"ib_account": "", "ib_gateway_host": "configured", "ib_environment": "live", "ib_gateway_port": 4003}
    with pytest.raises(ValueError): ib_account_mode_config({}, "both", {})


def test_compose_persistence_changes_only_mode(tmp_path):
    file = tmp_path / "compose.yml"
    file.write_text("services:\n  ib-gateway:\n    environment:\n      - TRADING_MODE=paper\n      - PASSWORD=private\n")
    persist_gateway_mode(file, "live")
    assert file.read_text().endswith("- TRADING_MODE=live\n      - PASSWORD=private\n")
    before = file.read_text()
    with pytest.raises(ValueError): persist_gateway_mode(file, "arbitrary")
    assert file.read_text() == before


def test_mode_specific_gateway_login_uses_dotenv_and_persists_references(tmp_path):
    compose = tmp_path / "docker-compose.yml"
    initial = (
        "services:\n  ib-gateway:\n    environment:\n"
        "      - TWS_USERID=${TWS_USERID}\n"
        "      - TWS_PASSWORD=${TWS_PASSWORD}\n"
        "      - TRADING_MODE=paper\n"
    )
    compose.write_text(initial)
    env = tmp_path / ".env"
    env.write_text("TWS_USERID=paper-test\nTWS_PASSWORD=paper-pass\n"
                   "TWS_LIVE_USERID=live-test\nTWS_LIVE_PASSWORD='local$literal${UNCHANGED}'\n")
    paper_env = ["TWS_USERID=paper-test", "TWS_PASSWORD=paper-pass", "TRADING_MODE=paper", "TZ=UTC"]
    before = {"Config": {"Env": paper_env}, "Image": "sha256:pinned", "HostConfig": {}}

    live = replacement_config(before, "live", read_gateway_login(compose, "live"))
    persist_gateway_mode(compose, "live", mode_specific_login=True)
    live_text = compose.read_text()
    assert set(live["Env"]) == {"TWS_USERID=live-test", "TWS_PASSWORD=local$literal${UNCHANGED}",
                               "TRADING_MODE=live", "TZ=UTC"}
    assert live_text == initial.replace("${TWS_USERID}", "${TWS_LIVE_USERID}").replace(
        "${TWS_PASSWORD}", "${TWS_LIVE_PASSWORD}").replace("TRADING_MODE=paper", "TRADING_MODE=live")

    restored = replacement_config({**before, "Config": {"Env": live["Env"]}}, "paper", read_gateway_login(compose, "paper"))
    persist_gateway_mode(compose, "paper", mode_specific_login=True)
    assert set(restored["Env"]) == set(paper_env)
    assert compose.read_text() == initial


def test_incomplete_live_or_rollback_credentials_are_refused(tmp_path):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("      - TRADING_MODE=paper\n")
    assert read_gateway_login(compose, "live") == {}
    env = tmp_path / ".env"
    env.write_text("TWS_LIVE_USERID=live-test\n")
    with pytest.raises(ValueError, match="requires both configured credentials"):
        read_gateway_login(compose, "live")
    env.write_text("TWS_LIVE_USERID=live-test\nTWS_LIVE_PASSWORD=live-pass\n")
    with pytest.raises(ValueError, match="requires the PAPER credentials for rollback"):
        read_gateway_login(compose, "live")


def test_container_replacement_preserves_runtime_and_never_pulls_tag():
    old = {"Image": "sha256:pinned", "Config": {"Image": "mutable:tag", "Env": ["TRADING_MODE=paper", "PASSWORD=private"],
        "Labels": {"com.docker.compose.service": "ib-gateway"}}, "HostConfig": {"Binds": ["data:/data"]},
        "NetworkSettings": {"Networks": {"private": {"Aliases": ["ib-gateway"], "IPAddress": "old"}}}}
    result = replacement_config(old, "live")
    assert result["Image"] == "sha256:pinned"
    assert result["Env"] == ["PASSWORD=private", "TRADING_MODE=live"]
    assert result["HostConfig"] == old["HostConfig"]
    assert result["NetworkingConfig"]["EndpointsConfig"] == {"private": {"Aliases": ["ib-gateway"]}}


@pytest.mark.asyncio
async def test_facade_uses_authenticated_admin_and_strict_payload():
    import httpx
    from fastapi import FastAPI
    from datetime import datetime, timezone, timedelta
    from ati_shared_sdk.common.http_security import get_current_user, AuthenticatedUser
    from src.server.routes.broker_accounts import router
    app = FastAPI(); app.include_router(router)
    coordinator = SimpleNamespace(start=AsyncMock(return_value={"status": "completed"}),
        snapshot=AsyncMock(return_value={"mode": None, "gate_active": True}))
    app.state.ib_account_mode_coordinator = coordinator
    now = datetime.now(timezone.utc)
    role = ["admin"]
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser("operator", tuple(role), now, now + timedelta(hours=1))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        body = request("paper").model_dump()
        result = await client.post("/runtime/broker-accounts/ibkr_paper/ib-account-mode", json=body, headers={"Idempotency-Key": "one"})
        assert result.status_code == 202
        assert coordinator.start.await_args.args[3] == "operator"
        result = await client.get("/runtime/broker-accounts/ibkr_paper/ib-account-mode")
        assert result.status_code == 200 and result.json()["gate_active"]
        coordinator.snapshot.assert_awaited_once_with("ibkr_paper", allow_unavailable=True)
        coordinator.start.side_effect = httpx.ConnectError("runner restarting")
        unreachable = await client.post("/runtime/broker-accounts/ibkr_paper/ib-account-mode", json=body,
            headers={"Idempotency-Key": "two"})
        assert unreachable.status_code == 503
        bad = await client.post("/runtime/broker-accounts/ibkr_paper/ib-account-mode", json={**body, "host": "untrusted"})
        assert bad.status_code == 422
        role[:] = ["viewer"]
        denied = await client.post("/runtime/broker-accounts/ibkr_paper/ib-account-mode", json=body)
        assert denied.status_code == 403
