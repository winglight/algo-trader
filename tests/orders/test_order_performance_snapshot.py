"""Scope proof must describe the exact rows replayed, including late commits."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.orders.models import OrderRecord, OrderStatus
from src.orders.order_performance import enrich_order_payloads, project_order_pnl
from src.orders.performance_service import PerformanceService
import src.orders.routes.orders as routes
from tests.orders.test_order_performance_account_scope import Repository, canonical_row, two_accounts
from tests.orders.test_order_performance_account_scope import project


class LateCommitRepository(Repository):
    def __init__(self, late_account, existing_child, late_relationship=False):
        rows = two_accounts() + [canonical_row(5, "BUY", "OPEN", 10, 100, fee=2)]
        if existing_child:
            rows.append(canonical_row(6, "SELL", "CLOSE", 10, 105,
                                      fee=3, minute=1, links=[(5, 10)]))
        child = {"id": 6, "parent_order_id": 2, "adapter_id": "test", "account": None}
        super().__init__(rows, [] if late_relationship else [child])
        self.late_relationship = late_relationship
        self.child = child
        self.late = [canonical_row(6, "SELL", "CLOSE", 10, 105, account=late_account,
                                  fee=3, minute=2, links=[(5, 10)], execution="late-commit")]
        self.committed = False
        self.source_reads = []

    async def fetch_all(self, sql, params=()):
        # Model a committed SELECT result: concurrent storage mutation must not
        # mutate the rows that query has already returned to the reader.
        result = deepcopy(await super().fetch_all(sql, params))
        if "order_fills" in sql:
            self.source_reads.append((sql, result))
        if not self.committed and ("order_fills" in sql or self.late_relationship):
            # Fill time predates BOTH reads (Oct 15 vs test runtime Oct 22).
            # Sharing datetime.now/cutoff alone cannot exclude this commit.
            self.rows.extend(deepcopy(self.late))
            if self.late_relationship:
                self.children.append(self.child)
            self.committed = True
        return result


@pytest.mark.parametrize("path,key", [("/orders", "items"), ("/orders/2", "order")])
@pytest.mark.parametrize("late_account,existing_child,late_relationship", [
    ("A", False, False), ("B", False, False), (None, False, False), ("B", True, False),
    ("A", False, True), ("B", False, True),
])
def test_http_projection_uses_one_execution_set_across_late_commit(
    monkeypatch, path, key, late_account, existing_child, late_relationship,
):
    repo = LateCommitRepository(late_account, existing_child, late_relationship)
    order = OrderRecord(id=2, symbol="QQQ", adapter_id="test", account="A",
                        status=OrderStatus.FILLED, pnl=999)
    repo.list = AsyncMock(return_value=[order])
    repo.count = AsyncMock(return_value=1)
    repo.get_by_id = AsyncMock(return_value=order)
    monkeypatch.setattr(routes, "_get_repository", lambda request: repo)
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)

    def read():
        response = client.get(path)
        assert response.status_code == 200
        item = response.json()[key]
        return item[0] if key == "items" else item

    first = read()
    assert repo.committed
    ledger_rows = [rows for sql, rows in repo.source_reads if "f.order_id IN" not in sql][-1]
    child_accounts = {
        r["fill_metadata"]["extensions"]["accounting"]["executionEvidence"].get("account")
        for r in ledger_rows if r["order_id"] == 6
    }
    expected = None if child_accounts - {"A"} else (443 if child_accounts else 398)
    # Exact source replay must include every proven child fee, or reject any
    # conflicting/unproven child. It may not publish a stale parent's subtotal.
    assert first["pnl"] == expected
    assert first["pnl_quality"] == ("UNAVAILABLE" if expected is None else "AVAILABLE")
    assert len(repo.source_reads) == 1

    second = read()
    # A subsequent request sees the late commit, not a persistent cached proof.
    expected = 443 if late_account == "A" else None
    assert second["pnl"] == expected
    assert second["pnl_quality"] == ("UNAVAILABLE" if expected is None else "AVAILABLE")
    assert len(repo.source_reads) == 2


def test_shared_source_detaches_nested_evidence_and_fees_for_all_account_replays():
    async def run():
        repo = Repository()
        service = PerformanceService(repo)
        source = await service.execution_snapshot(matched_reporting=True)
        # Simulate changes committed after the read, including mutation of a
        # repository-owned nested mapping, not just appending a new fill.
        repo.rows[1]["execution_commission"] = 999
        repo.rows[1]["fill_metadata"]["extensions"]["accounting"]["executionEvidence"]["account"] = "B"
        repo.rows.append(canonical_row(2, "SELL", "CLOSE", 1, 100,
                                      account="B", execution="late-conflict"))
        scopes = await service.order_account_scopes(
            adapter_id="test", order_ids={"2", "4"}, _source=source,
        )
        assert scopes == {"2": {"A"}, "4": {"B"}}
        first = await service.ledger(adapter_id="test", account="A",
                                     matched_reporting=True, _source=source)
        second = await service.ledger(adapter_id="test", account="B",
                                      matched_reporting=True, _source=source)
        assert project_order_pnl(first.snapshot(), {"2"})["pnl"] == 398
        assert project_order_pnl(second.snapshot(), {"4"})["pnl"] == 48
        strict = await service.ledger(adapter_id="test", account="A", _source=source)
        assert strict.reporting_policy is None
        assert project_order_pnl(strict.snapshot(), {"2"})["pnl"] == 399
        assert len(repo.calls) == 1
        assert repo.calls[0][1][0] == source.as_of

    asyncio.run(run())


def test_distinct_known_account_groups_share_one_complete_source_read():
    repo = Repository()
    records = [SimpleNamespace(id=2, adapter_id="test", account="A"),
               SimpleNamespace(id=4, adapter_id="test", account="B")]
    payloads = [{"id": 2}, {"id": 4}]
    asyncio.run(enrich_order_payloads(repo, records, payloads))
    assert [p["pnl"] for p in payloads] == [398, 48]
    assert all(p["pnl_quality"] == "AVAILABLE" for p in payloads)
    assert len(repo.calls) == 1
    assert "FROM order_fills f LEFT JOIN orders" in repo.calls[0][0]


@pytest.mark.parametrize("stored_child_account", [None, "B"])
def test_real_child_relationship_cannot_silently_drop_conflicting_account(stored_child_account, caplog):
    # Order 4 really is a child of order 2, regardless of whether its persisted
    # account is blank or explicit. Both carry real fills/fees in account B.
    child = {"id": 4, "parent_order_id": 2, "adapter_id": "test", "account": stored_child_account}
    result = project(Repository(children=[child]), [2], account="A")[0]
    assert result["pnl"] is None and result["pnl_quality"] == "UNAVAILABLE"
    assert len(caplog.records) == 1
    assert str(caplog.records[0].exc_info[1]) == "AMBIGUOUS_ACCOUNT_SCOPE"


def test_left_join_orphan_is_not_synthesized_into_a_child_or_numeric_pnl():
    async def run():
        orphan = canonical_row(777, "BUY", "OPEN", 1, 100)
        orphan.update(id=None, fill_order_id=777, adapter_id=None,
                      parent_order_id=None, side=None, symbol=None, position_effect=None)
        repo = Repository(two_accounts() + [orphan])
        service = PerformanceService(repo)
        source = await service.execution_snapshot(matched_reporting=True)
        ledger = await service.ledger(adapter_id="test", account="A",
                                      matched_reporting=True, _source=source)
        assert any(i["code"] == "INCOMPLETE_EXECUTION_FACT" for i in ledger.issues)
        assert not any(str(e["orderId"]) in {"777", "None"} for e in ledger.events)
        record = SimpleNamespace(id=2, adapter_id="test", account="A")
        payload = {"id": 2}
        await enrich_order_payloads(repo, [record], [payload])
        assert payload["pnl"] is None and payload["pnl_quality"] == "UNAVAILABLE"

    asyncio.run(run())
