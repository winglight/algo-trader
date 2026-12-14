from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ati_shared_sdk.common.broker.dto import FutureOrderRequest
from ati_shared_sdk.common.broker.errors import BrokerConnectionError, BrokerOrderError
from ati_shared_sdk.common.execution_templates import RISK_TOPSTEP_50K
from src.broker_adapters.projectx_topstep.client import ProjectXGatewayClient
from src.broker_adapters.projectx_topstep.provider_api import ProjectXTopstepProviderAdapter

from .test_projectx_client import FakeTransport, base_responses, client_settings, success
from .test_projectx_read_only_adapter import FakeRealtimeConnection


NOW = datetime(2026, 7, 21, 15, 0, tzinfo=UTC)  # 10:00 CDT


def write_flat_dry_run(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "adapterId": "projectx_topstep",
                "executionMode": "dry_run",
                "account": "TOPSTEP-DRYRUN-50K",
                "feeProfileId": "fee_profile.topstepx_index_futures.2026_08_02",
                "positions": [],
                "orders": [],
            }
        ),
        encoding="utf-8",
    )


def provider_settings(state_path: Path, **overrides: Any) -> dict[str, Any]:
    return {
        **client_settings(active_contract_id="CON.F.US.MNQ.U26"),
        "execution_mode": "provider_api",
        "provider_api_activation_enabled": True,
        "local_personal_device_attested": True,
        "local_device_id": "mac-mini-local-1",
        "confirmed_account": "TOPSTEP-123",
        "template_hash": RISK_TOPSTEP_50K.template_hash,
        "provider_equity_floor": 48000,
        "state_path": str(state_path),
        "clock": lambda: NOW,
        **overrides,
    }


def build_provider(
    tmp_path: Path,
    responses: dict[str, list[Any]],
) -> tuple[ProjectXTopstepProviderAdapter, FakeTransport]:
    state_path = tmp_path / "dry-run-state.json"
    write_flat_dry_run(state_path)
    transport = FakeTransport(responses)
    settings = provider_settings(state_path)
    client = ProjectXGatewayClient(settings, transport=transport, clock=lambda: NOW)
    adapter = ProjectXTopstepProviderAdapter(
        settings,
        client=client,
        realtime_connections=[FakeRealtimeConnection()],
    )
    return adapter, transport


async def observe_flat(adapter: ProjectXTopstepProviderAdapter) -> None:
    await adapter._handle_realtime_event("GatewayUserPosition", [
        {"id": 77, "accountId": 123, "contractId": "CON.F.US.MNQ.U26", "type": 1, "size": 0}
    ])


async def arm(adapter: ProjectXTopstepProviderAdapter) -> None:
    await observe_flat(adapter)
    await adapter._handle_realtime_event(
        "GatewayQuote",
        [
            {
                "symbol": "F.US.MNQ",
                "lastPrice": 22000,
                "bestBid": 21999.75,
                "bestAsk": 22000.25,
                "timestamp": NOW.isoformat(),
            }
        ],
    )
    await adapter.arm_provider_execution(
        {
            "account": "TOPSTEP-123",
            "contractId": "CON.F.US.MNQ.U26",
            "templateHash": RISK_TOPSTEP_50K.template_hash,
            "quantity": 1,
            "localDeviceId": "mac-mini-local-1",
            "confirm": True,
        }
    )


@pytest.mark.asyncio
async def test_provider_starts_disarmed_and_requires_exact_confirmation(tmp_path: Path) -> None:
    adapter, _ = build_provider(tmp_path, base_responses())
    await adapter.start()

    assert adapter.provider_status()["armed"] is False
    assert adapter.provider_status()["killSwitch"] is True
    with pytest.raises(BrokerOrderError) as bad_confirmation:
        await adapter.arm_provider_execution({"confirm": True})
    with pytest.raises(BrokerOrderError) as unobserved:
        await adapter.arm_provider_execution(
            {"account": "TOPSTEP-123", "contractId": "CON.F.US.MNQ.U26",
             "templateHash": RISK_TOPSTEP_50K.template_hash, "quantity": 1,
             "localDeviceId": "mac-mini-local-1", "confirm": True}
        )
    with pytest.raises(BrokerOrderError) as not_armed:
        await adapter.place_future_order(
            FutureOrderRequest(
                symbol="MNQ",
                side="BUY",
                quantity=1,
                order_type="MKT",
                client_order_id="strategy-1-order-1",
            )
        )
    assert bad_confirmation.value.code == "provider_activation_confirmation_invalid"
    assert unobserved.value.code == "provider_position_unobserved"
    assert not_armed.value.code == "provider_execution_not_armed"
    assert (tmp_path / "dry-run-state.provider-activation-archive.json").exists()
    await adapter.close()


@pytest.mark.asyncio
async def test_provider_places_exactly_one_mnq_order_with_brackets(tmp_path: Path) -> None:
    responses = base_responses()
    responses["/api/Order/place"] = [success(orderId=9001)]
    adapter, transport = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)
    assert adapter.provider_status()["quote"] == {
        "symbol": "MNQ",
        "bid": 21999.75,
        "ask": 22000.25,
        "last": 22000.0,
        "timestamp": NOW.isoformat(),
    }

    result = await adapter.place_future_order(
        FutureOrderRequest(
            symbol="MNQ",
            local_symbol="MNQU6",
            side="BUY",
            quantity=1,
            order_type="MKT",
            client_order_id="strategy-1-order-1",
            adapter_parameters={"stopLossTicks": 40, "takeProfitTicks": 80},
        )
    )

    mutation_calls = [call for call in transport.calls if call["path"] == "/api/Order/place"]
    assert len(mutation_calls) == 1
    assert mutation_calls[0]["body"] == {
        "accountId": 123,
        "contractId": "CON.F.US.MNQ.U26",
        "type": 2,
        "side": 0,
        "size": 1,
        "limitPrice": None,
        "stopPrice": None,
        "trailPrice": None,
        "customTag": "strategy-1-order-1",
        "stopLossBracket": {"ticks": 40, "type": 4},
        "takeProfitBracket": {"ticks": 80, "type": 1},
    }
    assert result.adapter_order_id == "9001"
    assert result.status == "PendingSubmit"
    assert result.adapter_id == "projectx_topstep"
    await adapter.close()


@pytest.mark.asyncio
async def test_provider_idempotency_returns_existing_order_without_duplicate_place(
    tmp_path: Path,
) -> None:
    responses = base_responses()
    adapter, transport = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)
    await adapter._handle_realtime_event("GatewayUserOrder", [{
        "id": 9001, "accountId": 123, "contractId": "CON.F.US.MNQ.U26", "status": 1, "size": 1,
        "fillVolume": 0, "side": 0, "type": 2, "customTag": "strategy-1-order-1", "creationTimestamp": NOW.isoformat(),
    }])

    result = await adapter.place_future_order(
        FutureOrderRequest(
            symbol="MNQ",
            side="BUY",
            quantity=1,
            order_type="MKT",
            client_order_id="strategy-1-order-1",
        )
    )

    assert result.adapter_order_id == "9001"
    assert all(call["path"] != "/api/Order/place" for call in transport.calls)
    await adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("connection_change", ["none", "reconnect", "restart"])
async def test_provider_keeps_a_working_receipt_until_the_original_terminal_callback(
    tmp_path: Path, connection_change: str,
) -> None:
    responses = base_responses()
    responses["/api/Order/place"] = [success(orderId=9001)]
    adapter, first_transport = build_provider(tmp_path, responses)
    request = FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT",
                                 client_order_id="retained-working-order")
    await adapter.start()
    await arm(adapter)
    await adapter.place_future_order(request)
    current_transport = first_transport
    if connection_change == "restart":
        await adapter.close()
        adapter, current_transport = build_provider(tmp_path, base_responses())
        await adapter.start()
    elif connection_change == "reconnect":
        current_transport.responses["/api/Auth/loginKey"].append(success(token="new-user-hub-session"))
        await adapter.reconnect(reason="user_hub_gap")

    try:
        with pytest.raises(BrokerOrderError) as blocked:
            await arm(adapter)
        assert blocked.value.code == "provider_activation_open_orders"
        working, = await adapter.request_open_orders()
        assert working.adapter_order_id == "9001"
        assert working.message["source"] == "callback_cache.open_orders"
        provider_time = (NOW-timedelta(milliseconds=100)).isoformat()
        terminal = {"id": 9001, "accountId": 123, "contractId": "CON.F.US.MNQ.U26",
                    "status": 3, "size": 1, "fillVolume": 0, "side": 0, "type": 2,
                    "creationTimestamp": provider_time, "updateTimestamp": provider_time}
        await adapter._handle_realtime_event("GatewayUserOrder", [{**terminal, "accountId": 456}])
        with pytest.raises(BrokerOrderError) as foreign:
            await arm(adapter)
        assert foreign.value.code == "provider_activation_open_orders"
        await adapter._handle_realtime_event("GatewayUserOrder", [terminal])
        assert await adapter.request_open_orders() == []
        await arm(adapter)
        assert (await adapter.place_future_order(request)).status == "Cancelled"
    finally:
        await adapter.close()

    adapter, restarted_transport = build_provider(tmp_path, base_responses())
    try:
        await adapter.start()
        await adapter._handle_realtime_event("GatewayUserOrder", [{**terminal, "status": 1}])
        assert await adapter.request_open_orders() == []
        await arm(adapter)
        assert (await adapter.place_future_order(request)).status == "Cancelled"
    finally:
        await adapter.close()
    calls = first_transport.calls + ([] if first_transport is current_transport else current_transport.calls) + restarted_transport.calls
    assert sum(call["path"] == "/api/Order/place" for call in calls) == 1
    assert not any(call["path"] in {"/api/Order/search", "/api/Order/searchOpen",
                                    "/api/Position/searchOpen", "/api/Trade/search"} for call in calls)


@pytest.mark.asyncio
async def test_provider_uncertain_order_waits_for_correlated_callback_without_retry(tmp_path: Path) -> None:
    responses = base_responses()
    responses["/api/Order/place"] = [BrokerConnectionError("connection reset")]
    adapter, transport = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)
    request = FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT",
        client_order_id="strategy-1-order-1")

    with pytest.raises(BrokerOrderError) as unknown:
        await adapter.place_future_order(request)
    assert unknown.value.code == "order_outcome_uncertain"
    assert adapter.provider_status()["unresolvedOrderOutcome"]

    event = {"id": 9001, "accountId": 123, "contractId": "CON.F.US.MNQ.U26", "status": 2,
             "size": 1, "fillVolume": 1, "side": 0, "type": 2, "customTag": request.client_order_id,
             "creationTimestamp": NOW.isoformat()}
    await adapter._handle_realtime_event("GatewayUserOrder", [{**event, "accountId": 987}])
    assert adapter.provider_status()["unresolvedOrderOutcome"]
    await adapter._handle_realtime_event("GatewayUserOrder", [event])
    assert not adapter.provider_status()["unresolvedOrderOutcome"]
    assert adapter.provider_status()["armed"] is False
    assert len([call for call in transport.calls if call["path"] == "/api/Order/place"]) == 1
    assert all(call["path"] != "/api/Order/search" for call in transport.calls)
    await adapter.close()

    restarted, other = build_provider(tmp_path, base_responses())
    await restarted.start()
    await arm(restarted)
    assert (await restarted.place_future_order(request)).adapter_order_id == "9001"
    assert all(call["path"] not in {"/api/Order/place", "/api/Order/search"} for call in other.calls)
    await restarted.close()


@pytest.mark.asyncio
async def test_provider_known_rejection_is_reported_without_retry_or_uncertain_recovery(
    tmp_path: Path,
) -> None:
    responses = base_responses()
    responses["/api/Order/place"] = [
        {"success": False, "errorCode": 7, "errorMessage": "account disabled"}
    ]
    adapter, transport = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)

    with pytest.raises(BrokerOrderError) as exc_info:
        await adapter.place_future_order(
            FutureOrderRequest(
                symbol="MNQ",
                side="BUY",
                quantity=1,
                order_type="MKT",
                client_order_id="known-rejection",
            )
        )

    assert exc_info.value.code == "provider_operation_rejected"
    assert len([call for call in transport.calls if call["path"] == "/api/Order/place"]) == 1
    assert all(call["path"] != "/api/Order/search" for call in transport.calls)
    await adapter.close()


@pytest.mark.asyncio
async def test_provider_preflight_rejects_quantity_stale_quote_and_mll_buffer(
    tmp_path: Path,
) -> None:
    responses = base_responses()
    adapter, _ = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)

    with pytest.raises(BrokerOrderError) as quantity_error:
        await adapter.place_future_order(
            FutureOrderRequest(
                symbol="MNQ",
                side="BUY",
                quantity=2,
                order_type="MKT",
                client_order_id="quantity-2",
            )
        )
    adapter._quote["timestamp"] = "2026-07-21T14:00:00Z"
    with pytest.raises(BrokerOrderError) as stale_error:
        await adapter.place_future_order(
            FutureOrderRequest(
                symbol="MNQ",
                side="BUY",
                quantity=1,
                order_type="MKT",
                client_order_id="stale-quote",
            )
        )
    adapter._quote["timestamp"] = NOW.isoformat()
    adapter._account["balance"] = 48149
    with pytest.raises(BrokerOrderError) as mll_error:
        await adapter.place_future_order(
            FutureOrderRequest(
                symbol="MNQ",
                side="BUY",
                quantity=1,
                order_type="MKT",
                client_order_id="mll-buffer",
            )
        )

    assert quantity_error.value.code == "provider_quantity_limit"
    assert stale_error.value.code == "provider_quote_stale"
    assert mll_error.value.code == "account_risk_halt"
    await adapter.close()


@pytest.mark.asyncio
async def test_provider_blocks_new_exposure_during_topstep_close_window(
    tmp_path: Path,
) -> None:
    responses = base_responses()
    adapter, transport = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)
    adapter._provider_clock = lambda: datetime(2026, 7, 21, 20, 6, tzinfo=UTC)  # 15:06 CDT

    with pytest.raises(BrokerOrderError) as exc_info:
        await adapter.place_future_order(
            FutureOrderRequest(
                symbol="MNQ",
                side="BUY",
                quantity=1,
                order_type="MKT",
                client_order_id="close-window",
            )
        )

    assert exc_info.value.code == "market_close_entry_blocked"
    assert all(call["path"] != "/api/Order/place" for call in transport.calls)
    await adapter.close()


@pytest.mark.asyncio
async def test_provider_emits_partial_fill_state_from_user_stream(tmp_path: Path) -> None:
    adapter, _ = build_provider(tmp_path, base_responses())
    updates = []
    async def capture(update):
        updates.append(update)

    adapter.set_trade_update_handler(capture)
    await adapter.start()

    await adapter._handle_realtime_event(
        "GatewayUserOrder",
        [
            {
                "id": 9001,
                "accountId": 123,
                "contractId": "CON.F.US.MNQ.U26",
                "status": 1,
                "size": 1,
                "fillVolume": 0.5,
                "filledPrice": 22000.25,
                "customTag": "partial-fill",
                "creationTimestamp": NOW.isoformat(),
                "updateTimestamp": NOW.isoformat(),
            }
        ],
    )

    assert len(updates) == 1
    assert updates[0].filled == 0.5
    assert updates[0].remaining == 0.5
    assert updates[0].status == "Submitted"
    assert updates[0].adapter_metadata["native"]["executionMode"] == "provider_api"
    await adapter.close()


@pytest.mark.asyncio
async def test_provider_kill_switch_cancels_then_flattens_and_disarms(tmp_path: Path) -> None:
    responses = base_responses()
    responses["/api/Order/cancel"] = [success()]
    responses["/api/Position/closeContract"] = [success()]
    adapter, transport = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)
    adapter._orders = [{"id": 88, "status": 1}]
    adapter._positions = [
        {"id": 77, "accountId": 123, "contractId": "CON.F.US.MNQ.U26", "type": 1, "size": 1, "averagePrice": 22000}
    ]

    status = await adapter.engage_kill_switch(reason="operator test")

    assert status["armed"] is False
    assert status["killSwitch"] is True
    mutations = [call["path"] for call in transport.calls if "mutation" not in call]
    assert "/api/Order/cancel" in mutations
    assert "/api/Position/closeContract" in mutations
    await adapter.close()


@pytest.mark.asyncio
async def test_provider_realtime_mll_buffer_automatically_engages_kill_switch(
    tmp_path: Path,
) -> None:
    responses = base_responses()
    responses["/api/Position/closeContract"] = [success()]
    adapter, transport = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)
    adapter._positions = [
        {
            "id": 77,
            "accountId": 123,
            "contractId": "CON.F.US.MNQ.U26",
            "type": 1,
            "size": 1,
            "averagePrice": 22000,
        }
    ]

    await adapter._handle_realtime_event(
        "GatewayQuote",
        [
            {
                "symbol": "F.US.MNQ",
                "lastPrice": 21050,
                "bestBid": 21049.75,
                "bestAsk": 21050.25,
                "timestamp": NOW.isoformat(),
            }
        ],
    )

    assert adapter.provider_status()["killSwitch"] is True
    assert adapter.provider_status()["armed"] is False
    assert adapter.provider_status()["audit"][-1]["reason"] == "maximum_loss_liquidation_buffer"
    assert len(
        [call for call in transport.calls if call["path"] == "/api/Position/closeContract"]
    ) == 1
    await adapter.close()


@pytest.mark.asyncio
async def test_provider_modify_partial_close_and_flatten_use_explicit_endpoints(
    tmp_path: Path,
) -> None:
    responses = base_responses()
    responses["/api/Order/modify"] = [success()]
    responses["/api/Position/partialCloseContract"] = [success()]
    responses["/api/Position/closeContract"] = [success()]
    adapter, transport = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)

    await adapter.modify_order(88, quantity=1, limit_price=22010)
    await adapter.partial_close_position(1)
    await adapter.flatten_position()

    mutation_paths = [call["path"] for call in transport.calls]
    assert "/api/Order/modify" in mutation_paths
    assert "/api/Position/partialCloseContract" in mutation_paths
    assert "/api/Position/closeContract" in mutation_paths
    await adapter.close()


def test_provider_constructor_rejects_missing_local_activation_controls(tmp_path: Path) -> None:
    state_path = tmp_path / "dry-run-state.json"
    write_flat_dry_run(state_path)
    settings = provider_settings(state_path, local_personal_device_attested=False)

    with pytest.raises(ValueError, match="local personal device"):
        ProjectXTopstepProviderAdapter(settings)


@pytest.mark.asyncio
async def test_provider_risk_floor_is_monotonic_across_restart(tmp_path: Path) -> None:
    first, _ = build_provider(tmp_path, base_responses())
    await first.start()
    first._provider_risk_state.equity_floor = 48_500
    first._equity_floor = 48_500
    first._persist_provider_risk_state()
    await first.close()

    second, _ = build_provider(tmp_path, base_responses())
    await second.start()

    assert second.provider_status()["equityFloor"] == 48_500
    assert second.provider_status()["riskStatePersistedAt"] is not None
    await second.close()


@pytest.mark.asyncio
async def test_provider_advances_eod_floor_while_flat(tmp_path: Path) -> None:
    adapter, _ = build_provider(tmp_path, base_responses())
    await adapter.start()
    await observe_flat(adapter)
    await adapter._handle_realtime_event(
        "GatewayUserAccount",
        [{"id": 123, "name": "TOPSTEP-123", "balance": 50_500,
          "canTrade": True, "simulated": True}],
    )
    adapter._provider_clock = lambda: datetime(2026, 7, 22, 22, 1, tzinfo=UTC)
    await adapter._handle_realtime_event(
        "GatewayUserAccount",
        [{"id": 123, "name": "TOPSTEP-123", "balance": 50_500,
          "canTrade": True, "simulated": True}],
    )

    assert adapter.provider_status()["equityFloor"] == 48_500
    await adapter.close()


@pytest.mark.asyncio
async def test_uncertain_order_intent_survives_restart_and_blocks_arming(
    tmp_path: Path,
) -> None:
    responses = base_responses()
    responses["/api/Order/place"] = [BrokerConnectionError("connection reset")]
    first, _ = build_provider(tmp_path, responses)
    await first.start()
    await arm(first)
    with pytest.raises(BrokerOrderError) as uncertain:
        await first.place_future_order(
            FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT",
                               client_order_id="uncertain-restart")
        )
    assert uncertain.value.code == "order_outcome_uncertain"
    assert first.provider_status()["unresolvedOrderOutcome"] is True
    await first.close()

    restart_responses = base_responses()
    second, _ = build_provider(tmp_path, restart_responses)
    await second.start()
    await second._handle_realtime_event(
        "GatewayQuote",
        [{"symbol": "F.US.MNQ", "lastPrice": 22000, "bestBid": 21999.75,
          "bestAsk": 22000.25, "timestamp": NOW.isoformat()}],
    )
    with pytest.raises(BrokerOrderError) as blocked:
        await second.arm_provider_execution(
            {"account": "TOPSTEP-123", "contractId": "CON.F.US.MNQ.U26",
             "templateHash": RISK_TOPSTEP_50K.template_hash, "quantity": 1,
             "localDeviceId": "mac-mini-local-1", "confirm": True}
        )
    assert blocked.value.code == "provider_order_outcome_unresolved"
    await second.close()


@pytest.mark.asyncio
async def test_provider_serializes_concurrent_order_mutations(tmp_path: Path) -> None:
    responses = base_responses()
    responses["/api/Order/place"] = [success(orderId=9001)]
    adapter, transport = build_provider(tmp_path, responses)
    await adapter.start()
    await arm(adapter)
    requests = [
        FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT",
                           client_order_id=f"concurrent-{index}")
        for index in (1, 2)
    ]

    results = await asyncio.gather(
        *(adapter.place_future_order(request) for request in requests),
        return_exceptions=True,
    )

    assert len([call for call in transport.calls if call["path"] == "/api/Order/place"]) == 1
    assert sum(not isinstance(item, Exception) for item in results) == 1
    errors = [item for item in results if isinstance(item, BrokerOrderError)]
    assert errors[0].code == "provider_open_order_exists"
    await adapter.close()
