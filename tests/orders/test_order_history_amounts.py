import json
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.orders.repository import OrderRepository
from src.orders.routes import orders


class OrderHistoryRepository(OrderRepository):
    def __init__(self):
        super().__init__(session_factory=lambda: None)
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE orders (
            id INTEGER PRIMARY KEY, symbol TEXT, adapter_id TEXT, account TEXT, side TEXT,
            sec_type TEXT, contract_fingerprint TEXT, order_source TEXT, metrics_owner_id TEXT,
            position_effect TEXT, status TEXT, filled_quantity REAL, fill_price REAL, commission REAL,
            realized_pnl REAL, entry_order_links TEXT, created_at TEXT, executed_at TEXT
        )""")
        for order_id, source, owner, effect, price, reported, entries in (
            (1, "copilot", "copilot-plan:test", "OPEN", 27521.50, None, None),
            (2, "risk", "copilot-plan:test", "CLOSE", 27531.25, 0.28, [{"order_id": "1", "quantity": 1}]),
            (3, "risk", "spec-deployment:43", "CLOSE", 27530, 7.5, None),
            (4, "risk", "copilot-plan:test", "CLOSE", 27530, None, [{"order_id": "99", "quantity": 1}]),
        ):
            self.db.execute(
                """INSERT INTO orders VALUES (?, 'MNQ', 'test', 'PAPER', ?, 'FUT',
                'conid:1', ?, ?, ?, 'Filled', 1, ?, 0.61, ?, ?, '2026-12-19', '2026-12-19')""",
                (order_id, "SELL" if order_id == 1 else "BUY", source, owner, effect, price,
                 reported, json.dumps(entries) if entries else None),
            )

    async def _get_available_columns(self):
        return {row[1] for row in self.db.execute("PRAGMA table_info(orders)")}

    async def fetch_all(self, sql, params):
        return [dict(row) for row in self.db.execute(sql, params)]


def test_copilot_filter_keeps_its_linked_exits_and_same_pnl_as_all_orders(monkeypatch):
    repository = OrderHistoryRepository()
    app = FastAPI()
    app.include_router(orders.router)
    monkeypatch.setattr(orders, "_get_repository", lambda _request: repository)

    async def unexpected_replay(*_args, **_kwargs):
        raise AssertionError("order history must read only its order records")

    monkeypatch.setattr(orders, "enrich_order_payloads", unexpected_replay)
    params = {"sort_by": "pnl", "sort_direction": "asc", "status": "Filled", "view": "workspace",
              "exclude_options": True, "page_size": 10}
    with TestClient(app) as client:
        all_orders = client.get("/orders", params=params).json()
        copilot = client.get("/orders", params={**params, "source": "copilot"}).json()

    assert [row["id"] for row in copilot["items"]] == [2, 1, 4]
    assert [row["pnl"] for row in copilot["items"]] == [-20.72, 0, None]
    assert {row["id"]: row["pnl"] for row in all_orders["items"]} == {2: -20.72, 1: 0, 3: 7.5, 4: None}
    assert copilot["subtotal"] == {"pnl": -20.72, "commission": -1.83}
    assert copilot["items"][0]["pnl_source"] == "order_execution"
