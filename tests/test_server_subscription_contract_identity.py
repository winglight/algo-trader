"""WebSocket creation, reattachment and lease refresh preserve native identity."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.server.market_data import (
    MarketDataServiceClient, MarketDataSubscriptionConfig, MarketDataSubscriptionResponse,
    MarketDataSymbolState,
)
from src.server.market_subscriptions import MarketSubscriptionCoordinator


IDENTITY = {
    "symbol": "VIX", "secType": "FUT", "exchange": "CFE", "currency": "USD",
    "localSymbol": "VXX6", "conId": 857096518, "tradingClass": "VX",
    "lastTradeDateOrContractMonth": "20261118", "multiplier": "1000",
}


class Client:
    def __init__(self, state_only):
        self.starts = []
        self.state = MarketDataSymbolState(symbol="VIX", sec_type="FUT", exchange="CFE",
            currency="USD", local_symbol="VXX6", contract_id=857096518,
            tradingClass="VX", lastTradeDateOrContractMonth="20261118", multiplier="1000")
        self.template = MarketDataSubscriptionConfig(symbol="VX", sec_type="FUT",
            exchange="CFE", local_symbol="VXX6", symbol_state=self.state,
            metadata={} if state_only else {"contractIdentity": deepcopy(IDENTITY)})

    async def list_subscriptions(self):
        return [self.template]

    async def start_subscription(self, request):
        self.starts.append(request.model_copy(deep=True))
        return MarketDataSubscriptionResponse(status="attached", subscription_id="VX",
            symbol="VX", symbol_state=self.state, enable_ticker=True,
            ticker_subscribers=[{"owner_id": owner, "source": owner}
                                for owner in dict.fromkeys(item.owner_id for item in self.starts)])


@pytest.mark.asyncio
@pytest.mark.parametrize("state_only", [True, False])
async def test_websocket_creation_reattachment_and_lease_keep_complete_native_identity(state_only):
    client = Client(state_only)
    coordinator = MarketSubscriptionCoordinator(client)
    await coordinator.subscribe("one", symbol="VX", timeframe=None, topics=["market.ticker"])
    await coordinator.subscribe("two", symbol="VX", timeframe=None, topics=["market.ticker"])
    await coordinator.refresh_client_lease("two")
    assert len(client.starts) == 3
    for request in client.starts:
        assert request.symbol == "VX"
        assert request.sec_type == "FUT"
        assert request.exchange == "CFE"
        assert request.local_symbol == "VXX6"
        contract = request.contract
        assert contract is not None
        assert contract["symbol"] == "VIX"
        assert contract["exchange"] == "CFE"
        assert contract.get("conId", contract.get("contract_id")) == 857096518
        assert contract["tradingClass"] == "VX"
        assert contract["lastTradeDateOrContractMonth"] == "20261118"


@pytest.mark.parametrize("nested", [False, True])
def test_native_status_response_preserves_symbol_metadata(nested):
    response = dict(status="attached", subscription_id="VX", symbol="VX", sec_type="FUT",
                    exchange="CFE", symbol_metadata=deepcopy(IDENTITY))
    if nested:
        response = {"subscription": response}
    client = object.__new__(MarketDataServiceClient)
    normalized = client._normalize_subscription_response(response, request={"symbol": "VX"})
    state = MarketDataSubscriptionResponse.model_validate(normalized).symbol_state
    assert state.symbol == "VIX"
    assert state.exchange == "CFE"
    assert state.conId == 857096518
    assert state.tradingClass == "VX"
    assert state.lastTradeDateOrContractMonth == "20261118"


@pytest.mark.asyncio
async def test_legacy_template_coordinates_survive_without_symbol_state():
    client = Client(state_only=True)
    client.template.symbol_state = None
    coordinator = MarketSubscriptionCoordinator(client)
    await coordinator.subscribe("one", symbol="VX", timeframe=None, topics=["market.ticker"])
    request = client.starts[0]
    assert request.sec_type == "FUT"
    assert request.exchange == "CFE"
    assert request.local_symbol == "VXX6"


@pytest.mark.asyncio
async def test_current_symbol_state_wins_over_conflicting_saved_identity():
    client = Client(state_only=False)
    client.template.metadata["contractIdentity"] = dict(IDENTITY, exchange="CME", conId=123,
        localSymbol="VXQ6", lastTradeDateOrContractMonth="20260819")
    coordinator = MarketSubscriptionCoordinator(client)
    await coordinator.subscribe("one", symbol="VX", timeframe=None, topics=["market.ticker"])
    contract = client.starts[0].contract
    assert contract["exchange"] == "CFE"
    assert contract["contract_id"] == 857096518
    assert "conId" not in contract  # do not retain a conflicting native alias
    assert contract["local_symbol"] == "VXX6"
    assert contract["lastTradeDateOrContractMonth"] == "20261118"


@pytest.mark.asyncio
async def test_index_root_template_stays_symbol_discovery_through_reattach_and_refresh():
    from src.market_data.config import MarketDataServiceSettings
    from src.market_data.routes.subscription import SubscriptionRequest, _build_stream_config
    from src.market_data.service import MarketDataService

    stale = dict(symbol="MNQ", secType="FUT", exchange="CME", currency="USD",
                 localSymbol="MNQM6", conId=750150193, lastTradeDateOrContractMonth="20260619")
    state = MarketDataSymbolState(symbol="MNQ", sec_type="FUT", exchange="CME",
                                 local_symbol="MNQM6", **{k: v for k, v in stale.items()
                                                        if k not in {"symbol", "exchange"}})
    template = MarketDataSubscriptionConfig(symbol="MNQ", sec_type="FUT", exchange="CME",
        local_symbol="MNQM6", symbol_state=state, metadata={"contractIdentity": stale})
    client = SimpleNamespace(
        list_subscriptions=AsyncMock(return_value=[template]),
        start_subscription=AsyncMock(return_value=MarketDataSubscriptionResponse(
            status="attached", subscription_id="MNQ", symbol="MNQ", symbol_state=state,
            enable_ticker=True)),
    )
    coordinator = MarketSubscriptionCoordinator(client)
    await coordinator.subscribe("one", symbol="MNQ", timeframe=None, topics=["market.ticker"])
    await coordinator.subscribe("two", symbol="MNQ", timeframe=None, topics=["market.ticker"])
    await coordinator.refresh_client_lease("two")
    assert client.start_subscription.await_count == 3

    current = dict(stale, localSymbol="MNQZ6", conId=880001234, lastTradeDateOrContractMonth="20261218")
    service = MarketDataService(MarketDataServiceSettings())
    qualifier = AsyncMock(return_value=current)
    service._ib_client = SimpleNamespace(qualify_contract=qualifier)
    service._broker_manifest_cache = {"adapter_id": "ibkr_paper"}
    for call in client.start_subscription.call_args_list:
        request = call.args[0]
        assert request.local_symbol is None
        payload = SubscriptionRequest.model_validate(request.to_payload())
        config = _build_stream_config("ticker", symbol=payload.symbol, sec_type=payload.sec_type,
            exchange=payload.exchange, payload=payload, metadata=payload.metadata)
        await service._prepare_adapter_qualified_contract(config)
        assert dict(qualifier.call_args.args[0]) == {"symbol": "MNQ"}
        assert config.contract.localSymbol == "MNQZ6"

