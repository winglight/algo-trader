from algo_trader_broker_adapter_ibkr_paper.contract_builder import ContractParams, IBContractFactory


def test_index_future_local_symbol_aligns_with_contract_month():
    factory = IBContractFactory()
    result = factory.build(
        ContractParams(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            metadata={
                "local_symbol": "MNQH6",
                "lastTradeDateOrContractMonth": "20260618",
            },
        )
    )
    contract = result.contract
    assert getattr(contract, "symbol", None) == "MNQ"
    assert getattr(contract, "lastTradeDateOrContractMonth", None) == "20260618"
    assert getattr(contract, "localSymbol", None) == "MNQM6"


def test_index_future_ignores_stale_metadata_con_id_and_local_symbol():
    factory = IBContractFactory()
    result = factory.build(
        ContractParams(
            symbol="MNQ",
            sec_type="FUT",
            exchange="CME",
            currency="USD",
            metadata={
                "conId": 750150193,
                "local_symbol": "MNQH6",
                "lastTradeDateOrContractMonth": "20260618",
            },
        )
    )
    contract = result.contract
    assert int(getattr(contract, "conId", 0) or 0) == 0
    assert getattr(contract, "localSymbol", None) == "MNQM6"


def test_index_future_smart_exchange_does_not_set_primary_exchange():
    factory = IBContractFactory()
    result = factory.build(
        ContractParams(
            symbol="MNQ",
            sec_type="FUT",
            exchange="SMART",
            currency="USD",
            metadata={"lastTradeDateOrContractMonth": "202606"},
        )
    )
    contract = result.contract
    assert getattr(contract, "exchange", None) == "CME"
    assert not getattr(contract, "primaryExchange", None)
