from src.ib.orders import FutureOrderRequest


def test_future_order_request_normalizes_local_contract_symbol_to_root():
    request = FutureOrderRequest(
        symbol="MESH6",
        side="SELL",
        quantity=1,
        order_type="MKT",
    )
    contract, _ = request.build()
    assert getattr(contract, "symbol", None) == "MES"
    assert getattr(contract, "localSymbol", None) != "MESH6"
    assert str(getattr(contract, "localSymbol", "")).startswith("MES")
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
    assert getattr(contract, "localSymbol", None) != "MESH6"
    assert str(getattr(contract, "localSymbol", "")).startswith("MES")


def test_index_future_ignores_stale_explicit_contract_identifiers():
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
    assert str(getattr(contract, "lastTradeDateOrContractMonth", ""))[:6] != "202603"
    assert getattr(contract, "localSymbol", None) != "MNQH6"
