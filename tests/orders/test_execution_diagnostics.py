import ast
import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.orders.execution_diagnostics import (
    LIMIT,
    VERSION,
    read_order_execution_diagnostics,
)


class Repo:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    async def fetch_all(self, sql, params):
        self.calls.append((sql, params))
        return self.rows


def record():
    return SimpleNamespace(
        id=379,
        account="private-account",
        filled_quantity=2,
        avg_fill_price=999,
        entry_order_links=[{"order_id": 369, "quantity": "1"}],
    )


def fill(version=VERSION):
    return {
        "order_id": 379,
        "adapter_id": "paper",
        "adapter_execution_id": "execution-1",
        "fill_time": datetime(2026, 10, 15, tzinfo=UTC),
        "quantity": Decimal(1),
        "price": Decimal("100.25"),
        "commission": Decimal("0.61"),
        "currency": "USD",
        "adapter_metadata": {
            "secret": "never-visible",
            "extensions": {
                "accounting": {
                    "performanceVersion": version,
                    "ownership": {
                        "ownerId": "spec-deployment:6",
                        "deploymentId": 6,
                        "entryLinks": [
                            {
                                "order_id": 369,
                                "quantity": "1",
                                "secret": "never-visible",
                            }
                        ],
                        "account": "never-visible",
                    },
                    "executionEvidence": {
                        "account": "private-account",
                        "symbol": "MNQ",
                        "contractId": 123,
                        "token": "never-visible",
                    },
                }
            },
        },
    }


def run(repo, obj=None):
    return asyncio.run(read_order_execution_diagnostics(repo, obj or record()))


def test_exact_persisted_execution_without_account_secrets_or_order_averages():
    repo = Repo([fill()])
    result = run(repo)
    item = result["fills"][0]
    assert item["price"] == "100.25" and item["quantity"] == "1"
    assert item["capturedEntryLinks"]["items"] == [{"order_id": 369, "quantity": "1"}]
    assert item["capturedOwnership"] == {
        "ownerId": "spec-deployment:6",
        "deploymentId": 6,
    }
    assert item["accountMatchesOrder"] == "MATCH"
    assert "private-account" not in str(result) and "never-visible" not in str(result)
    assert "999" not in str(result)
    sql, params = repo.calls[0]
    assert params == (379, LIMIT + 1)
    assert (
        "WHERE order_id = ?" in sql
        and "UPDATE" not in sql
        and "performanceVersion" not in sql
    )


@pytest.mark.parametrize("version", [None, "old-v1"])
def test_excluded_version_still_visible_but_not_admitted(version):
    result = run(Repo([fill(version)]))
    assert result["fills"][0]["performanceVersion"] == version
    assert result["fills"][0]["performanceVersionMatches"] is False


def test_empty_fills_never_synthesized_from_filled_order():
    result = run(Repo([]))
    assert result["status"] == "NO_PERSISTED_FILLS" and result["fills"] == []


def test_bounds_and_wrong_order_rejected():
    result = run(Repo([fill() for _ in range(LIMIT + 1)]))
    assert result["truncated"] and len(result["fills"]) == LIMIT
    bad = fill()
    bad["order_id"] = 420
    with pytest.raises(ValueError, match="scope_mismatch"):
        run(Repo([bad]))


def test_malformed_metadata_and_account_mismatch_are_not_fabricated():
    bad = fill()
    bad["adapter_metadata"] = "invalid json"
    item = run(Repo([bad]))["fills"][0]
    assert item["capturedOwnership"] == {}
    assert item["capturedEntryLinks"]["status"] == "MISSING_OR_INVALID"
    other = fill()
    other["adapter_metadata"]["extensions"]["accounting"]["executionEvidence"][
        "account"
    ] = "different-private"
    result = run(Repo([other]))
    assert result["fills"][0]["accountMatchesOrder"] == "MISMATCH"
    assert "different-private" not in str(result)


def test_actual_get_order_calls_evidence_only_after_scope_gate_and_contains_failures():
    source = Path("src/orders/routes/orders.py").read_text()
    tree = ast.parse(source)
    fn = next(
        n
        for n in tree.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_order"
    )
    fn.decorator_list = []

    class HTTPError(Exception):
        def __init__(self, *args, **kw):
            self.status = kw.get("status_code", args[0] if args else None)

    async def enrich(*args):
        pass

    rec = record()

    class RouteRepo(Repo):
        async def get_by_id(self, id):
            return rec

    repo = RouteRepo([fill()])
    ns = {
        "Request": object,
        "Any": object,
        "_get_repository": lambda _: repo,
        "_record_payload": lambda r: {"id": r.id},
        "enrich_order_payloads": enrich,
        "HTTPException": HTTPError,
        "status": SimpleNamespace(
            HTTP_404_NOT_FOUND=404, HTTP_422_UNPROCESSABLE_ENTITY=422
        ),
        "json": __import__("json"),
        "OrderExecutionService": SimpleNamespace(
            spec_exit_record_matches_scope=lambda *a: False
        ),
    }
    exec(  # noqa: S102 - execute only the checked-in route AST, never user input
        compile(ast.Module(body=[fn], type_ignores=[]), "actual-orders-route", "exec"),
        ns,
    )
    request = SimpleNamespace(headers={})
    result = asyncio.run(ns["get_order"](379, request))
    assert result["order"]["execution_diagnostics"]["returned"] == 1
    repo.calls.clear()
    request.headers = {"X-Spec-Exit-Scope": "{}"}
    with pytest.raises(HTTPError):
        asyncio.run(ns["get_order"](379, request))
    assert repo.calls == []

    async def fail(*a):
        raise RuntimeError("private-connection-secret")

    repo.fetch_all = fail
    request.headers = {}
    result = asyncio.run(ns["get_order"](379, request))
    assert result["order"]["execution_diagnostics"]["status"] == "UNAVAILABLE"
    assert "private-connection-secret" not in str(result)


def test_sdk_gateway_and_mcp_detail_path_retain_sanitized_evidence():
    import json
    from typing import Any, Literal

    from ati_shared_sdk.common.orders_api import (
        OrderServiceClient,
        OrderServiceResponseError,
        OrderServiceUnavailable,
    )
    from fastapi import Depends, Query
    from fastapi.responses import JSONResponse

    evidence = run(Repo([fill()]))
    payload = {
        "id": 379,
        "adapter_id": "paper",
        "symbol": "MNQ",
        "status": "Filled",
        "execution_diagnostics": evidence,
        "adapter_metadata": {"private": "must-be-stripped"},
    }

    class Client:
        async def _request(self, *args):
            return {"order": payload}

        async def get_order(self, id):
            return await OrderServiceClient.get_order(self, id)

    source = Path("src/server/routes/orders.py").read_text()
    tree = ast.parse(source)
    fn = next(
        n
        for n in tree.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_order"
    )
    fn.decorator_list = []
    ns = {
        "Request": object,
        "AuthenticatedUser": object,
        "Any": Any,
        "Literal": Literal,
        "Depends": Depends,
        "get_current_user": lambda: None,
        "Query": Query,
        "OrderResponse": object,
        "JSONResponse": JSONResponse,
        "_get_orders_client": lambda request: Client(),
        "is_option_record": lambda _: False,
        "OrderServiceUnavailable": OrderServiceUnavailable,
        "OrderServiceResponseError": OrderServiceResponseError,
    }
    exec(  # noqa: S102 - execute only the checked-in route AST, never user input
        compile(ast.Module(body=[fn], type_ignores=[]), "actual-gateway-route", "exec"),
        ns,
    )
    result = asyncio.run(ns["get_order"](379, SimpleNamespace(), object(), "detail"))
    actual = json.loads(result.body)["order"]
    assert actual["execution_diagnostics"] == evidence
    assert "adapter_metadata" not in actual
    # Actual MCP dispatcher contract calls exactly this retained, authenticated view.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "business634", "src/server/business_automation.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.request_parts("local_order_detail", {"orderId": 379}) == (
        "GET",
        "/orders/379?view=detail",
        None,
    )
