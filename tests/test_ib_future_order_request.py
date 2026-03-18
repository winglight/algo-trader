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
