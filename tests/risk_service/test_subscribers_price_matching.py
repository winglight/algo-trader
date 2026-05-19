from datetime import datetime, timedelta, timezone

from src.risk_service.config import RiskServiceSettings
from src.risk_service.service import RiskService
from src.risk_service.state import PositionState, PriceState, RiskStateStore
from src.risk_service.subscribers import RiskDataMonitor, _price_matches_position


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


def test_risk_monitor_uses_fresh_ticker_only_for_market_price():
    settings = RiskServiceSettings(price_ticker_stale_seconds=3.0, price_account_stale_seconds=15.0)
    store = RiskStateStore(position_epsilon=1e-6)
    service = RiskService(settings, state_store=store)
    monitor = RiskDataMonitor(settings, service, pubsub=None, state_store=store)  # type: ignore[arg-type]
    now = datetime.now(timezone.utc)

    price = PriceState(
        symbol="MNQ",
        last=29089.0,
        timestamp=now - timedelta(seconds=8),
        account_price=29187.75,
        account_timestamp=now - timedelta(seconds=1),
    )

    assert monitor._resolve_market_price(price) is None
