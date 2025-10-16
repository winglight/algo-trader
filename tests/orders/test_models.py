from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.orders.models import OrderRecord, OrderStatus


def test_to_insert_columns_formats_aware_datetime_as_naive_string():
    aware_dt = datetime(2024, 5, 1, 8, 30, 15, tzinfo=timezone(timedelta(hours=-4)))
    record = OrderRecord(
        symbol="AAPL",
        status=OrderStatus.SUBMITTED,
        executed_at=aware_dt,
    )

    columns, values = record.to_insert_columns()

    assert "executed_at" in columns
    executed_at_index = columns.index("executed_at")
    assert values[executed_at_index] == "2024-05-01 12:30:15"

    assert "is_deleted" in columns
    assert values[columns.index("is_deleted")] == 0
