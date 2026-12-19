import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from src.orders.order_performance import enrich_order_payloads, project_order_pnl


def fill(
    order,
    side,
    effect,
    qty,
    price,
    *,
    fee=1,
    day="15",
    minute=0,
    links=(),
    account="TEST",
    adapter="test",
    execution=None,
):
    return {
        "adapter_execution_id": execution or f"execution-{order}",
        "order_id": str(order),
        "adapter_id": adapter,
        "account": account,
        "contract_fingerprint": "conid:1",
        "symbol": "QQQ",
        "sec_type": "STK",
        "fill_time": f"2026-10-{day}T14:{minute:02}:00Z",
        "quantity": qty,
        "price": price,
        "commission": fee,
        "currency": "USD",
        "commission_currency": "USD",
        "price_multiplier": 1,
        "side": side,
        "position_effect": effect,
        "metrics_owner_id": "test-owner",
        "entry_order_links": [{"order_id": str(o), "quantity": q} for o, q in links],
        "realized_pnl": 813,
    }


def snapshot(rows, policy="paper_matched_only"):
    return PerformanceLedger(rows).snapshot(reporting_policy=policy)


def test_broker_pnl_is_not_the_order_total_and_snapshot_is_immutable():
    s = snapshot(
        [
            fill(1, "BUY", "OPEN", 100, 100),
            fill(2, "SELL", "CLOSE", 100, 104, minute=1, links=[(1, 100)]),
        ]
    )
    before = deepcopy(s)
    assert project_order_pnl(s, {"2"})["pnl"] == 398
    assert project_order_pnl(s, {"1"})["pnl"] is None
    assert s == before


def test_order_history_distinguishes_verified_opening_zero_from_missing_pnl(monkeypatch):
    ledger = PerformanceLedger([
        fill(1, "BUY", "OPEN", 2, 100),
        fill(2, "SELL", "CLOSE", 2, 104, minute=1, links=[(1, 2)]),
        fill(3, "BUY", "OPEN", 2, 100, minute=2, fee=None),
        fill(4, "BUY", "OPEN", 1, 100, minute=3),
    ])
    ledger.reporting_policy = "paper_matched_only"

    class Service:
        def __init__(self, _repository):
            pass

        async def execution_snapshot(self, **_kwargs):
            return SimpleNamespace(rows=[])

        async def order_account_scopes(self, **_kwargs):
            return {str(order_id): {"TEST"} for order_id in range(1, 5)}

        async def ledger(self, **_kwargs):
            return ledger

    monkeypatch.setattr("src.orders.order_performance.PerformanceService", Service)
    records = [SimpleNamespace(id=i, adapter_id="test", account="TEST") for i in range(1, 6)]
    payloads = [{"filled_quantity": 2} for _ in records]
    asyncio.run(enrich_order_payloads(object(), records, payloads, include_opening_pnl=True))
    assert [row["pnl"] for row in payloads] == [0, 6, None, None, None]
    assert payloads[0]["pnl_quality"] == "AVAILABLE"
    assert all(row["pnl_quality"] == "UNAVAILABLE" for row in payloads[2:])


@pytest.mark.parametrize('policy', ['strict', 'paper_matched_only'])
def test_unrelated_invalid_native_child_does_not_blank_matched_close(policy):
    rows = [fill(533, 'BUY', 'OPEN', 40, 698.06),
            fill(535, 'SELL', 'CLOSE', 40, 696.08, minute=1, links=[(533, 40)]),
            fill(536, 'SELL', 'OPEN', 1, 28793.75, minute=2, links=[(534, 1)])]
    s = snapshot(rows, policy)
    assert s['quality']['status'] == 'INCOMPLETE'
    assert project_order_pnl(s, {'535'})['pnl'] == pytest.approx(-81.2 if policy == 'paper_matched_only' else -80.2)
    assert project_order_pnl(s, {'536'})['pnl'] is None


def test_opening_execution_conflict_still_blocks_its_matched_close():
    entry = fill(1, 'BUY', 'OPEN', 1, 100)
    conflict = {**entry, 'price': 101}
    s = snapshot([entry, conflict, fill(2, 'SELL', 'CLOSE', 1, 104, minute=1, links=[(1, 1)])])
    assert project_order_pnl(s, {'2'})['pnl'] is None


def test_split_fills_of_one_close_and_duplicate_delivery_are_counted_once():
    rows = [fill(1, "BUY", "OPEN", 100, 100)]
    for i, qty in enumerate([40, 40, 20], 1):
        rows.append(
            fill(
                2,
                "SELL",
                "CLOSE",
                qty,
                104,
                fee=0.4,
                minute=i,
                links=[(1, 100)],
                execution=f"close-{i}",
            )
        )
    s = snapshot(rows + rows)
    assert project_order_pnl(s, {"2"})["pnl"] == pytest.approx(397.8)


def test_multiple_partial_exit_orders_cross_day_do_not_repeat_round_pnl():
    rows = [
        fill(1, "BUY", "OPEN", 100, 100),
        fill(2, "SELL", "CLOSE", 40, 104, minute=1, links=[(1, 40)]),
        fill(3, "SELL", "CLOSE", 60, 105, day="16", minute=1, links=[(1, 60)]),
    ]
    s = snapshot(rows)
    assert project_order_pnl(s, {"2"})["pnl"] == pytest.approx(158.6)
    assert project_order_pnl(s, {"3"})["pnl"] == pytest.approx(298.4)
    assert sum(project_order_pnl(s, {str(i)})["pnl"] for i in [2, 3]) == float(
        s["metrics"]["netPnl"]
    )


def test_multiple_entries_one_close_uses_each_matched_lot():
    s = snapshot(
        [
            fill(1, "BUY", "OPEN", 40, 100),
            fill(2, "BUY", "OPEN", 60, 101, minute=1),
            fill(3, "SELL", "CLOSE", 100, 104, minute=2, links=[(1, 40), (2, 60)]),
        ]
    )
    assert project_order_pnl(s, {"3"})["pnl"] == 337


def test_strict_policy_retains_entry_expense_timing():
    s = snapshot(
        [
            fill(1, "BUY", "OPEN", 100, 100),
            fill(2, "SELL", "CLOSE", 100, 104, day="16", links=[(1, 100)]),
        ],
        "strict",
    )
    assert project_order_pnl(s, {"1"})["pnl"] == -1
    assert project_order_pnl(s, {"2"})["pnl"] == 399


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [fill(2, "SELL", "CLOSE", 100, 104, links=[(999, 100)])],
        [
            fill(1, "BUY", "OPEN", 100, 100, fee=None),
            fill(2, "SELL", "CLOSE", 100, 104, minute=1, links=[(1, 100)]),
        ],
    ],
)
def test_no_opening_or_fee_never_falls_back_to_broker_or_zero(rows):
    assert project_order_pnl(snapshot(rows), {"2"})["pnl"] is None


def test_short_multiplier_and_zero_profit_are_valid():
    rows = [
        fill(1, "SELL", "OPEN", 2, 100, fee=0),
        fill(2, "BUY", "CLOSE", 2, 100, fee=0, minute=1, links=[(1, 2)]),
    ]
    assert project_order_pnl(snapshot(rows), {"2"})["pnl"] == 0
    rows[1]["price"] = 99
    for r in rows:
        r["price_multiplier"] = 20
    assert project_order_pnl(snapshot(rows), {"2"})["pnl"] == 40


def test_adapter_groups_and_child_scope_are_explicit(monkeypatch):
    calls = []
    s = snapshot(
        [
            fill(1, "BUY", "OPEN", 100, 100),
            fill(12, "SELL", "CLOSE", 100, 104, minute=1, links=[(1, 100)]),
        ]
    )

    class Service:
        def __init__(self, repo):
            self.repo = repo

        async def execution_snapshot(self, **kwargs):
            return SimpleNamespace(rows=await self.repo.fetch_all("source", (2,)))

        async def order_account_scopes(self, **kwargs):
            return {"12": {"TEST"}}

        async def ledger(self, **kwargs):
            calls.append({k: v for k, v in kwargs.items() if k != "_source"})
            return SimpleNamespace(
                account_scope={"accountId": "TEST"}, snapshot=lambda: s
            )

    monkeypatch.setattr("src.orders.order_performance.PerformanceService", Service)

    class Repository:
        async def fetch_all(self, sql, params):
            assert params == (2,)
            return [
                {
                    "id": 12,
                    "parent_order_id": 2,
                    "source": "child_fill",
                    "adapter_id": "test",
                    "account": "TEST",
                },
                {
                    "id": 1,
                    "parent_order_id": 2,
                    "source": "child_fill",
                    "adapter_id": "other",
                    "account": "TEST",
                },
            ]

    record = SimpleNamespace(id=2, adapter_id="test", account="TEST")
    payload = {"pnl": 813, "realized_pnl": 813, "unrealized_pnl": 2}
    asyncio.run(enrich_order_payloads(Repository(), [record], [payload]))
    assert payload["pnl"] == 398
    assert payload["broker_reported_pnl"] == 813
    assert calls == [
        {"matched_reporting": True, "adapter_id": "test", "account": "TEST"}
    ]


def test_scope_failure_keeps_order_visible_without_false_pnl(monkeypatch):
    class Service:
        def __init__(self, repo):
            pass

        async def execution_snapshot(self, **kwargs):
            raise ValueError("canonical source unavailable")

    monkeypatch.setattr("src.orders.order_performance.PerformanceService", Service)
    p = {"id": 2, "pnl": 813}
    asyncio.run(
        enrich_order_payloads(
            None, [SimpleNamespace(id=2, adapter_id="test", account=None)], [p]
        )
    )
    assert p["id"] == 2 and p["pnl"] is None and p["pnl_quality"] == "UNAVAILABLE"
