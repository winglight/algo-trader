"""BUG345: exercise enrichment through the real ledger, not a service stub."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from src.orders.order_performance import enrich_order_payloads
from src.orders.performance_service import PerformanceScopeError, PerformanceService
from tests.orders.test_order_performance import fill


def canonical_row(order, side, effect, qty, price, *, account="A", **kwargs):
    fact = fill(order, side, effect, qty, price, account=account, **kwargs)
    return {
        **fact,
        "id": order,
        "order_id": order,
        # The broker execution proves the account even when the order row does not.
        "account": None,
        "fill_adapter_id": fact["adapter_id"],
        "execution_quantity": fact["quantity"],
        "execution_price": fact["price"],
        "execution_commission": fact["commission"],
        "execution_currency": fact["currency"],
        "execution_fee_currency": fact["commission_currency"],
        "execution_multiplier": fact["price_multiplier"],
        "fill_metadata": {"extensions": {"accounting": {
            "performanceVersion": "fill-lot-performance.v2",
            "executionEvidence": {"account": account},
        }}},
    }


def two_accounts():
    return [
        canonical_row(1, "BUY", "OPEN", 100, 100),
        canonical_row(2, "SELL", "CLOSE", 100, 104, minute=1, links=[(1, 100)]),
        canonical_row(3, "BUY", "OPEN", 10, 100, account="B"),
        canonical_row(4, "SELL", "CLOSE", 10, 105, account="B", minute=1, links=[(3, 10)]),
    ]


class Repository:
    def __init__(self, rows=None, children=()):
        self.rows = two_accounts() if rows is None else rows
        self.children = list(children)
        self.calls = []

    async def performance_manifest_provider(self):
        return {"adapter_id": "test", "profile_id": "test", "environment": "PAPER"}

    async def fetch_all(self, sql, params=()):
        self.calls.append((sql, params))
        if "FROM orders WHERE parent_order_id" in sql:
            return [c for c in self.children if c["parent_order_id"] in params]
        assert "performanceVersion" in sql
        children = {c["id"]: {"source": "child_fill", **c} for c in self.children}
        rows = [{**r, **children.get(r["id"], {})} for r in self.rows]
        if "f.order_id IN" in sql:
            return [r for r in rows if str(r["order_id"]) in params[:-2]]
        assert "FROM order_fills f LEFT JOIN orders" in sql
        return rows


def project(repo, ids, *, account=None):
    records = [SimpleNamespace(id=i, adapter_id="test", account=account) for i in ids]
    payloads = [{"id": i, "pnl": 999, "status": "FILLED"} for i in ids]
    asyncio.run(enrich_order_payloads(repo, records, payloads))
    return payloads


def test_unscoped_ledger_still_rejects_mixed_accounts():
    with pytest.raises(PerformanceScopeError, match="AMBIGUOUS_ACCOUNT_SCOPE"):
        asyncio.run(PerformanceService(Repository()).ledger(adapter_id="test"))


def test_missing_order_account_resolves_own_execution_not_unrelated_history(caplog):
    repo = Repository()
    with caplog.at_level(logging.ERROR):
        first, second = project(repo, [2, 4])
    assert [first["pnl"], second["pnl"]] == [398, 48]
    assert first["broker_reported_pnl"] == 999
    assert first["pnl_quality"] == second["pnl_quality"] == "AVAILABLE"
    assert not caplog.records
    # One complete source SELECT shared by proof and both account replays.
    assert sum("f.order_id IN" in sql for sql, _ in repo.calls) == 0
    assert sum("f.order_id IN" not in sql and "order_fills" in sql for sql, _ in repo.calls) == 1


def test_scope_hint_does_not_trim_opening_lots_or_entry_fee():
    result = project(Repository(), [2])[0]
    assert result["pnl"] == 398  # 400 gross minus both opening and closing fees.
    assert result["pnl_reporting_policy"] == "paper_matched_only"


@pytest.mark.parametrize("account", [None, "A"])
def test_actual_child_execution_supplies_parent_projection(account):
    children = [
        {"id": 2, "parent_order_id": 20, "adapter_id": "test", "account": None},
        {"id": 4, "parent_order_id": 20, "adapter_id": "other", "account": "B"},
    ]
    assert project(Repository(children=children), [20], account=account)[0]["pnl"] == 398


def test_no_execution_account_stays_unavailable_without_guessing_or_false_error(caplog):
    repo = Repository()
    with caplog.at_level(logging.ERROR):
        result = project(repo, [500])[0]
    assert result["pnl"] is result["realized_pnl"] is None
    assert result["pnl_quality"] == "UNAVAILABLE"
    assert result["status"] == "FILLED"
    assert not caplog.records
    assert sum("order_fills" in sql for sql, _ in repo.calls) == 1


def test_genuine_same_order_account_conflict_remains_error_but_isolated(caplog):
    rows = two_accounts()
    rows.append(canonical_row(2, "SELL", "CLOSE", 10, 105, account="B", execution="conflict"))
    with caplog.at_level(logging.ERROR):
        ambiguous, valid = project(Repository(rows), [2, 4])
    assert ambiguous["pnl"] is None
    assert ambiguous["pnl_quality"] == "UNAVAILABLE"
    assert valid["pnl"] == 48
    assert len(caplog.records) == 1
    assert caplog.records[0].message == "orders.canonical_pnl_projection_unavailable"
    assert str(caplog.records[0].exc_info[1]) == "AMBIGUOUS_ACCOUNT_SCOPE"


def test_many_unscoped_orders_share_one_replay_per_resolved_account():
    rows = [canonical_row(i, "BUY", "OPEN", 1, 100) for i in range(1, 51)]
    repo = Repository(rows)
    result = project(repo, list(range(1, 51)))
    assert all(p["pnl"] is None for p in result)  # Unclosed lots under matched-only.
    assert len(repo.calls) == 1  # One source for children, proof and all replays.


def test_execution_snapshot_query_failure_is_not_silenced(caplog):
    class BrokenRepository(Repository):
        async def fetch_all(self, sql, params=()):
            if "order_fills" in sql:
                raise RuntimeError("canonical execution store unavailable")
            return await super().fetch_all(sql, params)

    with caplog.at_level(logging.ERROR):
        result = project(BrokenRepository(), [2])[0]
    assert result["pnl"] is None and result["pnl_quality"] == "UNAVAILABLE"
    assert len(caplog.records) == 1
    assert "canonical execution store unavailable" in str(caplog.records[0].exc_info[1])


@pytest.mark.parametrize("parent_account", [None, "A"])
@pytest.mark.parametrize("child_account", ["A", "B", None])
def test_blank_child_requires_matching_execution_proof(parent_account, child_account, caplog):
    rows = two_accounts()
    rows += [
        canonical_row(5, "BUY", "OPEN", 10, 100, account=child_account, fee=2),
        canonical_row(6, "SELL", "CLOSE", 10, 105, account=child_account,
                      fee=3, minute=1, links=[(5, 10)]),
    ]
    child = {"id": 6, "parent_order_id": 2, "adapter_id": "test", "account": None}
    repo = Repository(rows, [child])
    with caplog.at_level(logging.ERROR):
        result = project(repo, [2], account=parent_account)[0]
    assert sum("f.order_id IN" in sql for sql, _ in repo.calls) == 0
    if child_account == "A":
        assert result["pnl"] == 443  # 398 plus 50 less BOTH child execution fees.
        assert result["pnl_quality"] == "AVAILABLE"
        assert not caplog.records
    else:
        # Never report the parent's partial subtotal while silently dropping
        # an unproven/conflicting child's executions and fees.
        assert result["pnl"] is result["realized_pnl"] is None
        assert result["pnl_quality"] == "UNAVAILABLE"
        assert result["status"] == "FILLED"
        if child_account == "B":
            assert len(caplog.records) == 1
            assert str(caplog.records[0].exc_info[1]) == "AMBIGUOUS_ACCOUNT_SCOPE"
        else:
            assert not caplog.records
        assert sum("order_fills" in sql for sql, _ in repo.calls) == 1


def test_blank_child_with_one_unproven_fill_cannot_use_other_fill_as_proof():
    rows = two_accounts() + [
        canonical_row(6, "SELL", "CLOSE", 1, 104, account="A", execution="proven"),
        canonical_row(6, "SELL", "CLOSE", 1, 104, account=None, execution="unproven"),
    ]
    child = {"id": 6, "parent_order_id": 2, "adapter_id": "test", "account": None}
    result = project(Repository(rows, [child]), [2], account="A")[0]
    assert result["pnl"] is None and result["pnl_quality"] == "UNAVAILABLE"


def test_unexecuted_blank_child_does_not_discard_proven_parent_fees():
    child = {"id": 6, "parent_order_id": 2, "adapter_id": "test", "account": None}
    result = project(Repository(children=[child]), [2], account="A")[0]
    assert result["pnl"] == 398


def test_scope_evidence_preserves_missing_fill_proof_and_conflicts():
    rows = [
        canonical_row(6, "BUY", "OPEN", 1, 100, account="A", execution="proven"),
        canonical_row(6, "BUY", "OPEN", 1, 100, account=None, execution="unproven"),
        {**canonical_row(7, "BUY", "OPEN", 1, 100, account="B"), "account": "A"},
    ]
    scopes = asyncio.run(PerformanceService(Repository(rows)).order_account_scopes(
        adapter_id="test", order_ids={"6", "7", "8"},
    ))
    assert scopes == {"6": {"A", ""}, "7": {"A", "B"}}


def test_conflicting_blank_child_is_isolated_from_other_known_account_orders(caplog):
    rows = two_accounts() + [
        canonical_row(8, "BUY", "OPEN", 10, 100),
        canonical_row(9, "SELL", "CLOSE", 10, 102, minute=1, links=[(8, 10)]),
    ]
    child = {"id": 4, "parent_order_id": 2, "adapter_id": "test", "account": None}
    repo = Repository(rows, [child])
    with caplog.at_level(logging.ERROR):
        conflict, valid = project(repo, [2, 9], account="A")
    assert conflict["pnl"] is None and conflict["pnl_quality"] == "UNAVAILABLE"
    assert valid["pnl"] == 18 and valid["pnl_quality"] == "AVAILABLE"
    assert len(caplog.records) == 1
    assert sum("f.order_id IN" in sql for sql, _ in repo.calls) == 0
    assert sum("f.order_id IN" not in sql and "order_fills" in sql for sql, _ in repo.calls) == 1


@pytest.mark.parametrize("child_account,expected", [("A", 443), ("B", None), (None, None)])
@pytest.mark.parametrize("path,key", [("/orders", "items"), ("/orders/2", "order")])
def test_http_parent_pnl_requires_child_account_proof(path, key, child_account, expected, monkeypatch):
    from unittest.mock import AsyncMock
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.orders.models import OrderRecord, OrderStatus
    import src.orders.routes.orders as routes

    rows = two_accounts() + [
        canonical_row(5, "BUY", "OPEN", 10, 100, account=child_account, fee=2),
        canonical_row(6, "SELL", "CLOSE", 10, 105, account=child_account,
                      fee=3, minute=1, links=[(5, 10)]),
    ]
    child = {"id": 6, "parent_order_id": 2, "adapter_id": "test", "account": None}
    order = OrderRecord(id=2, symbol="QQQ", adapter_id="test", account="A",
                        status=OrderStatus.FILLED, pnl=999, realized_pnl=999)
    repo = Repository(rows, [child])
    repo.list = AsyncMock(return_value=[order])
    repo.count = AsyncMock(return_value=1)
    repo.get_by_id = AsyncMock(return_value=order)
    monkeypatch.setattr(routes, "_get_repository", lambda request: repo)
    app = FastAPI()
    app.include_router(routes.router)
    response = TestClient(app).get(path)
    assert response.status_code == 200
    result = response.json()[key]
    result = result[0] if key == "items" else result
    assert result["pnl"] == expected
    assert result["realized_pnl"] == expected
    assert result["pnl_quality"] == ("AVAILABLE" if expected is not None else "UNAVAILABLE")
    assert result["broker_reported_pnl"] == 999
    assert order.account == "A" and child["account"] is None


@pytest.mark.parametrize("path,key", [("/orders", "items"), ("/orders/2", "order")])
def test_actual_http_routes_resolve_missing_account_with_full_ledger(path, key, monkeypatch):
    from unittest.mock import AsyncMock
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.orders.models import OrderRecord, OrderStatus
    import src.orders.routes.orders as routes

    order = OrderRecord(
        id=2, symbol="QQQ", adapter_id="test", account=None,
        status=OrderStatus.FILLED, pnl=999, realized_pnl=999,
    )
    repo = Repository()
    repo.list = AsyncMock(return_value=[order])
    repo.count = AsyncMock(return_value=1)
    repo.get_by_id = AsyncMock(return_value=order)
    monkeypatch.setattr(routes, "_get_repository", lambda request: repo)
    app = FastAPI()
    app.include_router(routes.router)
    response = TestClient(app).get(path)
    assert response.status_code == 200
    result = response.json()[key]
    result = result[0] if key == "items" else result
    assert result["pnl"] == 398
    assert result["pnl_quality"] == "AVAILABLE"
    assert result["broker_reported_pnl"] == 999
    assert order.account is None  # Projection never rewrites order facts.
