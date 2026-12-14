from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Mapping

import pytest

from ati_shared_sdk.common.broker.dto import FutureOrderRequest
from ati_shared_sdk.common.broker.errors import BrokerOrderError
from src.broker_adapters.projectx_topstep.client import ProjectXGatewayClient
from src.broker_adapters.projectx_topstep.read_only import ProjectXTopstepReadOnlyAdapter

from .test_projectx_client import FakeTransport, base_responses, client_settings, success


class FakeRealtimeConnection:
    def __init__(self) -> None:
        self.starts = 0
        self.closes = 0

    async def start(self) -> None:
        self.starts += 1

    async def close(self) -> None:
        self.closes += 1


def archived_result_examples() -> dict[str, list[Any]]:
    return {
            "/api/Position/searchOpen": [
                success(
                    positions=[
                        {
                            "id": 1,
                            "accountId": 123,
                            "contractId": "CON.F.US.MNQ.U26",
                            "creationTimestamp": "2026-07-21T14:00:00Z",
                            "type": 1,
                            "size": 2,
                            "averagePrice": 22000,
                        }
                    ]
                )
            ],
            "/api/Order/searchOpen": [
                success(
                    orders=[
                        {
                            "id": 11,
                            "accountId": 123,
                            "contractId": "CON.F.US.MNQ.U26",
                            "creationTimestamp": "2026-07-21T14:01:00Z",
                            "updateTimestamp": "2026-07-21T14:01:00Z",
                            "status": 1,
                            "type": 1,
                            "side": 1,
                            "size": 2,
                            "fillVolume": 0,
                            "limitPrice": 22100,
                        }
                    ]
                )
            ],
            "/api/Trade/search": [
                success(
                    trades=[
                        {
                            "id": 21,
                            "accountId": 123,
                            "contractId": "CON.F.US.MNQ.U26",
                            "creationTimestamp": "2026-07-21T13:00:00Z",
                            "price": 22000,
                            "profitAndLoss": None,
                            "fees": 0.61,
                            "side": 0,
                            "size": 1,
                            "voided": False,
                            "orderId": 10,
                        }
                    ]
                )
            ],
        }


def build_adapter() -> tuple[ProjectXTopstepReadOnlyAdapter, FakeTransport, FakeRealtimeConnection]:
    transport = FakeTransport(base_responses())
    client = ProjectXGatewayClient(client_settings(), transport=transport)
    realtime = FakeRealtimeConnection()
    adapter = ProjectXTopstepReadOnlyAdapter(
        {**client_settings(), "execution_mode": "read_only"},
        client=client,
        realtime_connections=[realtime],
    )
    return adapter, transport, realtime


async def push_result_examples(adapter):
    examples = archived_result_examples()
    for target, path, collection in (
        ("GatewayUserPosition", "/api/Position/searchOpen", "positions"),
        ("GatewayUserOrder", "/api/Order/searchOpen", "orders"),
        ("GatewayUserTrade", "/api/Trade/search", "trades"),
    ):
        await adapter._handle_realtime_event(target, examples[path][0][collection])


def assert_no_result_queries(transport):
    assert {call["path"] for call in transport.calls}.isdisjoint({
        "/api/Position/searchOpen", "/api/Order/searchOpen", "/api/Order/search", "/api/Trade/search",
    })


@pytest.mark.asyncio
async def test_read_only_start_consumes_callbacks_without_downloading_results() -> None:
    adapter, transport, realtime = build_adapter()
    await adapter.start()
    empty = adapter.read_only_report()
    assert adapter.connection_state_snapshot().connected is True
    assert realtime.starts == 1
    assert empty["localSimulatedOrderCount"] == 0
    assert empty["resultSource"] == "projectx_user_hub"
    assert not empty["ordersComplete"] and not empty["positionsComplete"] and not empty["executionsComplete"]
    assert await adapter.get_positions() == []
    assert await adapter.get_account_pnl() == {"RealizedPnL": None, "UnrealizedPnL": None}
    await push_result_examples(adapter)
    positions = await adapter.get_positions()
    orders = await adapter.request_open_orders()
    assert positions[0].symbol == "MNQ" and positions[0].position == 2
    assert orders[0].adapter_order_id == "11"
    assert orders[0].message["source"] == "user_hub"
    assert orders[0].adapter_metadata["native"]["executionMode"] == "read_only"
    assert len(await adapter.request_executions(datetime(2026, 7, 21, tzinfo=UTC))) == 1
    assert await adapter.request_completed_orders() == []
    assert {call["path"] for call in transport.calls} >= {"/api/Account/search", "/api/Contract/available"}
    assert_no_result_queries(transport)
    await adapter.close()


@pytest.mark.asyncio
async def test_read_only_report_projection_is_available() -> None:
    adapter, _, _ = build_adapter()
    await adapter.start()

    report = adapter.read_only_report()

    assert report["executionMode"] == "read_only"
    assert report["activeContract"]["activeContract"] is True
    assert report["providerCallCounts"]["account"] == 1
    assert report["localSimulatedOrderCount"] == 0
    await adapter.close()


@pytest.mark.asyncio
async def test_read_only_rejects_all_order_mutations_without_order_api_call() -> None:
    adapter, transport, _ = build_adapter()
    await adapter.start()
    before = list(transport.calls)

    with pytest.raises(BrokerOrderError) as place_error:
        await adapter.place_future_order(
            FutureOrderRequest(symbol="MNQ", side="BUY", quantity=1, order_type="MKT")
        )
    with pytest.raises(BrokerOrderError) as cancel_error:
        await adapter.cancel_order(11)

    assert place_error.value.code == "read_only_mode"
    assert cancel_error.value.code == "read_only_mode"
    assert transport.calls == before
    assert all(call["path"] not in {"/api/Order/place", "/api/Order/cancel"} for call in transport.calls)
    assert adapter.read_only_report()["localSimulatedOrderCount"] == 0
    await adapter.close()


@pytest.mark.asyncio
async def test_read_only_user_and_market_events_update_cache_and_handlers() -> None:
    adapter, _, _ = build_adapter()
    account_updates = []
    position_updates = []
    trade_updates = []

    async def account_handler(items: object) -> None:
        account_updates.append(items)

    async def position_handler(items: object) -> None:
        position_updates.append(items)

    async def trade_handler(item: object) -> None:
        trade_updates.append(item)

    adapter.set_account_update_handler(account_handler)
    adapter.set_position_update_handler(position_handler)
    adapter.set_trade_update_handler(trade_handler)
    await adapter.start()
    await adapter._handle_realtime_event(
        "GatewayUserAccount",
        [{"id": 123, "name": "TOPSTEP-123", "balance": 50100, "canTrade": True}],
    )
    await adapter._handle_realtime_event(
        "GatewayUserPosition",
        [{"id": 1, "accountId": 123, "contractId": "CON.F.US.MNQ.U26", "type": 1, "size": 0, "averagePrice": 22000}],
    )
    await adapter._handle_realtime_event(
        "GatewayUserOrder",
        [{"id": 11, "accountId": 123, "contractId": "CON.F.US.MNQ.U26", "status": 2, "size": 2, "fillVolume": 2, "filledPrice": 22100, "updateTimestamp": "2026-07-21T15:00:00Z"}],
    )
    await adapter._handle_realtime_event(
        "GatewayQuote",
        [{"symbol": "F.US.MNQ", "lastPrice": 22100, "bestBid": 22099.75, "bestAsk": 22100.25, "timestamp": "2026-07-21T15:00:00Z"}],
    )

    report = adapter.read_only_report()
    market = await adapter.request_market_snapshot({"symbol": "MNQ"})
    assert report["account"]["balance"] == 50100
    assert report["positions"] == []
    assert report["openOrders"] == []
    assert market["last"] == 22100
    assert market["source"] == "projectx.market_hub"
    assert account_updates
    assert position_updates
    assert trade_updates
    await adapter.close()


@pytest.mark.asyncio
async def test_read_only_reconnect_discards_previous_connection_observations() -> None:
    adapter, transport, realtime = build_adapter()
    transport.responses["/api/Auth/loginKey"].append(success(token="jwt-token-2"))
    resubscribed = []

    async def resubscribe() -> None:
        resubscribed.append(adapter.read_only_report()["positions"])

    adapter.add_resub_task(resubscribe)
    await adapter.start()
    await push_result_examples(adapter)
    assert len(await adapter.get_positions()) == 1
    await adapter.reconnect(reason="test_disconnect")
    assert realtime.starts == 2
    assert resubscribed == [[]]
    assert await adapter.get_positions() == []
    assert await adapter.request_open_orders() == []
    assert await adapter.request_executions(datetime(2026, 7, 21, tzinfo=UTC)) == []
    assert_no_result_queries(transport)
    await adapter.close()


@pytest.mark.asyncio
async def test_read_only_keeps_terminal_callbacks_without_reopening_on_late_events() -> None:
    adapter, transport, _ = build_adapter()
    await adapter.start()
    await push_result_examples(adapter)
    (working,) = adapter.read_only_report()["openOrders"]
    completed = {**working, "status":2, "updateTimestamp":"2026-07-21T15:00:00Z"}
    await adapter._handle_realtime_event("GatewayUserOrder", [completed])
    await adapter._handle_realtime_event("GatewayUserOrder", [working])
    assert await adapter.request_open_orders() == []
    (terminal,) = await adapter.request_completed_orders()
    assert terminal.adapter_order_id == "11" and terminal.status == "Filled"
    (trade,) = adapter.read_only_report()["recentTrades"]
    await adapter._handle_realtime_event("GatewayUserTrade", [{**trade, "voided": True}])
    await adapter._handle_realtime_event("GatewayUserTrade", [trade])
    assert await adapter.request_executions(datetime(2026, 7, 21, tzinfo=UTC)) == []
    await adapter._handle_stream_state("user", "disconnected")
    assert adapter.read_only_report()["recentTrades"] == []
    assert_no_result_queries(transport)
    await adapter.close()


@pytest.mark.asyncio
async def test_realtime_trade_builds_completed_bar_after_history_seed() -> None:
    responses = base_responses()
    responses["/api/History/retrieveBars"] = [
        success(bars=[{"t": "2026-07-21T14:59:00Z", "o": 21990, "h": 21995,
                       "l": 21989, "c": 21994, "v": 10}])
    ]
    transport = FakeTransport(responses)
    client = ProjectXGatewayClient(client_settings(), transport=transport)
    adapter = ProjectXTopstepReadOnlyAdapter(
        {**client_settings(), "execution_mode": "read_only"},
        client=client,
        realtime_connections=[FakeRealtimeConnection()],
    )
    await adapter.start()
    stream = await adapter.stream_historical_bars(
        {"symbol": "MNQ"}, bar_size="1 min", keep_up_to_date=True
    )
    assert (await anext(stream)).close == 21994
    await adapter._handle_realtime_event(
        "GatewayContractTrade",
        [{"contractId": "CON.F.US.MNQ.U26", "price": 22000, "size": 2,
          "timestamp": "2026-07-21T15:00:10Z"}],
    )
    await adapter._handle_realtime_event(
        "GatewayContractTrade",
        [{"contractId": "CON.F.US.MNQ.U26", "price": 22001, "size": 1,
          "timestamp": "2026-07-21T15:01:01Z"}],
    )

    completed = await anext(stream)
    assert completed.time.isoformat() == "2026-07-21T15:00:00+00:00"
    assert (completed.open, completed.close, completed.volume) == (22000, 22000, 2)
    await stream.aclose()
    await adapter.close()


def test_read_only_manifest_exposes_mode_without_credentials() -> None:
    adapter, _, _ = build_adapter()
    manifest = adapter.manifest()
    report = adapter.read_only_report()

    assert manifest.capabilities.native["executionMode"] == "read_only"
    serialized = repr((manifest, report))
    assert "secret-key" not in serialized
    assert "user-1" not in serialized


@pytest.mark.asyncio
async def test_idle_adapter_does_not_query_results_or_repeat_authentication() -> None:
    import asyncio
    adapter, transport, realtime = build_adapter()
    await adapter.start()
    try:
        calls = dict(adapter._client.call_counts)
        for _ in range(30):
            await asyncio.sleep(0)
        assert dict(adapter._client.call_counts) == calls
        assert_no_result_queries(transport)
        assert not hasattr(adapter, '_reconciliation_task')
        original_task = adapter._token_refresh_task
        adapter._ensure_token_refresh()
        assert adapter._token_refresh_task is original_task
        await adapter.disconnect()
        assert adapter._token_refresh_task is None
    finally:
        await adapter.close()


@pytest.mark.asyncio
async def test_authentication_failure_does_not_schedule_repeated_requests() -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    adapter, _, _ = build_adapter()
    changed = asyncio.Event()
    adapter._client = SimpleNamespace(authentication_changed=changed,
        authentication_refresh_delay=0, authenticate=AsyncMock(side_effect=ValueError('rejected')))
    task = asyncio.create_task(adapter._token_refresh_loop())
    for _ in range(30):
        await asyncio.sleep(0)
    adapter._client.authenticate.assert_awaited_once()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
