from types import SimpleNamespace

from src.server.orders import OrderRecordPayload
from src.server.routes.orders import (
    _build_order_from_position,
    _normalise_submission_payload,
)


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


def test_submission_payload_defaults_order_source_to_manual() -> None:
    payload = {
        "symbol": "mnq",
        "side": "buy",
        "quantity": 1,
        "order_type": "mkt",
    }
    normalized = _normalise_submission_payload(payload)
    assert normalized["order_source"] == "manual"


def test_submission_payload_maps_dashboard_source_to_manual() -> None:
    payload = {
        "symbol": "mnq",
        "side": "buy",
        "quantity": 1,
        "order_type": "mkt",
        "source": "dashboard",
    }
    normalized = _normalise_submission_payload(payload)
    assert normalized["order_source"] == "manual"


def test_build_close_position_payload_marks_reduce_only_flags() -> None:
    position = SimpleNamespace(
        symbol="MES",
        position=2.0,
        sec_type="FUT",
        account="DU123",
        currency="USD",
        exchange="CME",
    )
    payload = _build_order_from_position(
        position,
        requested_symbol="MES",
        double_quantity=False,
        source_tag="close-position",
    )
    assert payload["close_position"] is True
    assert payload["reduce_only"] is True


def test_build_close_position_payload_preserves_contract_identity() -> None:
    position = SimpleNamespace(
        symbol="MNQ",
        position=-6.0,
        sec_type="FUT",
        account="DU123",
        currency="USD",
        exchange="CME",
        contract_id=793356225,
        local_symbol="MNQU6",
        trading_class="MNQ",
    )

    payload = _build_order_from_position(
        position,
        requested_symbol="MNQ",
        double_quantity=False,
        source_tag="close-position",
    )

    assert payload["side"] == "BUY"
    assert payload["local_symbol"] == "MNQU6"
    assert payload["trading_class"] == "MNQ"
    assert payload["contract_fingerprint"] == "conid:793356225"
    assert payload["raw_payload"]["contract_id"] == 793356225
