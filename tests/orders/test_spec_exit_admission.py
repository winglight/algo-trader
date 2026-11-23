"""Offline tests with real SQLite transactions and independent Orders instances."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ati_shared_sdk.database.settings import RetryPolicy
from src.orders.config import OrdersServiceSettings
from src.orders.models import (
    OrderRecord, OrderSide, OrderSource, OrderStatus, OrderType, PositionEffect,
)
from src.orders.repository import OrderRepository
from src.orders.service import OrderExecutionError, OrderExecutionService, OrderSubmission


KEY = "a" * 64
OPENED = datetime(2026, 10, 17, 14, tzinfo=timezone.utc)


class SQLiteSession:
    """Session contract backed by a separate file connection per transaction."""

    def __init__(self, path):
        self.connection = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.create_function("JSON_UNQUOTE", 1, lambda value: value)
        self.finalized = False
        self.callbacks = []

    def after_commit(self, callback):
        self.callbacks.append(callback)

    async def __aenter__(self):
        return self

    async def execute(self, sql, parameters=()):
        return await asyncio.to_thread(self.connection.execute, sql, tuple(parameters or ()))

    async def commit(self):
        await asyncio.to_thread(self.connection.commit)
        self.finalized = True
        callbacks, self.callbacks = self.callbacks, []
        for callback in callbacks:
            callback()

    async def rollback(self):
        await asyncio.to_thread(self.connection.rollback)
        self.finalized = True

    async def __aexit__(self, kind, error, traceback):
        try:
            if not self.finalized:
                if kind is None:
                    await self.commit()
                else:
                    await asyncio.to_thread(self.connection.rollback)
        finally:
            self.connection.close()


def make_database(tmp_path, *, columns=True, index="unique", native_fills=False):
    path = tmp_path / "orders.sqlite"
    integers = {"id", "deployment_id", "package_id", "package_version_id", "position_group_id",
                "reduce_only", "is_deleted"}
    numbers = {"quantity", "filled_quantity", "remaining_quantity", "price", "limit_price",
               "stop_price", "fill_price", "avg_fill_price", "strike"}
    fields = {"id": "INTEGER PRIMARY KEY AUTOINCREMENT",
              "created_at": "TEXT", "updated_at": "TEXT"}
    for column in OrderRecord._COLUMN_MAP.values():
        if not columns and column.startswith("spec_exit_"):
            continue
        fields[column] = "INTEGER" if column in integers else "REAL" if column in numbers else "TEXT"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE orders (" + ", ".join(
            f"{name} {kind}" for name, kind in fields.items()) + ")")
        if native_fills:
            connection.execute("""CREATE TABLE order_fills (
                id INTEGER PRIMARY KEY, order_id INTEGER, adapter_execution_id TEXT,
                fill_time TEXT, adapter_id TEXT, quantity REAL, price REAL, commission REAL,
                realized_pnl REAL, currency TEXT, commission_currency TEXT, pnl_currency TEXT,
                price_multiplier REAL, adapter_metadata TEXT)""")
        if columns and index:
            if index == "compound":
                connection.execute("CREATE UNIQUE INDEX uq_orders_spec_exit_key ON orders(spec_exit_key, command_id)")
            elif index == "partial":
                connection.execute("CREATE UNIQUE INDEX uq_orders_spec_exit_key ON orders(spec_exit_key) WHERE status='Filled'")
            else:
                unique = "UNIQUE " if index == "unique" else ""
                connection.execute(f"CREATE {unique}INDEX uq_orders_spec_exit_key ON orders(spec_exit_key)")
    return path


def repository(path):
    return OrderRepository(lambda: SQLiteSession(path), RetryPolicy(attempts=1))


def submission():
    return OrderSubmission(
        symbol="QQQ", side=OrderSide.SELL, quantity=2, order_type=OrderType.MARKET,
        account="DU123", sec_type="STK", exchange="SMART", currency="USD", tif="DAY",
        contract_fingerprint="conid:320227571", command_id=f"risk-spec-ee:{KEY}",
        client_order_id=f"rsee-{KEY[:32]}", order_source=OrderSource.RISK,
        position_effect=PositionEffect.REDUCE, reduce_only=True, workflow_id="wf-7",
        spec_hash="spec-7", deployment_id=7, metrics_owner_id="spec-deployment:7",
        raw_payload={"contract_id": 320227571, "metadata": {
            "spec_exit_admission": "v1", "spec_exit_key": KEY,
            "spec_exit_initial_quantity": 4, "spec_exit_target_remaining": 2,
            "spec_exit_max_close_quantity": 2, "spec_exit_entry_order_ids": [1],
            "expected_position_opened_at": OPENED.isoformat(),
            "expected_position_side": "LONG",
            "performanceEntryLinks": [{"order_id": "1", "quantity": 2}],
        }},
    )


async def add_entry(repo):
    return await repo.create(OrderRecord(
        adapter_id="ibkr_paper", account="DU123", symbol="QQQ", side=OrderSide.BUY,
        order_type=OrderType.MARKET, status=OrderStatus.FILLED, quantity=4,
        filled_quantity=4, remaining_quantity=0, deployment_id=7,
        metrics_owner_id="spec-deployment:7", workflow_id="wf-7", spec_hash="spec-7",
        sec_type="STK", contract_fingerprint="conid:320227571",
        position_effect=PositionEffect.OPEN, executed_at=OPENED,
    ))


def service(repo, *, position=4, broker=None):
    result = OrderExecutionService(repo, OrdersServiceSettings())
    result._broker_manifest_cache = {"capabilities": {"asset_classes": ["STK","FUT"],
        "order_types": ["MKT","LMT","STP","STP LMT"],"time_in_force": ["DAY","GTC"]}}
    result._ensure_broker_switch_allows_submission = AsyncMock()
    result._active_adapter_identity = AsyncMock(return_value=("ibkr_paper", "PAPER"))
    result._enforce_global_risk_gate = AsyncMock()
    result._preview_exit_trade_attribution = AsyncMock(return_value=None)
    result._load_open_position = AsyncMock(return_value=SimpleNamespace(position=position, account="DU123"))
    result._handle_ib_gateway_failure = AsyncMock()
    result._submit_to_ib = broker or AsyncMock(return_value=SimpleNamespace())
    result._maybe_schedule_market_timeout = Mock()

    async def finalize(record, *args):
        return await repo.update_fields(record.id, {
            "status": OrderStatus.SUBMITTED, "adapter_order_id": "broker-123",
        })

    result._finalise_submission = finalize
    return result


async def prepare(service, order=None):
    order = order or submission()
    return await service._create_pending_record(
        order, order.command_id, "STK", "SMART", "DAY", OPENED, "ibkr_paper",
    )


@pytest.mark.asyncio
async def test_sqlite_concurrent_insert_and_dispatch_cas_have_one_owner(tmp_path):
    path = make_database(tmp_path)
    repos = [repository(path) for _ in range(8)]
    await add_entry(repos[0])
    rows = await asyncio.gather(*(prepare(service(repo)) for repo in repos))
    assert len({row.id for row in rows}) == 1
    assert len(await repos[0].fetch_all("SELECT * FROM orders WHERE spec_exit_key IS NOT NULL")) == 1
    won = await asyncio.gather(*(repo.claim_spec_exit_dispatch(row) for repo, row in zip(repos, rows)))
    assert sum(won) == 1
    persisted = await repos[0].get_by_spec_exit_key(KEY)
    assert persisted.spec_exit_dispatch_state == "DISPATCHING"


@pytest.mark.asyncio
async def test_two_services_create_one_order_and_dispatch_once(tmp_path):
    path = make_database(tmp_path)
    first, second = repository(path), repository(path)
    await add_entry(first)
    broker = AsyncMock(return_value=SimpleNamespace())
    one, two = service(first, broker=broker), service(second, broker=broker)
    results = await asyncio.gather(one.submit_order(submission()), two.submit_order(submission()))
    assert len({row.id for row in results}) == 1
    assert broker.await_count == 1
    assert len(await first.fetch_all("SELECT * FROM orders WHERE spec_exit_key IS NOT NULL")) == 1


@pytest.mark.asyncio
async def test_restart_resumes_prepared_row_without_counting_own_reservation(tmp_path):
    path = make_database(tmp_path)
    repo = repository(path)
    await add_entry(repo)
    original = await prepare(service(repo))
    restarted = service(repository(path))
    result = await restarted.submit_order(submission())
    assert result.id == original.id
    assert result.quantity == 2
    assert result.spec_exit_dispatch_state == "ORDER_KNOWN"
    assert result.status is OrderStatus.SUBMITTED
    restarted._submit_to_ib.assert_awaited_once()
    assert result.raw_payload["metadata"]["performanceEntryLinks"] == [{"order_id": "1", "quantity": 2}]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,filled", [
    (OrderStatus.PENDING_SUBMIT, 0), (OrderStatus.UNKNOWN, 0),
    (OrderStatus.SUBMITTED, 1), (OrderStatus.FILLED, 2), (OrderStatus.REJECTED, 0),
])
async def test_dispatching_replay_returns_existing_outcome_without_redispatch(tmp_path, status, filled):
    path = make_database(tmp_path)
    repo = repository(path)
    await add_entry(repo)
    original = await prepare(service(repo))
    assert await repo.claim_spec_exit_dispatch(original)
    await repo.update_fields(original.id, {"status": status, "filled_quantity": filled})
    restarted = service(repository(path))
    result = await restarted.submit_order(submission())
    assert (result.id, result.status, result.filled_quantity) == (original.id, status, filled)
    assert result.spec_exit_dispatch_state == "DISPATCHING"
    restarted._submit_to_ib.assert_not_awaited()


@pytest.mark.asyncio
async def test_broker_acceptance_response_lost_retains_unknown_reservation(tmp_path):
    path = make_database(tmp_path)
    repo = repository(path)
    await add_entry(repo)
    broker = AsyncMock(side_effect=TimeoutError("accepted but acknowledgement lost"))
    first = service(repo, broker=broker)
    row = await first.submit_order(submission())
    assert row.status is OrderStatus.PENDING_SUBMIT
    assert row.spec_exit_dispatch_state == "DISPATCHING"
    repeated = await service(repository(path), broker=broker).submit_order(submission())
    assert repeated.id == row.id
    assert broker.await_count == 1


@pytest.mark.asyncio
async def test_cas_commit_acknowledgement_lost_never_sends_or_rejects(tmp_path):
    path = make_database(tmp_path)
    repo = repository(path)
    await add_entry(repo)
    claim = repo.claim_spec_exit_dispatch

    async def lose_ack(row):
        assert await claim(row)
        raise TimeoutError("commit succeeded but acknowledgement lost")

    repo.claim_spec_exit_dispatch = lose_ack
    first = service(repo)
    row = await first.submit_order(submission())
    assert row.spec_exit_dispatch_state == "DISPATCHING"
    assert row.status is OrderStatus.PENDING_SUBMIT
    first._submit_to_ib.assert_not_awaited()
    restarted = service(repository(path))
    assert (await restarted.submit_order(submission())).id == row.id
    restarted._submit_to_ib.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("late_rejection", [False, True])
async def test_losing_prepared_admission_cannot_mutate_dispatch_winner(tmp_path, late_rejection):
    path = make_database(tmp_path)
    repo1, repo2 = repository(path), repository(path)
    await add_entry(repo1)
    original = await prepare(service(repo1))
    broker = AsyncMock(return_value=SimpleNamespace())
    delayed, winner = service(repo1, broker=broker), service(repo2, broker=broker)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_admission(order, pending, adapter_id):
        entered.set()
        await release.wait()
        if late_rejection:
            raise OrderExecutionError("late admission rejected")
        order.quantity = pending.quantity = 0.5
        pending.quantity_decimal = "0.5"

    delayed._admit_close_submission = delayed_admission
    task = asyncio.create_task(delayed.submit_order(submission()))
    await entered.wait()
    winning_row = await winner.submit_order(submission())
    release.set()
    losing_row = await task
    persisted = await repo1.get_by_id(original.id)
    assert winning_row.id == losing_row.id == persisted.id
    assert persisted.quantity == 2
    assert persisted.status is OrderStatus.SUBMITTED
    assert persisted.spec_exit_dispatch_state == "ORDER_KNOWN"
    assert broker.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("columns,index", [(False, None), (True, None), (True, "nonunique"),
                                          (True, "compound"), (True, "partial")])
async def test_missing_schema_or_exact_unique_index_blocks_only_spec_path(tmp_path, columns, index):
    path = make_database(tmp_path, columns=columns, index=index)
    repo = repository(path)
    worker = service(repo)
    with pytest.raises(OrderExecutionError, match="schema_unavailable"):
        await worker.submit_order(submission())
    worker._submit_to_ib.assert_not_awaited()
    legacy = OrderRecord(adapter_id="ibkr_paper", symbol="QQQ", command_id="legacy")
    first = await repo.create(deepcopy(legacy))
    second = await repo.create(deepcopy(legacy))
    assert first.id != second.id
    assert first.spec_exit_key is second.spec_exit_key is None


@pytest.mark.asyncio
async def test_nullable_unique_key_does_not_change_legacy_duplicate_behavior(tmp_path):
    repo = repository(make_database(tmp_path))
    first = await repo.create(OrderRecord(adapter_id="ibkr_paper", symbol="QQQ", command_id="legacy"))
    second = await repo.create(OrderRecord(adapter_id="ibkr_paper", symbol="QQQ", command_id="legacy"))
    assert first.id != second.id


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("account", "DU-other"), ("deployment_id", 8), ("contract_fingerprint", "conid:999"),
    ("side", OrderSide.BUY), ("spec_hash", "other-spec"),
])
async def test_prepared_retry_rejects_changed_owner_or_contract(tmp_path, field, value):
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    row = await prepare(service(repo))
    changed = submission()
    setattr(changed, field, value)
    worker = service(repo)
    with pytest.raises(OrderExecutionError, match="identity_conflict"):
        await worker.submit_order(changed)
    assert (await repo.get_by_id(row.id)).spec_exit_dispatch_state == "PREPARED"
    worker._submit_to_ib.assert_not_awaited()


@pytest.mark.asyncio
async def test_original_entry_exhausted_cannot_target_reopened_position(tmp_path):
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    await prepare(service(repo))
    await repo.create(OrderRecord(
        adapter_id="ibkr_paper", symbol="QQQ", account="DU123", side=OrderSide.SELL,
        quantity=4, filled_quantity=4, status=OrderStatus.FILLED, deployment_id=7,
        sec_type="STK", contract_fingerprint="conid:320227571", reduce_only=True,
        position_effect=PositionEffect.CLOSE, entry_order_links=[{"order_id": "1", "quantity": 4}],
    ))
    worker = service(repo, position=4)
    result = await worker.submit_order(submission())
    assert result.status is OrderStatus.REJECTED
    assert result.spec_exit_dispatch_state == "PREPARED"
    worker._submit_to_ib.assert_not_awaited()


@pytest.mark.asyncio
async def test_admission_clipped_quantity_is_committed_with_dispatch_state(tmp_path):
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    worker = service(repo, position=3)
    row = await worker.submit_order(submission())
    assert row.quantity == 1
    assert row.quantity_decimal == "1"
    call = worker._submit_to_ib.await_args.kwargs["submission"]
    assert call.quantity == row.quantity
    assert (await repo.get_by_id(row.id)).spec_exit_dispatch_state == "ORDER_KNOWN"


@pytest.mark.asyncio
async def test_transient_admission_failure_leaves_prepared_retryable(tmp_path):
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    worker = service(repo)
    worker._load_open_position = AsyncMock(side_effect=TimeoutError("position read unavailable"))
    row = await worker.submit_order(submission())
    assert row.status is OrderStatus.PENDING_SUBMIT
    assert row.spec_exit_dispatch_state == "PREPARED"
    worker._submit_to_ib.assert_not_awaited()
    restarted = service(repo)
    result = await restarted.submit_order(submission())
    assert result.id == row.id
    restarted._submit_to_ib.assert_awaited_once()


def test_invalid_marker_cannot_activate_generic_submission():
    worker = service(SimpleNamespace())
    order = submission()
    order.raw_payload["metadata"].pop("spec_exit_admission")
    with pytest.raises(OrderExecutionError, match="invalid_identity"):
        worker._spec_exit_submission_key(order)
    order = submission()
    order.order_source = OrderSource.MANUAL
    with pytest.raises(OrderExecutionError, match="invalid_identity"):
        worker._spec_exit_submission_key(order)


def test_row_and_list_payload_expose_dispatch_state():
    from src.orders.routes.orders import _record_list_payload, _record_payload
    row = OrderRecord(spec_exit_key=KEY, spec_exit_dispatch_state="DISPATCHING")
    assert _record_payload(row)["spec_exit_dispatch_state"] == "DISPATCHING"
    assert _record_list_payload(row)["spec_exit_dispatch_state"] == "DISPATCHING"


@pytest.mark.asyncio
async def test_confirmed_predispatch_rejection_can_resume_same_row(tmp_path):
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    blocked = service(repo, position=0)
    first = await blocked.submit_order(submission())
    assert first.status is OrderStatus.REJECTED
    assert first.spec_exit_dispatch_state == "PREPARED"
    blocked._submit_to_ib.assert_not_awaited()
    retried = service(repo)
    result = await retried.submit_order(submission())
    assert result.id == first.id
    assert result.status is OrderStatus.SUBMITTED
    assert result.rejection_reason is None
    assert result.spec_exit_dispatch_state == "ORDER_KNOWN"
    retried._submit_to_ib.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["adapter_order_ref", "broker_order_id", "broker_permanent_id", "executed_at"])
async def test_prepared_broker_evidence_cannot_rearm(tmp_path, evidence):
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    row = await prepare(service(repo))
    value = OPENED if evidence == "executed_at" else "native-123"
    await repo.update_fields(row.id, {evidence: value, "status": OrderStatus.REJECTED})
    current = await repo.get_by_id(row.id)
    assert not await repo.claim_spec_exit_dispatch(current)
    worker = service(repo)
    assert (await worker.submit_order(submission())).id == row.id
    worker._submit_to_ib.assert_not_awaited()


@pytest.mark.asyncio
async def test_generic_update_cannot_downgrade_dispatch_phase(tmp_path):
    repo = repository(make_database(tmp_path))
    row = await prepare(service(repo))
    await repo.claim_spec_exit_dispatch(row)
    with pytest.raises(ValueError, match="dedicated CAS"):
        await repo.update_fields(row.id, {"spec_exit_dispatch_state": "PREPARED"})
    assert (await repo.get_by_id(row.id)).spec_exit_dispatch_state == "DISPATCHING"


@pytest.mark.asyncio
async def test_lost_insert_acknowledgement_recovers_existing_prepared_row(tmp_path):
    path = make_database(tmp_path)
    await add_entry(repository(path))
    lost = False

    class LostInsertAck(SQLiteSession):
        inserted = False

        async def execute(self, sql, parameters=()):
            self.inserted = self.inserted or sql.startswith("INSERT INTO orders")
            return await super().execute(sql, parameters)

        async def __aexit__(self, kind, error, traceback):
            nonlocal lost
            await super().__aexit__(kind, error, traceback)
            if kind is None and self.inserted and not lost:
                lost = True
                raise TimeoutError("insertion committed before response loss")

    flaky_repo = OrderRepository(lambda: LostInsertAck(path), RetryPolicy(attempts=1))
    first = service(flaky_repo)
    with pytest.raises(OrderExecutionError, match="failed to persist"):
        await first.submit_order(submission())
    first._submit_to_ib.assert_not_awaited()
    repo = repository(path)
    existing = await repo.get_by_spec_exit_key(KEY)
    assert existing.spec_exit_dispatch_state == "PREPARED"
    restarted = service(repo)
    assert (await restarted.submit_order(submission())).id == existing.id
    restarted._submit_to_ib.assert_awaited_once()
    assert len(await repo.fetch_all("SELECT * FROM orders WHERE spec_exit_key IS NOT NULL")) == 1


@pytest.mark.asyncio
async def test_unrelated_unique_failure_is_not_reported_as_spec_success(tmp_path):
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    await repo.execute("CREATE UNIQUE INDEX uq_test_symbol ON orders(symbol)")
    with pytest.raises(sqlite3.IntegrityError, match="orders.symbol"):
        await prepare(service(repo))
    assert await repo.get_by_spec_exit_key(KEY) is None


@pytest.mark.asyncio
async def test_actual_broker_rejection_is_known_and_never_rearmed(tmp_path):
    from src.orders.service import IBOrderError

    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    first = service(repo, broker=AsyncMock(side_effect=IBOrderError("broker rejected")))

    async def reject(row, error, *, reason):
        await repo.update_fields(row.id, {"status": OrderStatus.REJECTED, "rejection_reason": reason})

    first._mark_submission_failed = reject
    result = await first.submit_order(submission())
    assert result.status is OrderStatus.REJECTED
    assert result.spec_exit_dispatch_state == "ORDER_KNOWN"
    restarted = service(repo)
    assert (await restarted.submit_order(submission())).id == result.id
    restarted._submit_to_ib.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [1, 2])
async def test_actual_position_at_or_below_saved_target_does_not_close_more(tmp_path, position):
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    worker = service(repo, position=position)
    result = await worker.submit_order(submission())
    assert result.status is OrderStatus.REJECTED
    assert result.spec_exit_dispatch_state == "PREPARED"
    worker._submit_to_ib.assert_not_awaited()


@pytest.mark.asyncio
async def test_optional_legacy_adapter_metadata_cannot_replace_entry_lifecycle_proof(tmp_path):
    repo = repository(make_database(tmp_path))
    order = submission()
    order.raw_payload["metadata"]["spec_exit_entry_adapter_id"] = "other-broker"
    worker = service(repo)
    result = await worker.submit_order(order)
    # Runner owns current execution admission. A legacy adapter metadata field
    # is not authority, and absent opening evidence still prevents dispatch.
    assert result.status is OrderStatus.REJECTED
    assert result.spec_exit_dispatch_state == "PREPARED"
    worker._submit_to_ib.assert_not_awaited()


@pytest.mark.asyncio
async def test_crypto_spec_admission_fails_without_changing_legacy_crypto(tmp_path):
    repo = repository(make_database(tmp_path))
    worker = service(repo)
    order = submission()
    order.sec_type = "CRYPTO_SPOT"
    with pytest.raises(OrderExecutionError, match="invalid_identity"):
        worker._spec_exit_submission_key(order)
    order.raw_payload = {}
    assert worker._spec_exit_submission_key(order) is None


@pytest.mark.asyncio
async def test_receipt_metadata_and_original_performance_links_are_preserved(tmp_path):
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    worker = service(repo)
    order = submission()
    receipt = {"selectedDecision": {"action": "REDUCE", "percent": 50}, "initialQuantity": 4}
    order.raw_payload["metadata"]["spec_exit_receipt"] = deepcopy(receipt)
    row = await worker.submit_order(order)
    assert row.raw_payload["metadata"]["spec_exit_receipt"] == receipt
    assert row.raw_payload["metadata"]["performanceEntryLinks"] == [{"order_id": "1", "quantity": 2}]


@pytest.mark.asyncio
async def test_list_capability_tracks_real_index_without_mutation_or_cache(tmp_path):
    import httpx
    from fastapi import FastAPI
    from src.orders.routes.orders import router

    repo = repository(make_database(tmp_path))
    app = FastAPI()
    app.state.order_repository = repo
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
        response = await client.get("/orders", params={"include_spec_exit_capability": "true"})
        assert response.status_code == 200
        assert response.json()["specExitAdmission"] == {"supported": True, "version": "v1"}
        await repo.execute("DROP INDEX uq_orders_spec_exit_key")
        response = await client.get("/orders", params={"include_spec_exit_capability": "true"})
        assert response.json()["specExitAdmission"] == {"supported": False, "version": "v1",
                                   "reason": "schema_or_unique_index_unavailable"}
    assert not await repo.fetch_all("SELECT * FROM orders")


@pytest.mark.asyncio
async def test_schema_refresh_never_creates_keyless_row_after_migration(tmp_path):
    repo = repository(make_database(tmp_path, columns=False, index=None))
    await add_entry(repo)
    assert "spec_exit_key" not in await repo._get_available_columns()
    await repo.execute("ALTER TABLE orders ADD COLUMN spec_exit_key TEXT NULL")
    await repo.execute("ALTER TABLE orders ADD COLUMN spec_exit_dispatch_state TEXT NULL")
    await repo.execute("CREATE UNIQUE INDEX alternate_exit_key ON orders(spec_exit_key)")
    worker = service(repo)
    result = await worker.submit_order(submission())
    assert result.spec_exit_key == KEY
    assert result.spec_exit_dispatch_state == "ORDER_KNOWN"
    assert (await repo.get_by_spec_exit_key(KEY)).id == result.id


@pytest.mark.asyncio
async def test_orders_generated_performance_links_do_not_conflict_on_replay(tmp_path):
    from ati_shared_sdk.common.trade_attribution import AttributedEntryLink, CloseOrderAttribution

    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    worker = service(repo)
    order = submission()
    order.raw_payload["metadata"].pop("performanceEntryLinks")
    retry = deepcopy(order)
    worker._preview_exit_trade_attribution = AsyncMock(return_value=CloseOrderAttribution(
        None, "Long", OPENED,
        [AttributedEntryLink("1", "spec-deployment:7", "Strategy 7", 2, OPENED, "BUY")],
        ["spec-deployment:7"], ["Strategy 7"],
    ))
    result = await worker.submit_order(order)
    repeated = await service(repo).submit_order(retry)
    assert repeated.id == result.id
    assert repeated.raw_payload["metadata"]["performanceEntryLinks"][0]["order_id"] == "1"
    same_object_retry = await service(repo).submit_order(order)
    assert same_object_retry.id == result.id
    assert "performanceEntryLinks" not in order.raw_payload["metadata"]


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [
    {"Key_name": "custom_key", "Non_unique": 0, "Column_name": "spec_exit_key", "Sub_part": None},
    {"Key_name": "custom_key", "Non_unique": 1, "Column_name": "spec_exit_key", "Sub_part": None},
    {"Key_name": "custom_key", "Non_unique": 0, "Column_name": "spec_exit_key", "Sub_part": 10},
])
async def test_mysql_schema_introspection_requires_full_unique_key(index):
    from sqlalchemy.exc import IntegrityError

    repo = OrderRepository(None)

    async def inspect(sql):
        if sql.startswith("PRAGMA"):
            raise RuntimeError("MariaDB does not support PRAGMA")
        if sql == "SHOW COLUMNS FROM orders":
            return [{"Field": name, "Null": "YES"} for name in ("spec_exit_key", "spec_exit_dispatch_state")]
        if sql == "SHOW INDEX FROM orders":
            return [index]
        raise AssertionError(sql)

    repo.fetch_all = inspect
    if index["Non_unique"] or index["Sub_part"] is not None:
        with pytest.raises(RuntimeError, match="unique_index_unavailable"):
            await repo.validate_spec_exit_admission_schema()
    else:
        await repo.validate_spec_exit_admission_schema()
        error = IntegrityError("insert", {}, Exception("Duplicate entry 'value' for key 'custom_key'"))
        assert repo._is_spec_exit_key_conflict(error)
        unrelated = IntegrityError("insert", {}, Exception("Duplicate entry 'value' for key 'other_key'"))
        assert not repo._is_spec_exit_key_conflict(unrelated)


def expected_scope(**changes):
    scope = {
        "expected_account": "DU123", "expected_contract_id": 320227571,
        "expected_deployment_id": 7, "expected_workflow_id": "wf-7",
        "expected_spec_hash": "spec-7", "expected_adapter_id": "ibkr_paper",
        "expected_opened_at": OPENED.isoformat(),
    }
    return {**scope, **changes}


def orders_app(repo, *, reporter=None):
    from fastapi import FastAPI
    from src.orders.routes.orders import router
    app = FastAPI()
    app.state.order_repository = repo
    app.state.order_service = service(repo)
    app.include_router(router)
    if reporter is not None:
        from ati_shared_sdk.common.audit_middleware import install_audit_http_middleware
        install_audit_http_middleware(app, service="orders", reporter=reporter)
    return app


@pytest.mark.asyncio
async def test_scoped_read_uses_real_service_without_submission_or_connection_bootstrap(tmp_path):
    import json
    import httpx
    repo = repository(make_database(tmp_path))
    entry = await add_entry(repo)
    app = orders_app(repo)
    app.state.order_service = OrderExecutionService(repo, OrdersServiceSettings())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
        response = await client.get(f"/orders/{entry.id}", headers={"X-Spec-Exit-Scope": json.dumps(expected_scope())})
        assert response.status_code == 200
        assert response.json()["scopeVerified"] == "spec-exit.v1"


@pytest.mark.asyncio
async def test_existing_detail_scoped_receipt_redacts_account_and_audit_header(tmp_path):
    import json
    import httpx
    repo = repository(make_database(tmp_path))
    await add_entry(repo)
    order = submission()
    order.raw_payload["metadata"]["spec_exit_receipt"] = {
        "initialQuantity": 4, "account": "DU123", "decision": {"accountId": "DU123", "action": "REDUCE"},
    }
    pending = await prepare(service(repo), order)
    reporter = SimpleNamespace(enabled=True, emit_nowait=Mock())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=orders_app(repo, reporter=reporter)), base_url="http://orders") as client:
        response = await client.get(f"/orders/{pending.id}", headers={"X-Spec-Exit-Scope": json.dumps(expected_scope())})
        assert response.status_code == 200
        payload = response.json()
        assert payload["scopeVerified"] == "spec-exit.v1"
        assert payload["order"]["command_id"] == order.command_id
        assert payload["order"]["raw_payload"]["metadata"]["spec_exit_receipt"] == {
            "initialQuantity": 4, "decision": {"action": "REDUCE"},
        }
        assert "DU123" not in response.text
        unscoped = await client.get(f"/orders/{pending.id}")
        assert "scopeVerified" not in unscoped.json()
        assert "DU123" not in unscoped.text
        listing = await client.get("/orders", params={"command_id": order.command_id})
        assert listing.json()["items"][0]["id"] == pending.id
        assert "command_id" not in listing.json()["items"][0]
        assert "account" not in listing.json()["items"][0]
        assert "raw_payload" not in listing.json()["items"][0]
        assert "specExitAdmission" not in listing.json()
        assert (await client.get("/orders/spec-exit-admission/capability")).status_code == 404
    assert reporter.emit_nowait.call_count == 4
    audit_text = repr(reporter.emit_nowait.call_args_list)
    assert "DU123" not in audit_text
    assert "X-Spec-Exit-Scope" not in audit_text
    assert "expected_account" not in audit_text


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"expected_account": "OTHER"}, {"expected_adapter_id": "other_adapter"},
    {"expected_contract_id": 111}, {"expected_deployment_id": 8},
    {"expected_workflow_id": "other"}, {"expected_spec_hash": "other"},
    {"expected_local_symbol": "OTHER"},
    {"expected_opened_at": "2026-10-17T13:00:00Z"},
])
async def test_scoped_detail_rejects_cross_identity_probe_without_echo(tmp_path, changes):
    import json
    import httpx
    repo = repository(make_database(tmp_path))
    entry = await add_entry(repo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=orders_app(repo)), base_url="http://orders") as client:
        response = await client.get(f"/orders/{entry.id}", headers={"X-Spec-Exit-Scope": json.dumps(expected_scope(**changes))})
        assert response.status_code == 404
        assert response.json() == {"detail": f"order {entry.id} not found"}


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["{", "[]", "{}", '{"expected_account":"DU123"}',
    '{"expected_account":"DU123","expected_contract_id":320227571,"expected_deployment_id":true,"expected_workflow_id":"wf-7","expected_spec_hash":"spec-7"}',
])
async def test_scoped_detail_rejects_malformed_or_incomplete_header_without_echo(tmp_path, header):
    import httpx
    repo = repository(make_database(tmp_path))
    entry = await add_entry(repo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=orders_app(repo)), base_url="http://orders") as client:
        response = await client.get(f"/orders/{entry.id}", headers={"X-Spec-Exit-Scope": header})
        assert response.status_code == 422
        assert response.json() == {"detail": "invalid spec exit scope"}


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"account": "OTHER"}, {"adapter_id": "other_adapter"},
    {"contract_fingerprint": "conid:111"}, {"contract_fingerprint": None},
    {"deployment_id": 8}, {"metrics_owner_id": "spec-deployment:8"},
    {"workflow_id": "other"}, {"spec_hash": "other"},
    {"executed_at": datetime(2026, 10, 17, 15, tzinfo=timezone.utc)},
    {"executed_at": None}, {"reduce_only": True}, {"is_deleted": True},
])
async def test_final_admission_rechecks_every_original_entry_scope(tmp_path, changes):
    repo = repository(make_database(tmp_path))
    entry = await add_entry(repo)
    # Seed a different original row, including an immutable adapter identity.
    for key, value in changes.items():
        if isinstance(value, datetime):
            value = repo._format_datetime(value)
        await repo.execute(f"UPDATE orders SET {key} = ? WHERE id = ?", [value, entry.id])
    worker = service(repo)
    result = await worker.submit_order(submission())
    assert result.status is OrderStatus.REJECTED
    assert result.rejection_reason in {"spec_exit_original_entry_unconfirmed", "close_position_lifecycle_changed"}
    assert result.spec_exit_dispatch_state == "PREPARED"
    worker._submit_to_ib.assert_not_awaited()


@pytest.mark.asyncio
async def test_later_fill_requires_explicit_lifecycle_but_legacy_owner_fields_may_be_absent(tmp_path):
    repo = repository(make_database(tmp_path))
    entry = await add_entry(repo)
    await repo.update_fields(entry.id, {
        "executed_at": datetime(2026, 10, 17, 15, tzinfo=timezone.utc),
        "position_opened_at": OPENED, "workflow_id": None, "spec_hash": None,
        "deployment_id": None,
    })
    stored = await repo.get_by_id(entry.id)
    assert OrderExecutionService.spec_exit_record_matches_scope(stored, expected_scope())
    worker = service(repo)
    result = await worker.submit_order(submission())
    assert result.spec_exit_dispatch_state == "ORDER_KNOWN"
    worker._submit_to_ib.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("active_adapter", ["other_adapter", None])
async def test_scoped_historical_detail_does_not_require_a_live_adapter(tmp_path, active_adapter):
    import json
    import httpx
    repo = repository(make_database(tmp_path))
    entry = await add_entry(repo)
    app = orders_app(repo)
    resolver = app.state.order_service._active_adapter_identity
    if active_adapter is None:
        resolver.side_effect = RuntimeError("broker config unavailable")
    else:
        resolver.return_value = (active_adapter, "PAPER")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
        # This verifies stored identity only; action admission still checks the
        # current adapter independently. Historical reads survive broker loss.
        response = await client.get(f"/orders/{entry.id}", headers={"X-Spec-Exit-Scope": json.dumps(expected_scope())})
        assert response.status_code == 200
        assert response.json()["scopeVerified"] == "spec-exit.v1"
        wrong_scope = {**expected_scope(), "expected_adapter_id": "wrong_adapter"}
        mismatch = await client.get(f"/orders/{entry.id}", headers={"X-Spec-Exit-Scope": json.dumps(wrong_scope)})
        assert mismatch.status_code == 404
        assert "scopeVerified" not in mismatch.json()
        assert "DU123" not in mismatch.text
        unscoped = await client.get(f"/orders/{entry.id}")
        assert unscoped.status_code == 200
        resolver.assert_not_awaited()


@pytest.mark.asyncio
async def test_broker_switch_blocks_actions_without_blocking_stored_scope_reads(tmp_path):
    import json
    import httpx
    repo = repository(make_database(tmp_path))
    entry = await add_entry(repo)
    app = orders_app(repo)
    app.state.order_service._ensure_broker_switch_allows_submission.side_effect = OrderExecutionError("broker switch blocked")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://orders") as client:
        response = await client.get(f"/orders/{entry.id}", headers={"X-Spec-Exit-Scope": json.dumps(expected_scope())})
        assert response.status_code == 200
        assert response.json()["scopeVerified"] == "spec-exit.v1"
        app.state.order_service._active_adapter_identity.assert_not_awaited()
        assert (await client.get(f"/orders/{entry.id}")).status_code == 200
        app.state.order_service._ensure_broker_switch_allows_submission.assert_not_awaited()
