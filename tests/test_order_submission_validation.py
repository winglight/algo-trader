import pytest

from src.common.order_submission_validation import normalize_order_submission_payload


def test_normalize_future_contract_symbol_to_root():
    payload = normalize_order_submission_payload(
        {
            "symbol": "mesh6",
            "side": "sell",
            "quantity": 2,
            "order_type": "mkt",
            "sec_type": "fut",
        }
    )
    assert payload["symbol"] == "MES"
    assert payload["local_symbol"] == "MESH6"
    assert payload["sec_type"] == "FUT"


def test_limit_order_requires_limit_price():
    with pytest.raises(ValueError, match="limit_price is required"):
        normalize_order_submission_payload(
            {
                "symbol": "MES",
                "side": "SELL",
                "quantity": 1,
                "order_type": "LMT",
                "sec_type": "FUT",
                "local_symbol": "MESH6",
            }
        )


def test_stop_order_requires_stop_price():
    with pytest.raises(ValueError, match="stop_price is required"):
        normalize_order_submission_payload(
            {
                "symbol": "AAPL",
                "side": "BUY",
                "quantity": 1,
                "order_type": "STP",
            }
        )


def test_index_future_order_allows_rollover_based_contract_resolution():
    payload = normalize_order_submission_payload(
        {
            "symbol": "MES",
            "side": "BUY",
            "quantity": 1,
            "order_type": "MKT",
            "sec_type": "FUT",
        }
    )
    assert payload["symbol"] == "MES"
    assert payload["local_symbol"] is None


def test_non_index_future_order_requires_explicit_contract_identifier():
    with pytest.raises(ValueError, match="FUT order must provide local_symbol or last_trade_date"):
        normalize_order_submission_payload(
            {
                "symbol": "CL",
                "side": "BUY",
                "quantity": 1,
                "order_type": "MKT",
                "sec_type": "FUT",
            }
        )
