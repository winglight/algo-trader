from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.orders import OrderSide, OrderType
from src.orders.manual_protection_projection import attach_stop_projection, last_stop_for_position
from src.orders.performance_service import CurrentPerformanceAccountScope


def position(**changes):
    return {"account":"fake", "symbol":"MNQ", "contractId":50, "openedAt":"2026-11-23T09:24:29Z",
            "positionId":"cycle-A", "ownerId":"MANUAL", "side":"SHORT", "quantity":"1",
            "entryLinks":[{"order_id":"77", "quantity":"1"}], **changes}


def stop():
    links = [{"order_id":"77", "quantity":"1"}]
    return SimpleNamespace(id=7, client_order_id="stp-ref", adapter_order_ref="88", sec_type="FUT", raw_payload={"metadata":{
        "managed_broker_stop":True,
        "strategy_position_scope":{"positionId":"cycle-A","ownerId":"MANUAL","entryLinks":links}}},
        entry_order_links=links, account="fake", adapter_id="ibkr", symbol="MNQ",
        contract_fingerprint="conid:50", metrics_owner_id="MANUAL", order_source="risk",
        position_effect="CLOSE", reduce_only=False, rule_id="spec-ee:manual:broker-stop",
        order_type=OrderType.STOP, side=OrderSide.BUY,
        status="PreSubmitted", broker_native_status="PreSubmitted", adapter_order_id="9", is_deleted=False,
        stop_price=26076.75, remaining_quantity=1)

def test_managed_stop_last_working_not_a_symbol_guess():
    scope = SimpleNamespace(account="fake", adapter_id="ibkr")
    row = stop()
    assert last_stop_for_position([row], position(), scope) == 26076.75
    for changes in ({"account":"other"}, {"contractId":51}, {"positionId":"cycle-B"},
                    {"entryLinks":[{"order_id":"78","quantity":"1"}]}, {"quantity":"2"}):
        assert last_stop_for_position([row], position(**changes), scope) is None
    assert last_stop_for_position([row, row], position(), scope) is None
    for name, value in (("status","Cancelled"), ("broker_native_status","PendingSubmit"),
                        ("remaining_quantity", 0), ("rule_id", "lookalike"), ("position_effect", "OPEN"), ("order_source","manual")):
        modified = SimpleNamespace(**{**vars(row),name:value})
        assert last_stop_for_position([modified], position(), scope) is None


def test_query_selection_is_bounded_to_current_owned_cycles_and_contracts():
    import asyncio
    rows = [position(), position(account="other", contractId=57, positionId="elsewhere"),
            position(ownerId="STRATEGY", contractId=51, positionId="not-manual")]
    reader = AsyncMock(return_value=[stop()])
    performance = SimpleNamespace(repository=SimpleNamespace(list_position_stop_candidates=reader))
    asyncio.run(attach_stop_projection(performance, None, rows,
                                       SimpleNamespace(account="fake", adapter_id="ibkr"), symbol="MNQ"))
    reader.assert_awaited_once_with(symbol="MNQ",account="fake",adapter_id="ibkr",
                                    contracts=("conid:50", "conid:51"),lifecycles=("cycle-A", "not-manual"))
    assert rows[0]["lastManagedStopPrice"] == 26076.75
    assert all("lastManagedStopPrice" not in row for row in rows[1:])


def test_optional_read_finishes_transaction_after_response_deadline():
    import asyncio
    from src.orders.manual_protection_projection import read_stop_projection

    async def check():
        release = asyncio.Event()

        async def read(**kwargs):
            await release.wait()
            return [stop()]

        state = SimpleNamespace()
        reader = AsyncMock(side_effect=read)
        performance = SimpleNamespace(repository=SimpleNamespace(list_position_stop_candidates=reader))
        scope = SimpleNamespace(account="fake", adapter_id="ibkr")
        owned = [position()]
        assert await read_stop_projection(state, performance, None, owned, scope, symbol="MNQ") is owned
        pending = state.stop_projection_task
        assert not pending.done()
        assert await read_stop_projection(state, performance, None, owned, scope, symbol="MNQ") is owned
        reader.assert_awaited_once()
        release.set()
        assert (await pending)[0]["lastManagedStopPrice"] == 26076.75
        assert "lastManagedStopPrice" not in owned[0]
        assert (await read_stop_projection(state, performance, None, owned, scope, symbol="MNQ"))[0][
            "lastManagedStopPrice"] == 26076.75

    asyncio.run(check())


def test_repository_query_matches_sqlite_exact_cycle_even_with_575_unrelated_orders():
    import ast
    import asyncio
    import json
    from pathlib import Path
    import sqlite3
    tree = ast.parse(Path("src/orders/repository.py").read_text())
    method = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
                  and node.name == "list_position_stop_candidates")
    namespace = {"OrderRecord":SimpleNamespace(from_row=dict)}
    exec(compile(ast.Module(body=[method],type_ignores=[]), "repository.py", "exec"), namespace)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE orders (id INTEGER, is_deleted INTEGER, symbol TEXT, adapter_id TEXT,
                  account TEXT, order_type TEXT, metrics_owner_id TEXT, order_source TEXT, rule_id TEXT,
                  status TEXT, contract_fingerprint TEXT, raw_payload TEXT)""")
    def insert(identifier, contract, cycle):
        conn.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
            identifier,0,"MNQ","ibkr","fake","STP","MANUAL","risk","spec-ee:manual:broker-stop",
            "PreSubmitted",contract,cycle))
    for identifier in range(575):
        insert(identifier+1,"conid:50",json.dumps({"metadata":{"strategy_position_scope":{"positionId":"closed"}}}))
    insert(1000,"conid:50","malformed")
    insert(2269,"conid:50",json.dumps({"metadata":{"strategy_position_scope":{"positionId":"current"}}}))
    async def fetch(sql, values):
        return conn.execute(sql, values).fetchall()
    try:
        rows = asyncio.run(namespace["list_position_stop_candidates"](SimpleNamespace(fetch_all=fetch),
            symbol="MNQ", adapter_id="ibkr", account="fake", contracts=("conid:50",), lifecycles=("current",)))
        assert [row["id"] for row in rows] == [2269]
    finally:
        conn.close()


def native_stop(*, status="Submitted", remaining=1, account="fake", contract=50, side="BUY",
                native_id="9", perm_id="88", source="callback_cache.open_orders", price=26075.25):
    return SimpleNamespace(adapter_id="ibkr", adapter_order_id=native_id, adapter_order_ref=perm_id,
        client_order_id="stp-ref", status=status, remaining=remaining, event_time=datetime.now(timezone.utc),
        message={"source": source, "order": {"orderId": native_id, "permId": perm_id, "account": account,
            "orderRef": "stp-ref", "orderType": "STP", "action": side, "auxPrice": price},
            "contract": {"conId": contract, "secType": "FUT"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["MANUAL", "copilot-plan:test", "spec-deployment:4"])
@pytest.mark.parametrize("ledger_status", ["PreSubmitted", "Inactive"])
async def test_fresh_working_stop_for_each_order_owner_is_bound_to_exact_lifecycle(owner, ledger_status):
    scope = CurrentPerformanceAccountScope("ibkr", "paper", "account", "fake", 1, "PAPER")
    row, order = position(ownerId=owner), stop()
    order.metrics_owner_id = owner
    order.status = ledger_status
    order.raw_payload["metadata"]["strategy_position_scope"]["ownerId"] = owner
    snapshot = [row, position(positionId="cycle-B", ownerId=owner)]
    performance = SimpleNamespace(repository=SimpleNamespace(list_position_stop_candidates=AsyncMock(return_value=[order])),
                                  current_account_scope=AsyncMock(return_value=scope))
    broker = SimpleNamespace(request_open_orders=AsyncMock(return_value=[native_stop()]))
    await attach_stop_projection(performance, broker, snapshot, scope, symbol="MNQ")
    assert row["workingBrokerStop"]["ownerId"] == owner
    assert row["workingBrokerStop"]["price"] == 26075.25  # Broker price beats the retained ledger price.
    assert row["workingBrokerStop"]["positionId"] == "cycle-A"
    assert "workingBrokerStop" not in snapshot[1]
    broker.request_open_orders.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"account": "other"}, {"contract": 51}, {"side": "SELL"}, {"remaining": 2},
    {"native_id": "15"}, {"perm_id": "99"}, {"source": "orderStatusEvent"},
    {"status": "PendingCancel"}, {"status": "Filled"}, {"status": "PendingSubmit"}, {"price": 0},
])
async def test_unmatched_or_nonworking_broker_observations_keep_only_the_recorded_price(changes):
    scope = CurrentPerformanceAccountScope("ibkr", "paper", "account", "fake", 1, "PAPER")
    row = position()
    performance = SimpleNamespace(repository=SimpleNamespace(list_position_stop_candidates=AsyncMock(return_value=[stop()])),
                                  current_account_scope=AsyncMock(return_value=scope))
    await attach_stop_projection(performance,
        SimpleNamespace(request_open_orders=AsyncMock(return_value=[native_stop(**changes)])), [row], scope, symbol="MNQ")
    assert "workingBrokerStop" not in row
    assert row["lastManagedStopPrice"] == 26076.75


@pytest.mark.asyncio
async def test_ambiguous_stop_and_account_switch_never_attest_a_working_price():
    scope = CurrentPerformanceAccountScope("ibkr", "paper", "account", "fake", 1, "PAPER")
    switched = CurrentPerformanceAccountScope("ibkr", "paper", "account", "fake", 1, "LIVE")
    for updates, selected in (([native_stop(), native_stop()], scope), ([native_stop()], switched)):
        row = position()
        performance = SimpleNamespace(repository=SimpleNamespace(list_position_stop_candidates=AsyncMock(return_value=[stop()])),
                                      current_account_scope=AsyncMock(return_value=selected))
        await attach_stop_projection(performance,
            SimpleNamespace(request_open_orders=AsyncMock(return_value=updates)), [row], scope, symbol="MNQ")
        assert "workingBrokerStop" not in row
