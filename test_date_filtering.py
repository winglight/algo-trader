#!/usr/bin/env python3
"""
Test script to verify that the date filtering functionality works correctly
for the strategy orders endpoint.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from src.database.engine import create_async_engine, create_session_factory
from src.database.settings import DatabaseSettings
from src.strategy.metrics import StrategyPerformanceService
from src.strategy.performance_repository import StrategyPerformanceRepository

from tests.orders.schema import orders_schema_sql

# Set up logging
logging.basicConfig(level=logging.INFO)


async def test_list_orders_date_filtering():
    """Test that list_orders correctly filters by start_date and end_date parameters."""
    
    # Setup test data
    settings = DatabaseSettings(dsn="sqlite+memory://")
    engine = create_async_engine(settings)
    session_factory = create_session_factory(engine)

    async with engine.begin() as session:
        await session.execute(orders_schema_sql())

    repository = StrategyPerformanceRepository(session_factory)
    
    # Create a simple in-memory store for testing
    class TestMetricsStore:
        def __init__(self):
            self.storage = {}
            self.order_pages = {}
        
        async def get_period_snapshot(self, strategy_id, period):
            return None  # Always return None to force database query
        
        async def set_period_snapshot(self, strategy_id, period, snapshot):
            self.storage[f"{strategy_id}:{period}"] = snapshot
        
        async def get_order_page(self, strategy_id, period, page, page_size):
            return None  # Always return None to force database query
        
        async def set_order_page(self, strategy_id, period, page, page_size, orders_data):
            key = f"{strategy_id}:{period}:{page}:{page_size}"
            self.order_pages[key] = orders_data
        
        async def get_realtime_metrics(self, strategy_id):
            return None
        
        async def set_realtime_metrics(self, strategy_id, metrics):
            pass
        
        async def get_runtime_snapshot(self, strategy_id):
            return None
        
        async def set_runtime_snapshot(self, strategy_id, snapshot):
            pass
    
    store = TestMetricsStore()
    service = StrategyPerformanceService(store, repository)
    strategy_id = 999
    strategy_name = "test_strategy"
    
    # Create test orders across different dates
    base_date = datetime(2024, 5, 15, 12, 0, 0, tzinfo=timezone.utc)
    test_orders = [
        (base_date - timedelta(days=5), 1, 100.0, 10.0),   # May 10
        (base_date - timedelta(days=3), 1, 105.0, 15.0),    # May 12
        (base_date - timedelta(days=1), 1, 110.0, 20.0),    # May 14
        (base_date + timedelta(days=1), -1, 115.0, 25.0),  # May 16
        (base_date + timedelta(days=3), -1, 120.0, 30.0),   # May 18
    ]
    
    # Insert test orders
    for executed_at, quantity, price, pnl in test_orders:
        await _insert_order(
            session_factory,
            executed_at=executed_at,
            quantity=quantity,
            price=price,
            pnl=pnl,
            strategy_id=strategy_id,
            strategy_name=strategy_name,
        )
    
    try:
        # Debug: Check if orders were actually inserted
        from src.orders.repository import OrderRepository
        from src.orders.models import OrderQuery
        order_repo = OrderRepository(session_factory)
        query = OrderQuery()
        all_db_orders = await order_repo.list(query)
        print(f"Orders in database: {len(all_db_orders)}")
        print(f"Strategy ID: {strategy_id}")
        
        # Check if any orders have this strategy_id
        print(f"First order strategy: {getattr(all_db_orders[0], 'strategy', 'No strategy attribute')}")
        print(f"First order status: {getattr(all_db_orders[0], 'status', 'No status attribute')}")
        print(f"First order status repr: {repr(getattr(all_db_orders[0], 'status', 'No status attribute'))}")
        print(f"First order status value: {getattr(all_db_orders[0], 'status', 'No status attribute').value}")
        print(f"First order status type: {type(getattr(all_db_orders[0], 'status', 'No status attribute'))}")
        matching_orders = [order for order in all_db_orders if str(getattr(order, 'strategy', None)) == str(strategy_id)]
        print(f"Orders with strategy_id {strategy_id}: {len(matching_orders)}")
        filled_orders = [order for order in all_db_orders if str(getattr(order, 'strategy', None)) == str(strategy_id) and str(getattr(order, 'status', None)) == 'OrderStatus.FILLED']
        print(f"Filled orders with strategy_id {strategy_id}: {len(filled_orders)}")
        
        # Let's also check the raw database values
        async with session_factory() as session:
            result = await session.execute("SELECT id, status, strategy FROM orders LIMIT 1")
            row = result.fetchone()
            if row:
                print(f"Raw database - ID: {row[0]}, Status: {row[1]}, Strategy: {row[2]}")
                print(f"Raw status type: {type(row[1])}")
                
        # Check if the status filtering is working by testing the comparison
        from src.orders.models import OrderStatus
        test_status = OrderStatus.FILLED
        print(f"OrderStatus.FILLED: {test_status}")
        print(f"OrderStatus.FILLED.value: {test_status.value}")
        print(f"Comparison: {test_status.value == 'Filled'}")
        
        # Test 1: Get all orders (no date filter)
        print("Testing with no date filter...")
        all_orders = await service.list_orders(strategy_id, "day", page=1, page_size=10)
        print(f"All orders count: {all_orders['total']}")
        
        # Test 1b: Get all orders with explicit None dates
        print("Testing with explicit None dates...")
        all_orders_none = await service.list_orders(strategy_id, "day", page=1, page_size=10, start_date=None, end_date=None)
        print(f"All orders (None dates) count: {all_orders_none['total']}")
        
        # Test 2: Filter by start_date only (May 14 onwards)
        start_date = base_date - timedelta(days=1)  # May 14
        recent_orders = await service.list_orders(
            strategy_id, "day", page=1, page_size=10, start_date=start_date
        )
        print(f"Recent orders count (from May 14): {recent_orders['total']}")
        # Should be 3: May 14, 15, 16 (but we only have 13,14,15, so 2 orders)
        assert recent_orders['total'] == 3, f"Expected 3 orders, got {recent_orders['total']}"
        
        # Test 3: Filter by end_date only (up to May 14)
        end_date = base_date - timedelta(days=1)  # May 14
        old_orders = await service.list_orders(
            strategy_id, "day", page=1, page_size=10, end_date=end_date
        )
        print(f"Old orders count (up to May 14): {old_orders['total']}")
        # Should be 3: May 10, 12, 13 (orders before May 14)
        assert old_orders['total'] == 3, f"Expected 3 orders, got {old_orders['total']}"
        
        # Test 4: Filter by both start_date and end_date (May 12 to May 16)
        start_date = base_date - timedelta(days=3)  # May 12
        end_date = base_date + timedelta(days=1)   # May 16
        range_orders = await service.list_orders(
            strategy_id, "day", page=1, page_size=10, 
            start_date=start_date, end_date=end_date
        )
        print(f"Range orders count (May 12-16): {range_orders['total']}")
        # Should be all 3 orders
        assert range_orders['total'] == 3, f"Expected 3 orders, got {range_orders['total']}"
        
        # Test 5: Filter with no matching orders
        start_date = base_date + timedelta(days=10)  # May 25
        end_date = base_date + timedelta(days=15)    # May 30
        empty_orders = await service.list_orders(
            strategy_id, "day", page=1, page_size=10,
            start_date=start_date, end_date=end_date
        )
        print(f"Empty orders count (May 25-30): {empty_orders['total']}")
        assert empty_orders['total'] == 0, f"Expected 0 orders, got {empty_orders['total']}"
        
        print("✅ All date filtering tests passed!")
        
    finally:
        await engine.dispose()


async def _insert_order(session_factory, **kwargs):
    """Helper function to insert a test order."""
    from datetime import datetime
    import json
    
    executed_at = kwargs['executed_at']
    created_at = executed_at - timedelta(minutes=1)
    order_timestamp = created_at - timedelta(seconds=30)
    
    values = {
        "command_id": f"cmd-{kwargs['strategy_id']}-{int(executed_at.timestamp())}",
        "symbol": "ESM4",
        "action": "BUY" if kwargs['quantity'] > 0 else "SELL",
        "side": "BUY" if kwargs['quantity'] > 0 else "SELL",
        "quantity": abs(kwargs['quantity']),
        "status": "Filled",
        "created_at": created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "order_timestamp": order_timestamp.strftime("%Y-%m-%d %H:%M:%S"),
        "executed_at": executed_at.strftime("%Y-%m-%d %H:%M:%S"),
        "fill_price": kwargs['price'],
        "filled_quantity": abs(kwargs['quantity']),
        "remaining_quantity": 0.0,
        "order_source": "strategy",
        "strategy": str(kwargs['strategy_id']),
        "strategy_name": kwargs['strategy_name'],
        "commission": kwargs.get('commission', 0.0),
        "pnl": kwargs['pnl'],
        "realized_pnl": kwargs['pnl'],
        "unrealized_pnl": 0.0,
        "raw_payload": json.dumps({
            "command_id": f"cmd-{kwargs['strategy_id']}-{int(executed_at.timestamp())}",
            "strategy": kwargs['strategy_name'],
            "invoker": "strategy_engine",
        }),
        "invoker": "strategy_engine",
        "invoker_type": "strategy",
        "invoker_status": "filled",
        "invoker_price": kwargs['price'],
        "source": "strategy_service",
    }
    
    columns = ", ".join(values.keys())
    placeholders = ", ".join([f":{key}" for key in values])
    
    async with session_factory() as session:
        await session.execute(
            f"INSERT INTO orders ({columns}) VALUES ({placeholders})",
            values,
        )
        await session.commit()


if __name__ == "__main__":
    asyncio.run(test_list_orders_date_filtering())