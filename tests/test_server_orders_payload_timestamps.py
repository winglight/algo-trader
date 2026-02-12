from src.server.orders import OrderRecordPayload


def test_order_payload_normalizes_executed_at_like_other_timestamps() -> None:
    payload = {
        "id": 1,
        "symbol": "MNQ",
        "status": "Filled",
        "created_at": "2026-02-12 00:27:32",
        "updated_at": "2026-02-12 04:14:49",
        "executed_at": "2026-02-12 00:27:33",
    }

    record = OrderRecordPayload.model_validate(payload)
    serialised = record.model_dump(mode="json")

    assert serialised["created_at"] == "2026-02-12T00:27:32"
    assert serialised["updated_at"] == "2026-02-12T04:14:49"
    assert serialised["executed_at"] == "2026-02-12T00:27:33"
