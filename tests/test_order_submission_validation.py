import pytest

from ati_shared_sdk.common.order_submission_validation import normalize_order_submission_payload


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


def test_option_order_requires_explicit_contract_identifier():
    with pytest.raises(ValueError, match="OPT order must provide local_symbol"):
        normalize_order_submission_payload(
            {
                "symbol": "SPY",
                "side": "BUY",
                "quantity": 1,
                "order_type": "MKT",
                "sec_type": "OPT",
            }
        )


def test_option_order_normalizes_explicit_contract_fields():
    payload = normalize_order_submission_payload(
        {
            "symbol": "spy",
            "underlying_symbol": "spy",
            "side": "buy",
            "quantity": 1,
            "order_type": "lmt",
            "limit_price": 1.25,
            "sec_type": "opt",
            "last_trade_date": "20260424",
            "strike": "520",
            "right": "call",
            "local_symbol": "SPY   260424C00520000",
        }
    )

    assert payload["symbol"] == "SPY"
    assert payload["sec_type"] == "OPT"
    assert payload["underlying_symbol"] == "SPY"
    assert payload["last_trade_date"] == "20260424"
    assert payload["strike"] == 520.0
    assert payload["right"] == "C"
    assert payload["local_symbol"] == "SPY   260424C00520000"
