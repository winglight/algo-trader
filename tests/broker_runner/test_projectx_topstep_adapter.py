from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ati_shared_sdk.common.broker.dto import FutureOrderRequest, StockOrderRequest
from ati_shared_sdk.common.broker.errors import BrokerCapabilityError, BrokerOrderError
from src.broker_adapters.projectx_topstep import ProjectXTopstepAdapter
from src.broker_runner.application import create_app
from src.broker_runner.settings import BrokerRunnerSettings

from .test_projectx_client import FakeTransport, base_responses, client_settings
from .test_projectx_read_only_adapter import FakeRealtimeConnection


class ExplodingProviderTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []

    async def request(self, *args: object, **kwargs: object) -> object:
        self.calls.append((*args, kwargs))
        raise AssertionError("dry_run must not call a provider API")


def adapter_settings(path: Path, **overrides: object) -> dict[str, object]:
    return {
        "execution_mode": "dry_run",
        "account": "TOPSTEP-TEST-50K",
        "initial_cash": 50_000.0,
        "fee_profile_id": "fee_profile.topstepx_index_futures.2026_08_02",
        "allowed_roots": ("MNQ",),
        "state_path": str(path),
        "slippage_bps": 0.0,
        "seed": 1234,
        **overrides,
    }


@pytest.mark.asyncio
async def test_dry_run_executes_locally_with_topstep_fee_and_zero_provider_calls(
    tmp_path: Path,
) -> None:
    transport = ExplodingProviderTransport()
    adapter = ProjectXTopstepAdapter(
        adapter_settings(tmp_path / "state.json", provider_transport=transport)
    )
    updates = []

    async def record(update: object) -> None:
        updates.append(update)

    adapter.set_trade_update_handler(record)
    await adapter.start()
    entry = await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=2, order_type="MKT")
    )
    exit_order = await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="SELL", quantity=2, order_type="MKT")
    )

    commission_updates = [
        update
        for update in updates
        if getattr(update, "commission", None) is not None
    ]
    assert entry.status == "Filled"
    assert exit_order.status == "Filled"
    assert [item.commission for item in commission_updates] == pytest.approx([1.22, 1.22])
    assert adapter.dry_run_snapshot()["feesPaid"] == pytest.approx(2.44)
    assert adapter.provider_call_count == 0
    assert transport.calls == []
    assert (tmp_path / "state.json").exists()


@pytest.mark.asyncio
async def test_provider_market_dry_run_uses_real_quote_but_never_account_or_order_api(
    tmp_path: Path,
) -> None:
    transport = FakeTransport(base_responses())
    realtime = FakeRealtimeConnection()
    adapter = ProjectXTopstepAdapter(
        adapter_settings(
            tmp_path / "hybrid-state.json",
            **client_settings(account=""),
            market_data_mode="provider_read_only",
            market_realtime_connections=[realtime],
            provider_transport=transport,
        )
    )
    await adapter.start()
    await adapter._handle_provider_market_event(
        "GatewayQuote",
        [{"symbol": "F.US.MNQ", "lastPrice": 22000, "bestBid": 21999.75,
          "bestAsk": 22000.25, "timestamp": "2026-07-21T15:00:00Z"}],
    )

    result = await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
    )

    assert result.status == "Filled"
    assert result.avg_fill_price == pytest.approx(22000.25)
    paths = {call["path"] for call in transport.calls}
    assert paths == {"/api/Auth/loginKey", "/api/Contract/available"}
    assert realtime.starts == 1
    assert adapter.dry_run_report()["dataSource"] == "projectx_provider_read_only"
    await adapter.close()


@pytest.mark.asyncio
async def test_dry_run_supports_topstep_mini_product_fee_and_position_limit(
    tmp_path: Path,
) -> None:
    adapter = ProjectXTopstepAdapter(
        adapter_settings(tmp_path / "nq-state.json", allowed_roots=("NQ",))
    )
    await adapter.place_future_order(
        FutureOrderRequest(symbol="NQ", side="BUY", quantity=1, order_type="MKT")
    )
    await adapter.place_future_order(
        FutureOrderRequest(symbol="NQ", side="SELL", quantity=1, order_type="MKT")
    )
    assert adapter.dry_run_snapshot()["feesPaid"] == pytest.approx(3.78)

    with pytest.raises(BrokerOrderError) as size_error:
        await adapter.place_future_order(
            FutureOrderRequest(symbol="NQ", side="BUY", quantity=6, order_type="MKT")
        )
    assert size_error.value.code == "position_limit_exceeded"


@pytest.mark.asyncio
async def test_dry_run_snapshot_restores_orders_positions_fees_and_risk_state(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    first = ProjectXTopstepAdapter(adapter_settings(state_path))
    await first.start()
    await first.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
    )
    before = first.dry_run_snapshot()

    restored = ProjectXTopstepAdapter(adapter_settings(state_path))
    after = restored.dry_run_snapshot()

    assert after["orders"] == before["orders"]
    assert after["positions"] == before["positions"]
    assert after["feesPaid"] == before["feesPaid"]
    assert after["riskState"] == before["riskState"]
    assert len(await restored.request_executions()) == 1


@pytest.mark.asyncio
async def test_dry_run_restricts_asset_class_symbol_and_position_size(tmp_path: Path) -> None:
    adapter = ProjectXTopstepAdapter(adapter_settings(tmp_path / "state.json"))

    with pytest.raises(BrokerCapabilityError) as stock_error:
        await adapter.place_stock_order(
            StockOrderRequest(symbol="AAPL", side="BUY", quantity=1, order_type="MKT")
        )
    with pytest.raises(BrokerCapabilityError) as future_error:
        await adapter.place_future_order(
            FutureOrderRequest(symbol="ES", side="BUY", quantity=1, order_type="MKT")
        )
    with pytest.raises(BrokerOrderError) as size_error:
        await adapter.place_future_order(
            FutureOrderRequest(symbol="MNQ", side="BUY", quantity=51, order_type="MKT")
        )

    assert stock_error.value.code == "unsupported_instrument"
    assert future_error.value.code == "unsupported_instrument"
    assert size_error.value.code == "position_limit_exceeded"


@pytest.mark.asyncio
async def test_dry_run_halts_after_realtime_equity_reaches_mll(tmp_path: Path) -> None:
    adapter = ProjectXTopstepAdapter(adapter_settings(tmp_path / "state.json"))
    entry = await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
    )
    adapter._bars["MNQ"][-1].close = float(entry.avg_fill_price) - 1001.0
    await adapter.request_market_snapshot({"symbol": "MNQ"})

    snapshot = adapter.dry_run_snapshot()
    report = adapter.dry_run_report()
    assert snapshot["riskState"]["hardBreach"] is True
    assert snapshot["positions"] == []
    assert any(
        transition.get("action") == "emergency_flatten"
        and transition.get("reason") == "equity_floor_breached"
        for transition in snapshot["riskTransitions"]
    )
    assert (
        report["firmRequirementResult"]["breach"]["ruleId"]
        == "equity_floor.trailing_eod_balance"
    )
    assert report["firmRequirementResult"]["breach"]["floor"] == pytest.approx(
        snapshot["riskState"]["equityFloor"]
    )
    with pytest.raises(BrokerOrderError) as exc_info:
        await adapter.place_future_order(
            FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
        )
    assert exc_info.value.code == "account_risk_halt"


@pytest.mark.asyncio
async def test_dry_run_liquidation_buffer_flattens_before_mll_breach(tmp_path: Path) -> None:
    adapter = ProjectXTopstepAdapter(adapter_settings(tmp_path / "state.json"))
    entry = await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
    )
    adapter._bars["MNQ"][-1].close = float(entry.avg_fill_price) - 930.0

    await adapter.request_market_snapshot({"symbol": "MNQ"})
    snapshot = adapter.dry_run_snapshot()

    assert snapshot["riskState"]["hardBreach"] is False
    assert snapshot["positions"] == []
    assert any(
        transition.get("reason") == "equity_floor_liquidation_buffer"
        for transition in snapshot["riskTransitions"]
    )


@pytest.mark.asyncio
async def test_market_close_guard_blocks_new_exposure_and_force_flattens(tmp_path: Path) -> None:
    current = [datetime(2026, 7, 21, 19, 0, tzinfo=UTC)]  # 14:00 CDT
    adapter = ProjectXTopstepAdapter(
        adapter_settings(tmp_path / "state.json", clock=lambda: current[0])
    )
    await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
    )
    current[0] = datetime(2026, 7, 21, 20, 8, tzinfo=UTC)  # 15:08 CDT

    await adapter.get_account_summary()
    assert adapter.dry_run_snapshot()["positions"] == []
    with pytest.raises(BrokerOrderError) as exc_info:
        await adapter.place_future_order(
            FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
        )
    assert exc_info.value.code == "market_close_entry_blocked"


@pytest.mark.asyncio
async def test_reset_local_state_is_explicit_and_persistent(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    adapter = ProjectXTopstepAdapter(adapter_settings(state_path))
    await adapter.place_future_order(
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
    )

    await adapter.reset_local_state()
    snapshot = adapter.dry_run_snapshot()
    restored = ProjectXTopstepAdapter(adapter_settings(state_path)).dry_run_snapshot()

    assert snapshot["orders"] == []
    assert snapshot["positions"] == []
    assert snapshot["feesPaid"] == 0
    assert restored["orders"] == []
    assert restored["riskState"]["hardBreach"] is False


@pytest.mark.parametrize("mode", ["read_only", "provider_api"])
def test_uninstalled_provider_modes_fail_closed(tmp_path: Path, mode: str) -> None:
    with pytest.raises(BrokerCapabilityError) as exc_info:
        ProjectXTopstepAdapter(
            adapter_settings(tmp_path / "state.json", execution_mode=mode)
        )

    assert exc_info.value.code == "projectx_execution_mode_not_implemented"


def test_invalid_or_mismatched_state_is_rejected_without_fallback(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text("not-json", encoding="utf-8")

    with pytest.raises(ValueError, match="invalid ProjectX dry-run state"):
        ProjectXTopstepAdapter(adapter_settings(state_path))


def test_broker_runner_exposes_dry_run_mode_report_and_confirmed_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BROKER_RUNNER_PROJECTX_DRY_RUN_STATE_PATH", str(tmp_path / "api-state.json"))
    settings = BrokerRunnerSettings(
        profile_registry_enabled=True,
        enabled_adapter_ids=("projectx_topstep",),
        default_adapter_id="projectx_topstep",
        service_registry_enabled=False,
        redis_url=None,
    )

    with TestClient(create_app(settings)) as client:
        profiles = client.get("/broker/profiles").json()
        order = client.post(
            "/broker/orders/future",
            json={"symbol": "MNQ", "side": "BUY", "quantity": 1, "order_type": "MKT"},
        )
        report = client.get("/broker/dry-run/report")
        same_mode = client.post(
            "/broker/profiles/projectx_topstep/execution-mode/validate",
            json={"execution_mode": "dry_run"},
        )
        unsafe_mode = client.post(
            "/broker/profiles/projectx_topstep/execution-mode/validate",
            json={"execution_mode": "provider_api"},
        )
        missing_confirmation = client.post("/broker/dry-run/reset", json={})
        reset = client.post("/broker/dry-run/reset", json={"confirm": True})

    assert profiles["active_profile_id"] == "projectx_topstep"
    assert profiles["profiles"][0]["execution_mode"] == "dry_run"
    assert profiles["profiles"][0]["dry_run"] is True
    assert order.status_code == 200
    assert order.json()["adapter_id"] == "projectx_topstep"
    assert report.status_code == 200
    assert report.json()["providerCallCount"] == 0
    assert report.json()["feeProfileId"] == "fee_profile.topstepx_index_futures.2026_08_02"
    assert report.json()["firmRequirementResult"]["status"] in {"incomplete", "failed"}
    assert same_mode.status_code == 200
    assert same_mode.json()["already_active"] is True
    assert unsafe_mode.status_code == 422
    assert unsafe_mode.json()["detail"]["code"] == "broker_provider_activation_confirmation_required"
    assert missing_confirmation.status_code == 422
    assert reset.status_code == 200
    assert reset.json()["report"]["simulatedOrders"] == []


def test_broker_runner_applies_persisted_execution_mode_before_profile_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Redis:
        async def ping(self): return True
        async def get(self, key):
            values = {
                "broker_runner:active_adapter_id": "projectx_topstep",
                "broker_runner:execution_mode:projectx_topstep": "dry_run",
            }
            return values.get(key)
        async def close(self): return None

    class _Manager:
        def __init__(self, _settings): self.client = _Redis()
        async def init_pool(self): return self.client
        async def get_client(self): return self.client
        async def close(self): return None

    monkeypatch.setattr("src.broker_runner.application.RedisClientManager", _Manager)
    monkeypatch.setenv("BROKER_RUNNER_PROJECTX_EXECUTION_MODE", "read_only")
    monkeypatch.setenv(
        "BROKER_RUNNER_PROJECTX_DRY_RUN_STATE_PATH", str(tmp_path / "persisted-state.json")
    )
    settings = BrokerRunnerSettings(
        profile_registry_enabled=True,
        enabled_adapter_ids=("projectx_topstep",),
        default_adapter_id="projectx_topstep",
        service_registry_enabled=False,
        redis_url="redis://localhost:6379/0",
    )

    with TestClient(create_app(settings)) as client:
        profile = client.get("/broker/profiles").json()["profiles"][0]

    assert profile["execution_mode"] == "dry_run"
    assert profile["dry_run"] is True
