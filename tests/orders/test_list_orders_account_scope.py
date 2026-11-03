from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from dataclasses import asdict
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from algo_trader_broker_sdk import AccountSummaryItem
from ati_shared_sdk.common.broker import BrokerRunnerClient
from ati_shared_sdk.common.orders_api import OrderServiceClient
from src.orders.repository import OrderRepository
from src.orders.routes import orders as routes


# Synthetic test labels, never a connected broker account.
ACCOUNT = "SYNTHETIC_A"
ADAPTER = "test_profile"
LOGICAL = "logical-a"
FINGERPRINT = hashlib.sha256(ACCOUNT.encode()).hexdigest()
SCOPE = {"schemaVersion": "account-order-history.v1", "adapter_id": ADAPTER,
         "broker_account_id": LOGICAL, "account_fingerprint": FINGERPRINT}
PARAMS = {key: value for key, value in SCOPE.items() if key != "schemaVersion"}


def summary(account=ACCOUNT):
    return [AccountSummaryItem(account, tag, value, "") for tag, value in {
        "NetLiquidation": "100", "BrokerAdapterId": ADAPTER, "BrokerProfileId": ADAPTER,
        "BrokerAccountId": LOGICAL, "BrokerAccountIdentityVerified": "true",
    }.items()]


class SQLiteRepository(OrderRepository):
    """Exercise production list/count SQL on a case-insensitive schema."""
    def __init__(self):
        super().__init__(session_factory=lambda: None)
        self.connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("""CREATE TABLE orders (
            id INTEGER PRIMARY KEY, account TEXT COLLATE NOCASE,
            adapter_id TEXT COLLATE NOCASE, symbol TEXT, status TEXT,
            created_at TEXT, parent_order_id TEXT, is_deleted INTEGER, adapter_metadata TEXT, source TEXT)
        """)
        self.columns = {row[1] for row in self.connection.execute("PRAGMA table_info(orders)")}
        self.queries = []
        metadata = json.dumps({"schemaVersion": 1, "native": {},
            "diagnostics": {"account": ACCOUNT, "safe": "kept"},
            "extensions": {"nested": [{"acctNumber": ACCOUNT, "kind": "synthetic"}]}})
        for identifier, account, adapter, state, parent, deleted in (
            (1, ACCOUNT, ADAPTER, "Filled", None, 0),
            (2, "  " + ACCOUNT + "  ", " TEST_PROFILE ", "Filled", None, 0),
            (3, "SYNTHETIC_B", ADAPTER, "Filled", None, 0),
            (4, ACCOUNT.lower(), ADAPTER, "Filled", None, 0),
            (5, ACCOUNT, "other_profile", "Filled", None, 0),
            (6, None, ADAPTER, "Filled", None, 0),
            (7, "", ADAPTER, "Filled", None, 0),
            (8, ACCOUNT, ADAPTER, "Submitted", None, 0),
            (9, ACCOUNT, ADAPTER, "Filled", "parent", 0),
            (10, ACCOUNT, ADAPTER, "Filled", None, 1),
        ):
            self.connection.execute("INSERT INTO orders VALUES (?, ?, ?, 'TEST', ?, '2026-10-19 00:00:00', ?, ?, ?, ?)",
                (identifier, account, adapter, state, parent, deleted, metadata, "child_fill" if parent else None))

    async def _get_available_columns(self):
        return self.columns

    async def fetch_all(self, sql, params=()):
        self.queries.append((sql, list(params)))
        return [dict(row) for row in self.connection.execute(sql, params)]

    async def fetch_one(self, sql, params=()):
        self.queries.append((sql, list(params)))
        row = self.connection.execute(sql, params).fetchone()
        return dict(row) if row is not None else None


@pytest.fixture
def setup(monkeypatch):
    app = FastAPI()
    app.include_router(routes.router)
    repository = SQLiteRepository()
    app.state.order_repository = repository
    state = SimpleNamespace(rows=summary(), error=None, calls=[], closed=0)

    class Broker:
        async def get_account_summary(self, account):
            state.calls.append(account)
            if state.error:
                raise state.error
            return state.rows
        async def close(self):
            state.closed += 1

    app.state.ib_client_factory = Broker
    async def no_performance(*_args):
        return None
    # PnL enrichment does not select orders and has its own independent suite.
    monkeypatch.setattr(routes, "enrich_order_payloads", no_performance)
    yield app, repository, state
    repository.connection.close()


def test_account_scope_filters_sql_count_and_both_pages(setup):
    app, repository, state = setup
    with TestClient(app) as client:
        responses = [client.get("/orders", params={**PARAMS, "status": "FILLED", "page_size": 1, "page": page}) for page in (1, 2, 3)]
    assert [r.status_code for r in responses] == [200, 200, 200]
    bodies = [r.json() for r in responses]
    assert [b["total"] for b in bodies] == [2, 2, 2]
    assert [b["has_next"] for b in bodies] == [True, False, False]
    assert [[item["id"] for item in b["items"]] for b in bodies] == [[2], [1], []]
    assert all(b["account_scope"] == SCOPE for b in bodies)
    assert len(repository.queries) == 6
    assert all("HEX(TRIM(account)) = HEX(?)" in sql for sql, _ in repository.queries)
    assert all("HEX(LOWER(TRIM(adapter_id))) = HEX(?)" in sql for sql, _ in repository.queries)
    assert state.calls == [None, None, None] and state.closed == 3
    for body in bodies:
        assert ACCOUNT not in json.dumps(body)
        for item in body["items"]:
            assert "account" not in item
            assert item["adapter_metadata"]["diagnostics"] == {"safe": "kept"}
            assert item["adapter_metadata"]["extensions"]["nested"] == [{"kind": "synthetic"}]


def test_old_unscoped_request_preserves_behavior_and_never_reads_broker(setup):
    app, _, state = setup
    with TestClient(app) as client:
        response = client.get("/orders", params={"adapter_id": ADAPTER, "status": "FILLED"})
    assert response.status_code == 200
    assert response.json()["total"] == 5
    assert "account_scope" not in response.json()
    assert state.calls == [] and state.closed == 0


@pytest.mark.parametrize("params", [
    {"broker_account_id": LOGICAL}, {"account_fingerprint": FINGERPRINT},
    {"broker_account_id": LOGICAL, "account_fingerprint": FINGERPRINT},
    {**PARAMS, "broker_account_id": ""}, {**PARAMS, "account_fingerprint": "short"},
    {**PARAMS, "account_fingerprint": "g" * 64}, {**PARAMS, "adapter_id": " "},
])
def test_partial_or_invalid_scope_fails_before_reading(setup, params):
    app, repository, state = setup
    with TestClient(app) as client:
        response = client.get("/orders", params=params)
    assert response.status_code == 422
    assert repository.queries == [] and state.calls == []


@pytest.mark.parametrize("changes", [
    {"broker_account_id": "logical-b"}, {"account_fingerprint": "0" * 64}, {"adapter_id": "other_profile"},
])
def test_scope_mismatch_never_reads_order_history(setup, changes):
    app, repository, state = setup
    with TestClient(app) as client:
        response = client.get("/orders", params={**PARAMS, **changes})
    assert response.status_code == 409
    assert repository.queries == [] and state.closed == 1
    assert ACCOUNT not in response.text


@pytest.mark.parametrize("tag,value", [
    ("BrokerAdapterId", "other_profile"), ("BrokerProfileId", "other_profile"),
    ("BrokerAccountId", "logical-b"), ("BrokerAccountId", None),
])
def test_missing_unverified_or_conflicting_binding_fails_closed(setup, tag, value):
    app, repository, state = setup
    if value is None:
        state.rows = [row for row in state.rows if row.tag != tag]
    else:
        state.rows.append(AccountSummaryItem(ACCOUNT, tag, value, ""))
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 409
    assert repository.queries == [] and state.closed == 1


@pytest.mark.parametrize("rows", [[], summary() + summary("SYNTHETIC_B"), summary("")])
def test_empty_or_ambiguous_summary_fails_closed(setup, rows):
    app, repository, state = setup
    state.rows = rows
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 409
    assert repository.queries == []


@pytest.mark.parametrize("column", ["account", "adapter_id"])
def test_missing_schema_cannot_silently_ignore_account_filter(setup, column):
    app, repository, _ = setup
    repository.columns.remove(column)
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 503 and repository.queries == []


def test_broker_failure_is_sanitized_and_client_closed(setup):
    app, repository, state = setup
    state.error = RuntimeError("untrusted broker error " + ACCOUNT)
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 503
    assert ACCOUNT not in response.text
    assert repository.queries == [] and state.closed == 1


def test_missing_factory_is_unavailable(setup):
    app, repository, state = setup
    app.state.ib_client_factory = None
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 503
    assert repository.queries == [] and state.calls == []


def test_verified_empty_history_returns_valid_zero_receipt(setup):
    app, repository, _ = setup
    repository.connection.execute("DELETE FROM orders")
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0, "page": 1, "page_size": 50, "has_next": False, "account_scope": SCOPE}


def test_official_broker_and_orders_clients_preserve_exact_scope(setup):
    app, _, _ = setup
    calls, clients = [], []
    class Resolver:
        async def resolve(self):
            return SimpleNamespace(base_url="http://synthetic-broker")
    def handle_broker(request):
        calls.append((request.method, request.url.path, str(request.url.query)))
        assert request.url.path == "/broker/account/summary"
        return httpx.Response(200, json=[asdict(row) for row in summary()])
    def factory():
        client = BrokerRunnerClient(Resolver())
        client._base_url = "http://synthetic-broker"
        client._client = httpx.AsyncClient(base_url=client._base_url, transport=httpx.MockTransport(handle_broker))
        clients.append(client)
        return client
    app.state.ib_client_factory = factory
    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}
    async def scenario():
        client = OrderServiceClient("http://synthetic-orders", transport=httpx.ASGITransport(app=app), retry_attempts=0)
        try:
            result = await client.list_orders({**PARAMS, "status": "FILLED"})
            assert result.account_scope.model_dump() == SCOPE
            assert result.total == 2
            assert [item.id for item in result.items] == [2, 1]
            assert ACCOUNT not in result.model_dump_json()
        finally:
            await client.aclose()
    asyncio.run(scenario())
    assert calls == [("GET", "/broker/account/summary", "b''")]
    assert clients[0]._client is None


@pytest.mark.parametrize("marker", [None, "false", "True", " true "])
def test_account_history_needs_no_verification_marker(setup, marker):
    app, repository, state = setup
    state.rows = [row for row in state.rows if row.tag != "BrokerAccountIdentityVerified"]
    if marker is not None:
        state.rows.append(AccountSummaryItem(ACCOUNT, "BrokerAccountIdentityVerified", marker, ""))
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 200
    assert response.json()["account_scope"] == SCOPE
    assert repository.queries


def test_verification_timeout_closes_read_only_client(setup, monkeypatch):
    app, repository, state = setup
    monkeypatch.setattr(routes, "_ACCOUNT_HISTORY_SCOPE_TIMEOUT_SECONDS", 0.01)
    class SlowBroker:
        async def get_account_summary(self, account):
            await asyncio.sleep(1)
        async def close(self):
            state.closed += 1
    app.state.ib_client_factory = SlowBroker
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 503
    assert repository.queries == [] and state.closed == 1


def test_normalized_request_and_summary_identity_keep_canonical_receipt(setup):
    app, _, state = setup
    state.rows = summary("  " + ACCOUNT + "  ")
    with TestClient(app) as client:
        response = client.get("/orders", params={**PARAMS, "adapter_id": " TEST_PROFILE ", "broker_account_id": " logical-a ", "status": "FILLED"})
    assert response.status_code == 200
    assert response.json()["account_scope"] == SCOPE and response.json()["total"] == 2


@pytest.mark.parametrize("edge", ["\t", "\n", "\r", "\v", "\f", "\u00a0", "\u2003", "\u3000"])
@pytest.mark.parametrize("side", ["prefix", "suffix", "both"])
def test_unsupported_account_edge_whitespace_cannot_be_verified_as_empty(setup, edge, side):
    app, repository, state = setup
    account = (edge if side != "suffix" else "") + ACCOUNT + (edge if side != "prefix" else "")
    state.rows = summary(" " + account + " ")
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 409
    assert repository.queries == []
    assert "account_scope" not in response.json()
    assert ACCOUNT not in response.text


def test_private_verified_scope_flag_cannot_be_enabled_from_http(setup):
    app, repository, state = setup
    with TestClient(app) as client:
        response = client.get("/orders", params={"adapter_id": ADAPTER, "status": "FILLED", "exact_account_scope": "true"})
    assert response.status_code == 200
    assert response.json()["total"] == 5
    assert "account_scope" not in response.json()
    assert state.calls == []
    assert all("HEX" not in sql for sql, _ in repository.queries)
    parameters = app.openapi()["paths"]["/orders"]["get"]["parameters"]
    assert "exact_account_scope" not in {p["name"] for p in parameters}


def test_legacy_account_filter_keeps_case_insensitive_database_semantics(setup):
    from src.orders.models import OrderQuery, OrderStatus
    _, repository, _ = setup
    async def scenario():
        query = OrderQuery(account=ACCOUNT, adapter_id=ADAPTER, statuses=[OrderStatus.FILLED])
        records = await repository.list_for_api(query)
        assert [record.id for record in records] == [4, 1]
        assert await repository.count(query) == 2
    asyncio.run(scenario())
    assert all("account = ?" in sql and "adapter_id = ?" in sql and "HEX" not in sql for sql, _ in repository.queries)
    assert all(params[:2] == [ADAPTER, "Filled"] for _, params in repository.queries)


def test_legacy_account_filter_keeps_exact_space_padding_semantics(setup):
    from src.orders.models import OrderQuery, OrderStatus
    _, repository, _ = setup
    async def scenario():
        query = OrderQuery(account="  " + ACCOUNT + "  ", statuses=[OrderStatus.FILLED])
        records = await repository.list_for_api(query)
        assert [record.id for record in records] == [2]
        assert await repository.count(query) == 1
    asyncio.run(scenario())
    assert all("account = ?" in sql and "HEX" not in sql and "TRIM" not in sql for sql, _ in repository.queries)
    assert all("  " + ACCOUNT + "  " in params for _, params in repository.queries)


@pytest.mark.parametrize("query_kwargs", [{}, {"account": ACCOUNT}, {"adapter_id": ADAPTER}])
def test_private_scope_flag_without_both_identity_filters_is_rejected(setup, query_kwargs):
    from src.orders.models import OrderQuery
    _, repository, _ = setup
    with pytest.raises(ValueError, match="exact account history filtering unavailable"):
        asyncio.run(repository.list_for_api(OrderQuery(exact_account_scope=True, **query_kwargs)))
    assert repository.queries == []


def test_custom_profile_id_is_independent_of_adapter_namespace(setup):
    app, _, state = setup
    state.rows = [AccountSummaryItem(row.account, row.tag, "custom-profile" if row.tag == "BrokerProfileId" else row.value, row.currency) for row in state.rows]
    with TestClient(app) as client:
        response = client.get("/orders", params={**PARAMS, "status": "FILLED"})
    assert response.status_code == 200 and response.json()["total"] == 2
    assert response.json()["account_scope"] == SCOPE


@pytest.mark.parametrize("profile_values", [[], [""], ["custom-profile", "other-profile"]])
def test_missing_empty_or_mixed_profile_identity_rejected(setup, profile_values):
    app, repository, state = setup
    state.rows = [row for row in state.rows if row.tag != "BrokerProfileId"]
    state.rows += [AccountSummaryItem(ACCOUNT, "BrokerProfileId", value, "") for value in profile_values]
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 409 and repository.queries == []



_DIAGNOSTIC_EVENT = "orders.account_history_scope.unavailable"
_SECRET = "SYNTHETIC_PRIVATE_ACCOUNT_AND_TOKEN"


def _diagnostic_records(caplog):
    records = [r for r in caplog.records if getattr(r, "event", None) == _DIAGNOSTIC_EVENT]
    for record in records:
        assert record.exc_info is None and record.stack_info is None
        assert _SECRET not in repr(record.__dict__)
        assert ACCOUNT not in repr(record.__dict__)
        assert FINGERPRINT not in repr(record.__dict__)
        assert "https://" not in repr(record.__dict__)
    return records


def _request_id_middleware(app, value):
    @app.middleware("http")
    async def request_id(request, call_next):
        request.state.request_id = value
        return await call_next(request)


@pytest.mark.parametrize("error,reason", [
    (RuntimeError("https://private/" + _SECRET), "PROVIDER_ERROR"),
    (ConnectionError(_SECRET), "PROVIDER_CONNECTION_ERROR"),
    (TimeoutError(_SECRET), "PROVIDER_TIMEOUT"),
    (type(_SECRET, (Exception,), {})(_SECRET), "PROVIDER_ERROR"),
])
def test_scope_diagnostics_classify_without_private_exception_data(setup, caplog, error, reason):
    app, repository, state = setup
    state.error = error
    _request_id_middleware(app, "scope-request-123")
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 503
    assert response.json() == {"detail": "account history scope unavailable"}
    records = _diagnostic_records(caplog)
    assert len(records) == 1
    record = records[0]
    assert record.failure_stage == "summary_read"
    assert record.failure_reason == reason
    assert record.is_timeout is isinstance(error, TimeoutError)
    assert record.source_component == "broker_runner"
    assert record.upstream_request_id == "scope-request-123"
    assert not repository.queries and state.closed == 1


@pytest.mark.parametrize("request_id", [None, 123, "bad\n" + _SECRET, "https://private/" + _SECRET, "x" * 65])
def test_scope_diagnostics_reject_invalid_correlation_id(setup, caplog, request_id):
    app, _, state = setup
    state.error = RuntimeError(_SECRET)
    _request_id_middleware(app, request_id)
    with TestClient(app) as client:
        assert client.get("/orders", params=PARAMS).status_code == 503
    assert _diagnostic_records(caplog)[0].upstream_request_id is None


@pytest.mark.parametrize("kind", ["missing", "raises"])
def test_factory_diagnostics_are_distinct_from_summary_read(setup, caplog, kind):
    app, repository, state = setup
    def bad_factory():
        raise RuntimeError(_SECRET)
    app.state.ib_client_factory = None if kind == "missing" else bad_factory
    with TestClient(app) as client:
        assert client.get("/orders", params=PARAMS).status_code == 503
    record, = _diagnostic_records(caplog)
    assert record.failure_stage == "factory_create"
    assert record.failure_reason == ("FACTORY_UNAVAILABLE" if kind == "missing" else "PROVIDER_ERROR")
    assert not repository.queries and not state.calls and not state.closed


@pytest.mark.parametrize("read_error", [None, ConnectionError(_SECRET)])
def test_cleanup_failure_does_not_hide_original_read_classification(setup, caplog, read_error):
    app, repository, state = setup
    class Broker:
        async def get_account_summary(self, account):
            if read_error is not None:
                raise read_error
            return summary()
        async def close(self):
            state.closed += 1
            raise RuntimeError("https://private/" + _SECRET)
    app.state.ib_client_factory = Broker
    with TestClient(app) as client:
        response = client.get("/orders", params=PARAMS)
    assert response.status_code == 503
    assert response.json() == {"detail": "account history scope unavailable"}
    records = _diagnostic_records(caplog)
    assert [(r.failure_stage, r.failure_reason) for r in records] == (
        [("client_close", "PROVIDER_ERROR")] if read_error is None else
        [("client_close", "PROVIDER_ERROR"), ("summary_read", "PROVIDER_CONNECTION_ERROR")]
    )
    assert not repository.queries and state.closed == 1


def test_real_wait_timeout_preserved_when_cleanup_also_fails(setup, monkeypatch, caplog):
    app, repository, state = setup
    monkeypatch.setattr(routes, "_ACCOUNT_HISTORY_SCOPE_TIMEOUT_SECONDS", 0.01)
    class SlowBroker:
        async def get_account_summary(self, account):
            await asyncio.sleep(1)
        async def close(self):
            state.closed += 1
            raise RuntimeError(_SECRET)
    app.state.ib_client_factory = SlowBroker
    with TestClient(app) as client:
        assert client.get("/orders", params=PARAMS).status_code == 503
    records = _diagnostic_records(caplog)
    assert [(r.failure_stage, r.failure_reason) for r in records] == [
        ("client_close", "PROVIDER_ERROR"), ("summary_read", "PROVIDER_TIMEOUT")]
    assert records[-1].is_timeout is True
    assert not repository.queries and state.closed == 1


@pytest.mark.parametrize("params,expected", [(PARAMS, 200), ({**PARAMS, "account_fingerprint": "bad"}, 422),
                                               ({**PARAMS, "broker_account_id": "other"}, 409)])
def test_success_invalid_and_mismatched_scope_are_not_transport_failures(setup, caplog, params, expected):
    app, _, _ = setup
    with TestClient(app) as client:
        assert client.get("/orders", params=params).status_code == expected
    assert not _diagnostic_records(caplog)


@pytest.mark.parametrize("cancel_at", ["summary_read", "client_close"])
def test_external_cancellation_is_never_replaced_or_swallowed(setup, caplog, cancel_at):
    from starlette.requests import Request
    app, repository, state = setup

    async def scenario():
        reached = asyncio.Event()
        class Broker:
            async def get_account_summary(self, account):
                if cancel_at == "summary_read":
                    reached.set()
                    await asyncio.Event().wait()
                raise RuntimeError(_SECRET)
            async def close(self):
                state.closed += 1
                if cancel_at == "client_close":
                    reached.set()
                    await asyncio.Event().wait()
                raise RuntimeError(_SECRET)
        app.state.ib_client_factory = Broker
        request = Request({"type": "http", "app": app, "state": {}})
        task = asyncio.create_task(routes._account_history_scope(request, **PARAMS))
        await asyncio.wait_for(reached.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert not repository.queries and state.closed == 1
    records = _diagnostic_records(caplog)
    assert [(r.failure_stage, r.failure_reason) for r in records] == (
        [("client_close", "PROVIDER_ERROR")] if cancel_at == "summary_read" else []
    )
