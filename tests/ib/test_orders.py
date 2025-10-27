from datetime import date

import pytest

from src.ib.orders import FutureOrderRequest, StockOrderRequest, _nearest_future_expiry


def test_nearest_future_expiry_returns_current_quarter_before_expiry():
    expiry = _nearest_future_expiry("ES", today=date(2024, 6, 10))
    assert expiry == "20240621"


def test_nearest_future_expiry_rolls_to_next_year_after_december():
    expiry = _nearest_future_expiry("MNQ", today=date(2024, 12, 21))
    assert expiry == "20250321"


def test_future_order_request_infers_last_trade_date(monkeypatch):
    monkeypatch.setattr(
        "src.ib.orders._nearest_future_expiry",
        lambda symbol, today=None: "20240621",
    )
    request = FutureOrderRequest(
        symbol="ES",
        side="BUY",
        quantity=1,
        order_type="MKT",
    )
    contract, order = request.build()

    assert contract.lastTradeDateOrContractMonth == "20240621"
    assert order.orderType == "MKT"


def test_future_order_request_prefers_explicit_last_trade_date(monkeypatch):
    call_count = 0

    def fake_expiry(symbol, today=None):
        nonlocal call_count
        call_count += 1
        return "20240621"

    monkeypatch.setattr("src.ib.orders._nearest_future_expiry", fake_expiry)

    request = FutureOrderRequest(
        symbol="ES",
        side="BUY",
        quantity=1,
        order_type="MKT",
        last_trade_date="202412",
    )
    contract, _ = request.build()

    assert contract.lastTradeDateOrContractMonth == "202412"
    assert call_count == 0


def test_future_order_request_requires_limit_price_for_limit_orders(monkeypatch):
    monkeypatch.setattr(
        "src.ib.orders._nearest_future_expiry",
        lambda symbol, today=None: "20240621",
    )

    request = FutureOrderRequest(
        symbol="ES",
        side="BUY",
        quantity=1,
        order_type="LMT",
    )

    with pytest.raises(ValueError, match="Limit price must be provided"):
        request.build()


def test_future_order_request_normalises_exchange_for_expiry_suffix(monkeypatch):
    monkeypatch.setattr(
        "src.ib.orders._nearest_future_expiry",
        lambda symbol, today=None: "20240621",
    )

    request = FutureOrderRequest(
        symbol="ESZ4",
        side="BUY",
        quantity=1,
        order_type="MKT",
        exchange="GLOBEX",
    )

    contract, _ = request.build()

    assert contract.exchange == "CME"


def test_stock_order_request_sets_primary_exchange() -> None:
    request = StockOrderRequest(
        symbol="AAPL",
        side="BUY",
        quantity=10,
        order_type="MKT",
        exchange="smart",
        primary_exchange="nasdaq",
    )

    contract, order = request.build()

    assert contract.exchange == "SMART"
    assert contract.primaryExchange == "NASDAQ"
    assert order.orderType == "MKT"
