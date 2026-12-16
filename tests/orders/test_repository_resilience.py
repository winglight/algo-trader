import asyncio
import pytest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from src.orders.repository import OrderRepository
from src.orders.models import OrderFillRecord, OrderRecord, OrderStatus, OrderSide, OrderType
from ati_shared_sdk.database.settings import RetryPolicy

@pytest.fixture
def mock_session():
    session = AsyncMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.after_commit = Mock()
    # Context manager support
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=None)
    return session

@pytest.fixture
def mock_session_factory(mock_session):
    factory = MagicMock(return_value=mock_session)
    return factory

@pytest.fixture
def repository(mock_session_factory):
    # Use a policy with small delays for testing
    policy = RetryPolicy(attempts=3, base_delay=0.01, max_delay=0.1)
    return OrderRepository(session_factory=mock_session_factory, retry_policy=policy)


@pytest.mark.asyncio
async def test_crypto_schema_upgrades_an_existing_database_once(repository):
    legacy = [{"name": name, "nullable": "NO"} for name in
              ("signed_contracts_decimal", "mark_notional_decimal", "funding_rate_decimal")]
    migrated = [{**row, "nullable": "YES"} for row in legacy]
    unique = [{"name": "crypto_strategy_command_id", "non_unique": 0}]
    repository._get_available_columns = AsyncMock(return_value={
        "execution_policy_id", "reduce_only", "margin_mode", "leverage_decimal",
    })
    repository.fetch_all = AsyncMock(side_effect=[legacy, [], unique, migrated, unique])
    repository.execute = AsyncMock()

    await repository.ensure_crypto_strategy_schema()
    await repository.ensure_crypto_strategy_schema()

    assert repository._crypto_strategy_schema_ready
    first, second = (call.args[0] for call in repository.execute.await_args_list)
    assert "MODIFY COLUMN funding_rate_decimal DECIMAL(38,18) NULL" in first
    assert "ADD UNIQUE KEY IF NOT EXISTS uq_orders_crypto_strategy_command" in second


@pytest.mark.asyncio
async def test_crypto_schema_installs_missing_perpetual_schema_before_the_new_migrations(repository):
    legacy = [{"name": name, "nullable": "NO"} for name in
              ("signed_contracts_decimal", "mark_notional_decimal", "funding_rate_decimal")]
    unique = [{"name": "crypto_strategy_command_id", "non_unique": 0}]
    repository.fetch_all = AsyncMock(side_effect=[[], legacy, [], unique])
    repository.execute = AsyncMock()

    await repository.ensure_crypto_strategy_schema()

    assert repository._crypto_strategy_schema_ready
    perpetual, ledger, optional_terms, commands = (call.args[0] for call in repository.execute.await_args_list)
    assert "ADD COLUMN IF NOT EXISTS leverage_decimal" in perpetual
    assert "CREATE TABLE IF NOT EXISTS funding_ledger" in ledger
    assert "MODIFY COLUMN funding_rate_decimal DECIMAL(38,18) NULL" in optional_terms
    assert "ADD UNIQUE KEY IF NOT EXISTS uq_orders_crypto_strategy_command" in commands

@pytest.mark.asyncio
async def test_create_retry_success(repository, mock_session):
    # Mock available columns
    repository._orders_columns = {"id", "symbol", "status", "created_at", "updated_at", "side", "quantity", "order_type", "is_deleted"}

    # Setup
    order = OrderRecord(
        adapter_id="ibkr_paper",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=10,
        order_type=OrderType.MARKET,
        status=OrderStatus.PENDING_SUBMIT
    )
    
    # Mock execute to fail once then succeed
    mock_session.execute.side_effect = [
        Exception("Transient Error"),
        MagicMock(rowcount=1)
    ]

    # Mock _fetch_inserted_row to avoid mocking internal SQL calls
    repository._fetch_inserted_row = AsyncMock(return_value={
        "id": 123,
        "symbol": "AAPL",
        "status": "PendingSubmit",
        "created_at": "2023-01-01 12:00:00"
    })

    created = await repository.create(order)

    assert created is not None
    assert created.id == 123
    assert mock_session.execute.call_count == 2  # 1 fail + 1 success


@pytest.mark.asyncio
async def test_update_fields_retry_success(repository, mock_session):
    # Mock available columns
    repository._orders_columns = {"id", "status", "updated_at"}

    # Mock execute sequence:
    # 1. execute(UPDATE) -> fails
    # Retry...
    # 2. execute(UPDATE) -> success
    # 3. execute(SELECT) -> success
    success_update_result = MagicMock()
    success_select_result = MagicMock()
    success_select_result.mappings.return_value.first.return_value = {"id": 123, "status": "Filled"}

    mock_session.execute.side_effect = [
        Exception("Transient Error"),
        success_update_result,
        success_select_result
    ]

    updated = await repository.update_fields(123, {"status": OrderStatus.FILLED})

    assert updated is not None
    assert updated.id == 123
    assert updated.status == OrderStatus.FILLED
    assert mock_session.execute.call_count == 3


@pytest.mark.asyncio
async def test_new_committed_fill_wakes_ownership_without_status_events(repository, monkeypatch):
    fill = OrderFillRecord(
        order_id=101,
        adapter_id="ibkr_paper",
        adapter_execution_id="exec-opening",
        fill_time=datetime(2026, 6, 9, 2, 24, 42, tzinfo=timezone.utc),
        quantity=1.0,
        price=29480.25,
    )
    stored = {
        "id": 9, "order_id": fill.order_id, "adapter_id": fill.adapter_id,
        "adapter_execution_id": fill.adapter_execution_id, "fill_time": fill.fill_time,
        "quantity": fill.quantity, "price": fill.price,
    }
    repository.daily_metrics_cache = Mock()
    monkeypatch.setattr(repository, "_get_fill_table_columns",
                        AsyncMock(return_value=set(OrderFillRecord._COLUMN_MAP.values())))
    duplicate = Exception("Duplicate entry for key adapter_execution_id")
    execute = AsyncMock(side_effect=[None, duplicate, RuntimeError("write failed")])
    monkeypatch.setattr(repository, "execute", execute)
    monkeypatch.setattr(repository, "fetch_one", AsyncMock(return_value=stored))

    assert (await repository.insert_fill(fill))[1] is True
    assert (await repository.insert_fill(fill))[1] is False
    with pytest.raises(RuntimeError, match="write failed"):
        await repository.insert_fill(fill)

    repository.daily_metrics_cache.notify.assert_called_once_with(set())


@pytest.mark.asyncio
async def test_insert_fill_merges_late_commission_on_duplicate_exec_id():
    class _Repository(OrderRepository):
        def __init__(self):
            super().__init__(session_factory=lambda: None)
            self.row = {
                "id": 9,
                "order_id": 101,
                "adapter_execution_id": "exec-late-commission",
                "fill_time": "2026-06-09 02:24:42",
                "quantity": 1.0,
                "price": 29480.25,
                "commission": None,
                "realized_pnl": None,
                "currency": None,
                "commission_currency": None,
                "pnl_currency": None,
                "price_multiplier": 2.0,
                "source_hash": "old-hash",
                "created_at": "2026-06-09 02:24:43",
            }

        async def _get_fill_table_columns(self):
            return set(OrderFillRecord._COLUMN_MAP.values())

        async def execute(self, sql, params=None):
            if str(sql).startswith("INSERT"):
                raise Exception("Duplicate entry for key adapter_execution_id")
            if str(sql).startswith("UPDATE order_fills"):
                assignments = str(sql).split(" SET ", 1)[1].split(" WHERE ", 1)[0].split(", ")
                for assignment, value in zip(assignments, params or []):
                    self.row[assignment.split(" = ", 1)[0]] = value
            return None

        async def fetch_one(self, sql, params=None):
            if "source_hash" in str(sql):
                return None
            return dict(self.row)

    repository = _Repository()
    repository.daily_metrics_cache = Mock()
    fill = OrderFillRecord(
        adapter_id="ibkr_paper",
        order_id=101,
        adapter_execution_id="exec-late-commission",
        fill_time=datetime(2026, 6, 9, 2, 24, 42, tzinfo=timezone.utc),
        quantity=1.0,
        price=29480.25,
        commission=0.62,
        realized_pnl=1.25,
        currency="USD",
        commission_currency="USD",
        price_multiplier=2.0,
        source_hash=None,
    )

    stored, inserted = await repository.insert_fill(fill)

    assert inserted is False
    assert stored.commission == 0.62
    assert stored.realized_pnl == 1.25
    assert stored.currency == "USD"
    repository.daily_metrics_cache.notify.assert_called_once_with(set())


@pytest.mark.asyncio
async def test_aggregate_fill_metrics_does_not_apply_price_multiplier_to_realized_pnl():
    class _Repository(OrderRepository):
        def __init__(self):
            super().__init__(session_factory=lambda: None)

        async def fetch_all(self, sql, params=None):
            return [
                {
                    "id": 1,
                    "order_id": 101,
                    "adapter_execution_id": "exec-mnq-close",
                    "fill_time": "2026-06-09 14:15:00",
                    "quantity": 1.0,
                    "price": 29240.0,
                    "commission": 0.62,
                    "realized_pnl": 83.75,
                    "currency": "USD",
                    "commission_currency": "USD",
                    "pnl_currency": "USD",
                    "price_multiplier": 2.0,
                    "source_hash": "hash-mnq-close",
                    "created_at": "2026-06-09 14:15:01",
                }
            ]

    metrics = await _Repository().aggregate_fill_metrics(101)

    assert metrics is not None
    assert metrics["commission"] == 0.62
    assert metrics["realized_pnl"] == 83.75


@pytest.mark.asyncio
async def test_aggregate_fill_metrics_ignores_zero_trade_metric_placeholders():
    class _Repository(OrderRepository):
        def __init__(self):
            super().__init__(session_factory=lambda: None)

        async def fetch_all(self, sql, params=None):
            return [
                {
                    "id": 1,
                    "order_id": 101,
                    "adapter_execution_id": "exec-zero-commission",
                    "fill_time": "2026-06-22 13:05:08",
                    "quantity": 1.0,
                    "price": 30854.75,
                    "commission": 0.0,
                    "realized_pnl": 0.0,
                    "currency": None,
                    "commission_currency": None,
                    "pnl_currency": None,
                    "price_multiplier": None,
                    "source_hash": "hash-zero-commission",
                    "created_at": "2026-06-22 13:05:09",
                }
            ]

    metrics = await _Repository().aggregate_fill_metrics(101)

    assert metrics is not None
    assert metrics["commission"] is None
    assert metrics["costs_total"] is None
    assert metrics["realized_pnl"] is None


@pytest.mark.asyncio
async def test_aggregate_fill_metrics_keeps_authoritative_zero_commission():
    class _Repository(OrderRepository):
        def __init__(self):
            super().__init__(session_factory=lambda: None)

        async def fetch_all(self, sql, params=None):
            return [
                {
                    "id": 2,
                    "order_id": 102,
                    "adapter_id": "alpaca_paper",
                    "adapter_execution_id": "alpaca-exec-zero",
                    "adapter_metadata": {
                        "schemaVersion": 1,
                        "native": {"event": "fill"},
                        "diagnostics": {},
                        "extensions": {
                            "accounting": {
                                "commission": {"authoritativeZero": True}
                            }
                        },
                    },
                    "fill_time": "2026-07-15 14:31:00",
                    "quantity": 1.0,
                    "price": 210.5,
                    "commission": 0.0,
                    "realized_pnl": None,
                    "currency": "USD",
                    "commission_currency": "USD",
                    "pnl_currency": None,
                    "price_multiplier": 1.0,
                    "source_hash": "hash-alpaca-zero-commission",
                    "created_at": "2026-07-15 14:31:01",
                }
            ]

    metrics = await _Repository().aggregate_fill_metrics(102)

    assert metrics is not None
    assert metrics["commission"] == 0.0
    assert metrics["costs_total"] == 0.0
    assert metrics["commission_authoritative_zero"] is True


@pytest.mark.asyncio
async def test_aggregate_fill_metrics_deduplicates_alpaca_composite_activity_id():
    class _Repository(OrderRepository):
        def __init__(self):
            super().__init__(session_factory=lambda: None)

        async def fetch_all(self, sql, params=None):
            base = {
                "order_id": 103,
                "adapter_id": "alpaca_paper",
                "fill_time": "2026-07-15 16:22:04",
                "quantity": 1.0,
                "price": 327.66,
                "realized_pnl": None,
                "currency": "USD",
                "commission_currency": "USD",
                "pnl_currency": None,
                "price_multiplier": 1.0,
                "created_at": "2026-07-15 16:22:05",
            }
            return [
                {
                    **base,
                    "id": 3,
                    "adapter_execution_id": "execution-uuid",
                    "adapter_metadata": {
                        "schemaVersion": 1,
                        "native": {"event": "fill"},
                        "diagnostics": {},
                        "extensions": {},
                    },
                    "commission": None,
                    "source_hash": "live-hash",
                },
                {
                    **base,
                    "id": 4,
                    "adapter_execution_id": "20260715122204835::execution-uuid",
                    "adapter_metadata": {
                        "schemaVersion": 1,
                        "native": {"event": "fill"},
                        "diagnostics": {},
                        "extensions": {
                            "accounting": {
                                "commission": {"authoritativeZero": True}
                            }
                        },
                    },
                    "commission": 0.0,
                    "source_hash": "activity-hash",
                },
            ]

    metrics = await _Repository().aggregate_fill_metrics(103)

    assert metrics is not None
    assert metrics["filled_quantity"] == 1.0
    assert metrics["avg_price"] == 327.66
    assert metrics["commission"] == 0.0
