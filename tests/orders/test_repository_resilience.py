import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from src.orders.repository import OrderRepository
from src.orders.models import OrderRecord, OrderStatus, OrderSide, OrderType
from src.database.settings import RetryPolicy

@pytest.fixture
def mock_session():
    session = AsyncMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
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
async def test_create_retry_success(repository, mock_session):
    # Mock available columns
    repository._orders_columns = {"id", "symbol", "status", "created_at", "updated_at", "side", "quantity", "order_type", "is_deleted"}

    # Setup
    order = OrderRecord(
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
