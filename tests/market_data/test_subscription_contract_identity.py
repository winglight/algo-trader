"""BUG-670: native futures identities survive create, status and restore."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker.instrument_query import BrokerContract
from src.market_data.config import MarketDataServiceSettings, MarketDataSubscription
from src.market_data.routes.subscription import (
    SubscriptionRequest, _build_stream_config, _normalise_subscription_coordinates,
    _snapshot_to_status,
)
from src.market_data.service import ActiveSubscriptionSnapshot, MarketDataService, _SubscriptionHandle


VX_IDENTITY = {
    "symbol": "VIX", "secType": "FUT", "exchange": "CFE", "currency": "USD",
    "localSymbol": "VXX6", "conId": 857096518, "tradingClass": "VX",
    "lastTradeDateOrContractMonth": "20261118", "multiplier": "1000",
}


def test_status_does_not_overwrite_native_venue_with_generic_config_default():
    identity = deepcopy(VX_IDENTITY)
    config = MarketDataSubscription(symbol="VX", sec_type="FUT", exchange="CME",
        currency="USD", contract=identity)
    status = _snapshot_to_status(ActiveSubscriptionSnapshot(config=config))
    assert status.exchange == "CFE"
    assert status.local_symbol == "VXX6"
    assert status.symbol_metadata["exchange"] == "CFE"
    assert status.symbol_metadata["conId"] == identity["conId"]
    assert status.symbol == "VX"
    assert identity == VX_IDENTITY


def make_service(result=None):
    qualifier = AsyncMock(return_value=deepcopy(result if result is not None else VX_IDENTITY))
    service = MarketDataService(MarketDataServiceSettings())
    service._ib_client = SimpleNamespace(qualify_contract=qualifier)
    service._broker_manifest_cache = {"adapter_id": "ibkr_paper"}
    return service, qualifier


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["contract", "metadata", "owner_metadata"])
async def test_create_and_restore_send_complete_native_identity(source):
    identity = deepcopy(VX_IDENTITY)
    config = MarketDataSubscription(symbol="VX", sec_type="FUT", exchange="CME")
    if source == "contract":
        config.contract = identity
    elif source == "metadata":
        config.metadata = {"contractIdentity": identity}
    else:
        config.metadata = {"latest_price": {"subscribers": [{
            "metadata": {"contractIdentity": identity},
        }]}}
    service, qualifier = make_service()

    await service._prepare_adapter_qualified_contract(config)

    request = qualifier.call_args.args[0]
    for key, value in VX_IDENTITY.items():
        assert request[key] == value
        assert config.contract[key] == value
    assert config.symbol == config.subscription_id == "VX"
    assert config.exchange == "CFE"
    assert identity == VX_IDENTITY  # no mutation of caller-owned metadata
    assert config.metadata["contractIdentity"]["symbol"] == "VIX"


@pytest.mark.asyncio
async def test_native_object_result_retains_expiry_trading_class_and_multiplier():
    service, _ = make_service(SimpleNamespace(**VX_IDENTITY))
    config = MarketDataSubscription(symbol="VX")
    await service._prepare_adapter_qualified_contract(config)
    for key, value in VX_IDENTITY.items():
        assert config.contract[key] == value
        assert config.metadata["contractIdentity"][key] == value


@pytest.mark.asyncio
async def test_route_status_and_restore_round_trip_keeps_native_and_event_symbols_separate():
    service, qualifier = make_service()
    payload = SubscriptionRequest(symbol="VX", sec_type="FUT", exchange="CME",
        enable_ticker=True, contract=deepcopy(VX_IDENTITY), owner_id="chart", source="chart")
    symbol, sec_type, exchange = _normalise_subscription_coordinates(
        payload.symbol, payload.sec_type, payload.exchange,
        payload_metadata=payload.metadata, service=service)
    config = _build_stream_config("ticker", symbol=symbol, sec_type=sec_type,
        exchange=exchange, payload=payload, metadata=payload.metadata)
    await service._prepare_adapter_qualified_contract(config)
    # Live owner aggregation need not leave a top-level contractIdentity.
    config.metadata = {"ticker": {"subscribers": []}}
    status = _snapshot_to_status(ActiveSubscriptionSnapshot(config=config))
    assert status.symbol == status.subscription_id == "VX"
    assert status.symbol_metadata["symbol"] == "VIX"
    for key, value in VX_IDENTITY.items():
        assert status.symbol_metadata[key] == value
    restored = MarketDataSubscription(symbol=status.symbol, sec_type=status.sec_type,
        exchange=status.exchange, local_symbol=status.local_symbol,
        metadata={"contractIdentity": status.symbol_metadata})
    await service._prepare_adapter_qualified_contract(restored)
    assert qualifier.await_count == 2
    assert qualifier.call_args.args[0]["exchange"] == "CFE"
    assert qualifier.call_args.args[0]["lastTradeDateOrContractMonth"] == "20261118"
    assert restored.subscription_id == "VX"


@pytest.mark.asyncio
async def test_failed_rediscovery_does_not_replace_saved_identity_with_default_venue():
    service, qualifier = make_service()
    qualifier.side_effect = RuntimeError("temporary discovery failure")
    config = MarketDataSubscription(symbol="VX", sec_type="FUT", exchange="CME",
        metadata={"contractIdentity": deepcopy(VX_IDENTITY)})
    await service._prepare_adapter_qualified_contract(config)
    contract = service._default_contract_factory(config)
    assert contract.exchange == "CFE"
    assert contract.conId == 857096518
    assert contract.tradingClass == "VX"
    assert config.exchange == "CFE"
    assert config.local_symbol == "VXX6"
    assert not (config.metadata or {}).get("adapterQualified")


@pytest.mark.asyncio
async def test_non_vx_identity_is_never_rewritten_to_cfe():
    identity = dict(VX_IDENTITY, symbol="CL", localSymbol="CLZ6", exchange="NYMEX",
                    tradingClass="CL", conId=7654321)
    service, qualifier = make_service(identity)
    config = MarketDataSubscription(symbol="CL", sec_type="FUT", contract=identity)
    await service._prepare_adapter_qualified_contract(config)
    assert qualifier.call_args.args[0].exchange == config.exchange == "NYMEX"
    assert config.contract.conId == 7654321


@pytest.mark.asyncio
async def test_symbol_only_discovery_does_not_leak_generic_exchange_default():
    service, qualifier = make_service()
    config = MarketDataSubscription(symbol="VX", sec_type="FUT", exchange="CME")
    await service._prepare_adapter_qualified_contract(config)
    assert dict(qualifier.call_args.args[0]) == {"symbol": "VX"}
    assert config.exchange == "CFE"


@pytest.mark.asyncio
async def test_qualified_contract_replacement_is_not_overwritten_by_existing_wrong_venue(monkeypatch):
    service, _ = make_service()
    stale = BrokerContract(dict(VX_IDENTITY, exchange="CME"))
    old = MarketDataSubscription(symbol="VX", sec_type="FUT", exchange="CME",
        local_symbol="VXX6", contract=stale, enable_dom=False, enable_ticker=True)
    service._subscriptions["VX"] = _SubscriptionHandle(service, old, stale)
    monkeypatch.setattr(_SubscriptionHandle, "start", AsyncMock())
    monkeypatch.setattr(_SubscriptionHandle, "stop", AsyncMock())
    monkeypatch.setattr(service, "_ensure_stream_watchdog", lambda: None)
    monkeypatch.setattr(service, "_ensure_bootstrap_task", lambda *a, **k: None)
    current = MarketDataSubscription(symbol="VX", sec_type="FUT", exchange="CFE",
        local_symbol="VXX6", contract=deepcopy(VX_IDENTITY), enable_dom=False, enable_ticker=True)
    await service.upsert_subscription(current, owner_id="chart")
    handle = service._subscriptions["VX"]
    assert handle.contract.exchange == handle.config.exchange == "CFE"
    assert handle.contract.conId == 857096518

