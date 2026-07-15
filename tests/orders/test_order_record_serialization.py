import json

from src.orders.models import OrderRecord


def test_order_record_serializes_pricing_trace_for_insert() -> None:
    record = OrderRecord(
        adapter_id="ibkr_paper",
        symbol="MNQ",
        pricing_trace_json={
            "planId": "plan-1",
            "actions": [{"type": "SUBMIT_ORDER", "limitPrice": 27123.25}],
        },
    )

    columns, values = record.to_insert_columns()
    value_by_column = dict(zip(columns, values))

    assert isinstance(value_by_column["pricing_trace_json"], str)
    assert json.loads(value_by_column["pricing_trace_json"]) == {
        "planId": "plan-1",
        "actions": [{"type": "SUBMIT_ORDER", "limitPrice": 27123.25}],
    }


def test_order_record_loads_pricing_trace_from_row() -> None:
    record = OrderRecord.from_row(
        {
            "symbol": "MNQ",
            "status": "Submitted",
            "pricing_trace_json": '{"planId": "plan-1"}',
        }
    )

    assert record.pricing_trace_json == {"planId": "plan-1"}
