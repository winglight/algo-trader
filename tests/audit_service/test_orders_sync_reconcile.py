from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

from starlette.requests import Request

from src.audit_service import api as audit_api
from src.audit_service.application import create_app
from ati_shared_sdk.database import engine as db_engine


def _request() -> Request:
    app = create_app()
    app.state.audit_orders_service_url = "http://orders.test:8101"
    app.state.audit_account_service_url = "http://account.test:8100"
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/audit/tools/run",
            "headers": [],
            "app": app,
        }
    )


class _FakeMappings:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return _FakeMappings(self._rows)


class _FakeSession:
    def __init__(self):
        self._calls = 0

    async def execute(self, _sql: str, _parameters=None):
        self._calls += 1
        if self._calls == 1:
            return _FakeResult(
                [
                    {
                        "order_id": 1178,
                        "action": "BUY",
                        "status": "FILLED",
                        "adapter_order_id": None,
                        "order_qty": 1,
                        "order_filled_qty": 1,
                        "order_realized_pnl": None,
                        "order_commission": 0.0,
                        "created_at": datetime.now(timezone.utc),
                        "fill_count": 1,
                        "fill_qty": 1,
                        "fill_realized_pnl": None,
                        "fill_commission": 0.0,
                    }
                ]
            )
        return _FakeResult([{"net_fill_position": 0}])


class _FakeEngine:
    def begin(self):
        class _Context:
            async def __aenter__(self_nonlocal):
                return _FakeSession()

            async def __aexit__(self_nonlocal, exc_type, exc, tb):
                return False

        return _Context()

    async def dispose(self):
        return None


def test_query_order_consistency_db_loads_env_and_flags_missing_adapter_order_id(monkeypatch) -> None:
    monkeypatch.delenv("MARIADB_URL", raising=False)
    calls = {"load_env": 0}

    def _fake_load_project_env() -> None:
        calls["load_env"] += 1
        os.environ["MARIADB_URL"] = "mariadb://user:pass@db:3306/test"

    monkeypatch.setattr(audit_api, "load_project_env", _fake_load_project_env)
    monkeypatch.setattr(db_engine, "create_async_engine", lambda _settings: _FakeEngine())

    result, output = asyncio.run(
        audit_api._query_order_consistency_db(
            "MES",
            start_time=datetime.now(timezone.utc),
        )
    )

    assert calls["load_env"] == 1
    assert result["available"] is True
    assert result["missing_adapter_order_id_order_ids"] == [1178]
    assert any("missing_adapter_order_id=1" in line for line in output)


def test_orders_sync_reconcile_returns_sync_impact_and_check(monkeypatch) -> None:
    async def _fake_trigger_orders_sync(_request):
        return True, ["[sync] accepted=True status=running job_id=job-1"], {"accepted": True, "job_id": "job-1"}

    async def _fake_query_orders_sync_impact_db(symbol: str, *, triggered_at: datetime):
        assert symbol == "MES"
        assert triggered_at.tzinfo is not None
        return (
            {
                "available": True,
                "symbol": symbol,
                "updated_orders": 4,
                "updated_filled_orders": 2,
                "new_fills": 2,
                "missing_adapter_order_id_orders": 0,
            },
            ["[sync-impact] updated_orders=4 updated_filled_orders=2 new_fills=2 missing_adapter_order_id_orders=0"],
        )

    async def _fake_run_orders_consistency_check(_request, params):
        assert params["symbol"] == "MES"
        return (
            True,
            "一致性检查通过",
            ["[result] 一致性检查通过，未发现异常"],
            {
                "symbol": "MES",
                "orders_fetched": 4,
                "account_position": 0.0,
                "db": {"available": True},
                "findings": [],
            },
        )

    monkeypatch.setattr(audit_api, "_trigger_orders_sync", _fake_trigger_orders_sync)
    monkeypatch.setattr(audit_api, "_query_orders_sync_impact_db", _fake_query_orders_sync_impact_db)
    monkeypatch.setattr(audit_api, "_run_orders_consistency_check", _fake_run_orders_consistency_check)

    success, summary, output, result = asyncio.run(
        audit_api._run_toolbox_task(
            _request(),
            "orders_sync_reconcile",
            {"symbol": "MES", "wait_seconds": 0},
        )
    )

    assert success is True
    assert summary == "订单同步与一致性检查通过"
    assert result["sync_impact"]["updated_orders"] == 4
    assert result["check"]["findings"] == []
    assert any("[sync-impact]" in line for line in output)
