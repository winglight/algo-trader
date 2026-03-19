from src.risk_service.state import PositionState, PriceState
from src.risk_service.subscribers import _price_matches_position


def test_price_matches_position_by_contract_id():
    position = PositionState(
        symbol="M2K",
        quantity=1.0,
        avg_cost=2507.5,
        contract_id=750150189,
        local_symbol="M2KM6",
    )
    matching = PriceState(symbol="M2K", contract_id=750150189, local_symbol="M2KM6")
    stale = PriceState(symbol="M2K", contract_id=750150181, local_symbol="M2KH6")
    assert _price_matches_position(matching, position) is True
    assert _price_matches_position(stale, position) is False


def test_price_without_identifiers_does_not_match_identified_position():
    position = PositionState(
        symbol="MNQ",
        quantity=1.0,
        avg_cost=24691.0,
        contract_id=770561201,
        local_symbol="MNQM6",
    )
    unidentified = PriceState(symbol="MNQ")
    assert _price_matches_position(unidentified, position) is False
