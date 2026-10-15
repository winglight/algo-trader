from algo_trader_broker_adapter_ibkr_paper.orders import FutureOrderRequest


def test_future_order_request_normalizes_local_contract_symbol_to_root():
    request = FutureOrderRequest(
        symbol="MESH6",
        side="SELL",
        quantity=1,
        order_type="MKT",
    )
    contract, _ = request.build()
    assert getattr(contract, "symbol", None) == "MES"
    assert getattr(contract, "localSymbol", None) == "MESH6"
    assert getattr(contract, "lastTradeDateOrContractMonth", "")


def test_future_order_request_keeps_explicit_root_and_local_symbol():
    request = FutureOrderRequest(
        symbol="MES",
        local_symbol="MESH6",
        side="SELL",
        quantity=1,
        order_type="MKT",
    )
    contract, _ = request.build()
    assert getattr(contract, "symbol", None) == "MES"
    assert getattr(contract, "localSymbol", None) == "MESH6"


def test_index_future_keeps_explicit_contract_identifiers():
    request = FutureOrderRequest(
        symbol="MNQ",
        local_symbol="MNQH6",
        last_trade_date="202603",
        side="SELL",
        quantity=1,
        order_type="MKT",
    )
    contract, _ = request.build()
    assert getattr(contract, "symbol", None) == "MNQ"
    assert str(getattr(contract, "lastTradeDateOrContractMonth", ""))[:6] == "202603"
    assert getattr(contract, "localSymbol", None) == "MNQH6"


def test_index_future_close_request_uses_position_contract_id_and_local_symbol():
    request = FutureOrderRequest(
        symbol="MNQ",
        local_symbol="MNQM6",
        contract_id=770561201,
        side="SELL",
        quantity=2,
        order_type="MKT",
    )
    contract, order = request.build()
    assert getattr(contract, "symbol", None) == "MNQ"
    assert getattr(contract, "conId", None) == 770561201
    assert getattr(contract, "localSymbol", None) == "MNQM6"
    assert getattr(contract, "lastTradeDateOrContractMonth", None) == "202606"
    assert getattr(order, "action", None) == "SELL"
    assert getattr(order, "totalQuantity", None) == 2


def test_future_stop_order_uses_stop_price_and_existing_order_id():
    request = FutureOrderRequest(
        symbol="MNQ",
        side="SELL",
        quantity=1,
        order_type="STP",
        stop_price=20450.25,
        order_id=12345,
    )

    _contract, order = request.build()

    assert getattr(order, "orderType", None) == "STP"
    assert getattr(order, "auxPrice", None) == 20450.25
    assert getattr(order, "orderId", None) == 12345


def test_future_limit_order_rounds_index_price_to_min_tick():
    request = FutureOrderRequest(
        symbol="MNQ",
        side="BUY",
        quantity=1,
        order_type="LMT",
        limit_price=29371.582857142857,
    )

    _contract, order = request.build()

    assert getattr(order, "orderType", None) == "LMT"
    assert getattr(order, "lmtPrice", None) == 29371.5


def test_future_stop_order_rounds_index_price_to_min_tick():
    request = FutureOrderRequest(
        symbol="MNQ",
        side="BUY",
        quantity=1,
        order_type="STP",
        stop_price=29488.788214285712,
    )

    _contract, order = request.build()

    assert getattr(order, "orderType", None) == "STP"
    assert getattr(order, "auxPrice", None) == 29488.75
