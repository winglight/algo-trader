from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import MethodType

import pytest
from sqlalchemy.exc import IntegrityError

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.orders import (
    OrderQuery,
    OrderRecord,
    OrderRepository,
    OrderSide,
    OrderSource,
    OrderStatus,
    OrderType,
)
from src.orders.models import OrderFillRecord

from tests.orders.schema import order_fills_schema_sql, orders_schema_sql


async def _setup_repository():
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with engine.begin() as session:
        await session.execute(orders_schema_sql())
        await session.execute(order_fills_schema_sql())

    repository = OrderRepository(session_factory)
    return engine, repository


def test_create_and_fetch_order():
    async def scenario():
        engine, repository = await _setup_repository()

        order_timestamp = datetime(2024, 5, 1, 9, 30, 0)
        record = OrderRecord(
            command_id="cmd-001",
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=10,
            order_type=OrderType.LIMIT,
            limit_price=175.5,
            status=OrderStatus.SUBMITTED,
            order_source=OrderSource.MANUAL,
            strategy=None,
            order_timestamp=order_timestamp,
            raw_payload={"notes": "initial order"},
            invoker="orders_api",
            invoker_type="user",
        )

        created = await repository.create(record)
        assert created.id is not None
        assert created.symbol == "AAPL"
        assert created.side is OrderSide.BUY
        assert created.limit_price == 175.5
        assert created.command_id == "cmd-001"
        assert created.order_timestamp == order_timestamp
        assert created.raw_payload == {"notes": "initial order"}

        fetched = await repository.get_by_id(created.id)
        assert fetched is not None
        assert fetched.id == created.id
        assert fetched.status is OrderStatus.SUBMITTED
        assert fetched.command_id == "cmd-001"
        assert fetched.order_timestamp == order_timestamp

        await engine.dispose()

    asyncio.run(scenario())


def test_get_by_identifiers_finds_matches():
    async def scenario():
        engine, repository = await _setup_repository()

        created = await repository.create(
            OrderRecord(
                symbol="MSFT",
                side=OrderSide.SELL,
                quantity=5,
                order_type=OrderType.MARKET,
                status=OrderStatus.SUBMITTED,
                ib_order_id="9001",
                client_order_id="client-9001",
            )
        )

        assert created.id is not None

        by_id = await repository.get_by_identifiers(id=created.id)
        assert by_id is not None
        assert by_id.id == created.id

        by_ib = await repository.get_by_identifiers(ib_order_id="9001")
        assert by_ib is not None
        assert by_ib.id == created.id

        by_client = await repository.get_by_identifiers(client_order_id="client-9001")
        assert by_client is not None
        assert by_client.id == created.id

        await engine.dispose()

    asyncio.run(scenario())


def test_update_and_soft_delete():
    async def scenario():
        engine, repository = await _setup_repository()

        record = OrderRecord(
            symbol="ESM4",
            side=OrderSide.SELL,
            quantity=2,
            order_type=OrderType.MARKET,
            status=OrderStatus.SUBMITTED,
            order_source=OrderSource.STRATEGY,
        )

        created = await repository.create(record)
        assert created.id is not None

        executed_at = datetime.now(timezone.utc)
        updated = await repository.update_fields(
            created.id,
            {
                "status": OrderStatus.FILLED,
                "filled_quantity": 2,
                "avg_fill_price": 4200.25,
                "executed_at": executed_at,
                "commission": 1.25,
                "realized_pnl": 1.5,
                "unrealized_pnl": -0.5,
                "pnl": 1.0,
                "rejection_reason": "manual override",
            },
        )
        assert updated is not None
        assert updated.status is OrderStatus.FILLED
        assert updated.executed_at is not None
        assert updated.avg_fill_price == pytest.approx(4200.25)
        assert updated.realized_pnl == pytest.approx(1.5)
        assert updated.unrealized_pnl == pytest.approx(-0.5)
        assert updated.pnl == pytest.approx(1.0)
        assert updated.rejection_reason == "manual override"

        await repository.mark_deleted([created.id])

        active = await repository.list(OrderQuery(symbol="ESM4"))
        assert active == []

        archived = await repository.list(OrderQuery(symbol="ESM4", include_deleted=True))
        assert len(archived) == 1
        assert archived[0].is_deleted is True

        await engine.dispose()

    asyncio.run(scenario())


def test_list_filters_apply_correctly():
    async def scenario():
        engine, repository = await _setup_repository()

        now = datetime.now(timezone.utc)
        records = [
            OrderRecord(
                symbol="AAPL",
                status=OrderStatus.SUBMITTED,
                quantity=1,
                order_source=OrderSource.MANUAL,
            ),
            OrderRecord(
                symbol="AAPL",
                status=OrderStatus.FILLED,
                quantity=1,
                order_source=OrderSource.STRATEGY,
                strategy="alpha",
                order_timestamp=now - timedelta(minutes=5),
            ),
            OrderRecord(
                symbol="MSFT",
                status=OrderStatus.CANCELLED,
                quantity=3,
                order_source=OrderSource.RISK,
                order_timestamp=now - timedelta(days=1),
            ),
        ]

        for record in records:
            await repository.create(record)

        filtered = await repository.list(
            OrderQuery(
                symbol="AAPL",
                statuses=[OrderStatus.FILLED],
                order_source=OrderSource.STRATEGY,
                created_from=now - timedelta(minutes=10),
                created_to=now + timedelta(minutes=1),
            )
        )
        assert len(filtered) == 1
        assert filtered[0].symbol == "AAPL"
        assert filtered[0].status is OrderStatus.FILLED
        assert filtered[0].strategy == "alpha"

        await engine.dispose()

    asyncio.run(scenario())


def test_trade_match_query_skips_missing_columns():
    async def scenario():
        engine, repository = await _setup_repository()

        # Prime column cache, then simulate a database lacking order_timestamp/created_at.
        await repository._get_available_columns()
        repository._orders_columns = {
            "id",
            "symbol",
            "side",
            "status",
            "is_deleted",
            "executed_at",
        }

        recorded: dict[str, object] = {}

        async def fake_fetch_all(self, sql, params=None):  # type: ignore[override]
            recorded["sql"] = sql
            recorded["params"] = params
            return []

        repository.fetch_all = MethodType(fake_fetch_all, repository)

        await repository.find_candidates_for_trade_match(
            symbols=["ES"],
            account=None,
            side=OrderSide.BUY,
            event_time=datetime.now(timezone.utc),
            window=timedelta(minutes=15),
            limit=10,
        )

        sql = recorded.get("sql")
        assert isinstance(sql, str)
        assert "order_timestamp" not in sql
        assert "created_at" not in sql
        assert "ORDER BY executed_at DESC" in sql

        await engine.dispose()

    asyncio.run(scenario())


def test_trade_match_query_does_not_reference_order_timestamp_even_if_present():
    async def scenario():
        engine, repository = await _setup_repository()
        await repository._get_available_columns()

        recorded: dict[str, object] = {}

        async def fake_fetch_all(self, sql, params=None):  # type: ignore[override]
            recorded["sql"] = sql
            recorded["params"] = params
            return []

        repository.fetch_all = MethodType(fake_fetch_all, repository)

        await repository.find_candidates_for_trade_match(
            symbols=["ES"],
            account="DU1",
            side=OrderSide.SELL,
            event_time=datetime.now(timezone.utc),
            window=timedelta(minutes=15),
            limit=5,
        )

        sql = recorded.get("sql")
        assert isinstance(sql, str)
        assert "ORDER BY executed_at DESC, order_timestamp" not in sql
        assert "ORDER BY executed_at DESC" in sql

        await engine.dispose()

    asyncio.run(scenario())


def test_metrics_owner_filter_matches_owner_and_strategy():
    async def scenario():
        engine, repository = await _setup_repository()

        await repository.create(
            OrderRecord(
                symbol="ESM4",
                side=OrderSide.BUY,
                quantity=1,
                order_type=OrderType.MARKET,
                status=OrderStatus.FILLED,
                strategy="parent",
                metrics_owner_id="parent",
            )
        )
        await repository.create(
            OrderRecord(
                symbol="ESM4",
                side=OrderSide.SELL,
                quantity=1,
                order_type=OrderType.MARKET,
                status=OrderStatus.FILLED,
                strategy="child",
                metrics_owner_id="parent",
            )
        )

        owner_results = await repository.list(
            OrderQuery(metrics_owner_id="parent", include_deleted=True)
        )
        assert {record.strategy for record in owner_results} == {"parent", "child"}

        child_results = await repository.list(
            OrderQuery(strategy="child", include_deleted=True)
        )
        assert len(child_results) == 1
        assert child_results[0].strategy == "child"

        await engine.dispose()

    asyncio.run(scenario())


def test_count_and_list_open_orders():
    async def scenario():
        engine, repository = await _setup_repository()

        open_order = OrderRecord(
            symbol="TSLA",
            status=OrderStatus.SUBMITTED,
            quantity=5,
            order_source=OrderSource.MANUAL,
            ib_order_id="5001",
        )
        pending_order = OrderRecord(
            symbol="TSLA",
            status=OrderStatus.PENDING_SUBMIT,
            quantity=3,
            order_source=OrderSource.STRATEGY,
            ib_order_id="5002",
        )
        closed_order = OrderRecord(
            symbol="TSLA",
            status=OrderStatus.FILLED,
            quantity=5,
            order_source=OrderSource.MANUAL,
        )

        for record in (open_order, pending_order, closed_order):
            await repository.create(record)

        query = OrderQuery(symbol="TSLA")
        total = await repository.count(query)
        assert total == 3

        open_orders = await repository.list_open_orders()
        assert {order.status for order in open_orders} == {
            OrderStatus.SUBMITTED,
            OrderStatus.PENDING_SUBMIT,
        }

        await engine.dispose()

    asyncio.run(scenario())


def test_insert_fill_ignores_duplicate_exec_ids():
    async def scenario():
        engine, repository = await _setup_repository()

        order = await repository.create(
            OrderRecord(
                symbol="ES",
                side=OrderSide.BUY,
                quantity=1,
                order_type=OrderType.MARKET,
                status=OrderStatus.SUBMITTED,
            )
        )
        assert order.id is not None

        fill = OrderFillRecord(
            order_id=order.id,
            exec_id="exec-duplicate",
            fill_time=datetime.now(timezone.utc),
            quantity=1.0,
            price=4800.25,
            commission=1.25,
            realized_pnl=5.0,
            currency="USD",
        )

        stored, created = await repository.insert_fill(fill)
        assert created is True
        assert stored.exec_id == "exec-duplicate"

        duplicate, created_again = await repository.insert_fill(fill)
        assert created_again is False
        assert duplicate.id == stored.id

        fills = await repository.list_fills_for_order(order.id)
        assert len(fills) == 1

        await engine.dispose()

    asyncio.run(scenario())


def test_insert_fill_handles_duplicate_error_message(monkeypatch):
    async def scenario():
        engine, repository = await _setup_repository()

        order = await repository.create(
            OrderRecord(
                symbol="ES",
                side=OrderSide.BUY,
                quantity=1,
                order_type=OrderType.MARKET,
                status=OrderStatus.SUBMITTED,
            )
        )
        assert order.id is not None

        fill = OrderFillRecord(
            order_id=order.id,
            exec_id="exec-conflict",
            fill_time=datetime.now(timezone.utc),
            quantity=1.0,
            price=4800.25,
        )

        stored, created = await repository.insert_fill(fill)
        assert created is True
        assert stored.exec_id == "exec-conflict"

        original_execute = repository.execute

        async def flaky_execute(sql, params=None, *, commit=True):
            if "INSERT INTO order_fills" in sql:
                raise IntegrityError(
                    "Duplicate entry 'exec-conflict' for key 'uq_order_fills_exec'",
                    None,
                    None,
                )
            return await original_execute(sql, params, commit=commit)

        monkeypatch.setattr(repository, "execute", flaky_execute)

        duplicate, created_again = await repository.insert_fill(fill)
        assert created_again is False
        assert duplicate.exec_id == stored.exec_id

        await engine.dispose()

    asyncio.run(scenario())


def test_create_accepts_legacy_payload():
    class LegacyOrder:
        def __init__(self):
            self.symbol = "ES"
            self.side = OrderSide.BUY
            self.quantity = 1
            self.order_type = OrderType.MARKET
            self.status = OrderStatus.SUBMITTED

        def model_dump(self):
            return {
                "symbol": self.symbol,
                "side": self.side,
                "quantity": self.quantity,
                "order_type": self.order_type,
                "status": self.status,
            }

    async def scenario():
        engine, repository = await _setup_repository()
        legacy = LegacyOrder()
        created = await repository.create(legacy)  # type: ignore[arg-type]
        assert created.symbol == "ES"
        await engine.dispose()

    asyncio.run(scenario())


def test_update_fill_fields_rounds_and_persists():
    async def scenario():
        engine, repository = await _setup_repository()

        order = await repository.create(
            OrderRecord(
                symbol="MES",
                side=OrderSide.BUY,
                quantity=1,
                order_type=OrderType.MARKET,
                status=OrderStatus.SUBMITTED,
            )
        )
        assert order.id is not None

        fill = OrderFillRecord(
            order_id=order.id,
            exec_id="exec-update",
            fill_time=datetime.now(timezone.utc),
            quantity=1.0,
            price=6875.0,
        )
        stored, created = await repository.insert_fill(fill)
        assert created is True
        assert stored.commission is None

        refreshed = await repository.update_fill_fields(
            "exec-update",
            commission=0.629,
            realized_pnl=12.3456,
            currency="usd",
        )
        assert refreshed is not None
        assert refreshed.commission == pytest.approx(0.63)
        assert refreshed.realized_pnl == pytest.approx(12.35)
        assert refreshed.currency == "USD"

        await engine.dispose()

    asyncio.run(scenario())


def test_move_fill_to_order_reassigns_exec():
    async def scenario():
        engine, repository = await _setup_repository()

        primary = await repository.create(
            OrderRecord(
                symbol="MES",
                side=OrderSide.BUY,
                quantity=1,
                order_type=OrderType.MARKET,
                status=OrderStatus.SUBMITTED,
            )
        )
        secondary = await repository.create(
            OrderRecord(
                symbol="MES",
                side=OrderSide.SELL,
                quantity=1,
                order_type=OrderType.MARKET,
                status=OrderStatus.SUBMITTED,
            )
        )
        assert primary.id and secondary.id

        fill = OrderFillRecord(
            order_id=primary.id,
            exec_id="exec-move",
            fill_time=datetime.now(timezone.utc),
            quantity=1.0,
            price=6876.0,
        )
        await repository.insert_fill(fill)

        previous, updated = await repository.move_fill_to_order("exec-move", secondary.id)
        assert previous is not None and updated is not None
        assert previous.order_id == primary.id
        assert updated.order_id == secondary.id

        await engine.dispose()

    asyncio.run(scenario())


def test_update_fields_reassigns_perm_id():
    async def scenario():
        engine, repository = await _setup_repository()
        first = await repository.create(
            OrderRecord(
                symbol="MES",
                side=OrderSide.BUY,
                quantity=1,
                order_type=OrderType.MARKET,
                status=OrderStatus.SUBMITTED,
                ib_perm_id="PERM-123",
            )
        )
        assert first.id is not None
        second = await repository.create(
            OrderRecord(
                symbol="MES",
                side=OrderSide.BUY,
                quantity=1,
                order_type=OrderType.MARKET,
                status=OrderStatus.SUBMITTED,
            )
        )
        assert second.id is not None

        updated = await repository.update_fields(second.id, {"ib_perm_id": "PERM-123"})
        refreshed_first = await repository.get_by_id(first.id)
        refreshed_second = await repository.get_by_id(second.id)
        assert refreshed_first is not None
        assert refreshed_first.ib_perm_id in (None, "")
        assert refreshed_second is not None
        assert refreshed_second.ib_perm_id == "PERM-123"
        assert updated is not None
        assert updated.ib_perm_id == "PERM-123"

        await engine.dispose()

    asyncio.run(scenario())
