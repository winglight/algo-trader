"""Real Strategy Spec registration contract, without starting a broker/service."""
from copy import deepcopy
import pytest

from ati_shared_sdk.common.schemas import StrategySpecDocument
from strategy_spec_service.service import StrategySpecService


def _spec(*, enabled=True, windows=None):
    metadata = {"session": "RTH", "calendar": "XNYS", "timezone": "America/New_York"}
    if windows is not None:
        metadata["sessionWindows"] = windows
    return StrategySpecDocument.model_validate({
        "metadata": {"workflowId": "day-flat", "name": "Day flat"},
        "dataSubscriptionSpec": {"subscriptions": [{
            "subscriptionId": "mnq-bars", "symbol": "MNQ", "stream": "bars",
            "timeframe": "1m", "metadata": metadata,
        }]},
        "riskManagementSpec": {"enabled": enabled, "rules": {"position": [{
            "ruleId": "no_overnight_positions", "type": "no_overnight_positions",
            "enabled": True, "params": {"noEntryBeforeCloseMinutes": 5, "forceCloseBeforeCloseMinutes": 1},
        }]}},
    })


def test_risk_only_registration_survives_without_strategy_ee():
    spec = _spec()
    assert StrategySpecService._risk_runtime_target_symbols(spec) == ("MNQ",)
    payload = StrategySpecService._risk_runtime_registration_payload(
        object.__new__(StrategySpecService), deployment={"package_key": "day-flat"}, spec=spec, status="running")
    assert payload["exitEngineSpec"] is None
    assert payload["metadata"]["symbols"] == ["MNQ"]
    assert payload["metadata"]["sessionCalendarStatus"] == "missing"


def test_authored_windows_never_prove_live_exchange_hours():
    row = {"startTime": "2026-11-27T08:00:00Z", "sessionOpen": "2026-11-27T08:00:00Z",
           "sessionClose": "2026-11-28T00:00:00Z", "symbol": "OTHER", "session": "ETH"}
    result = StrategySpecService._risk_runtime_session_metadata(_spec(windows=[row]))
    assert "sessionWindows" not in result
    assert result["sessionCalendarStatus"] == "missing"


def test_persisted_qualified_bindings_supply_effective_symbol_and_identity():
    spec = _spec()
    deployment = {"symbol_override": "MES", "subscription_bindings": [{
        "subscriptionId": "bars-MES-1m", "symbol": "MES", "stream": "bars", "timeframe": "1m",
        "contractIdentity": {"contractId": 789, "symbol": "MES", "localSymbol": "MESZ6"},
        "metadata": {"session": "ETH"},
    }]}
    result = StrategySpecService._risk_runtime_session_metadata(spec, deployment=deployment)
    assert result["sessionCalendarStatus"] == "broker_required"
    assert result["sessionCalendarSources"][0] == {
        "subscriptionId": "bars-MES-1m", "symbol": "MES", "session": "ETH",
        "contractIdentity": {"contractId": 789, "symbol": "MES", "localSymbol": "MESZ6"}}
    assert "sessionWindows" not in result


def test_disabled_policy_never_claims_calendar_prepared():
    assert StrategySpecService._risk_runtime_session_metadata(_spec(enabled=False)) == {}


def test_exit_calendar_can_be_rth_while_indicator_feed_remains_eth():
    spec=_spec();spec.data_subscription_spec.subscriptions[0].metadata['session']='ETH'
    deployment={'runtime_override':{'noOvernightMarketSession':'RTH'},'subscription_bindings':[{
        'symbol':'MNQ','stream':'bars','timeframe':'1m','metadata':{'session':'ETH'},
        'contractIdentity':{'contractId':123,'symbol':'MNQ'}}]}
    result=StrategySpecService._risk_runtime_session_metadata(spec,deployment=deployment)
    assert result['sessionCalendarSources'][0]['session']=='RTH'
    assert spec.data_subscription_spec.subscriptions[0].metadata['session']=='ETH'


@pytest.mark.asyncio
async def test_calendar_identity_is_qualified_before_market_subscription_and_cached():
    from unittest.mock import AsyncMock
    service=StrategySpecService(broker_contract_qualifier=AsyncMock(return_value={
        'symbol':'MNQ','secType':'FUT','contractId':123,'localSymbol':'MNQZ6','exchange':'CME'}))
    deployment={'symbol_override':'MNQ','runtime_override':{'noOvernightMarketSession':'RTH'},
                'subscription_bindings':[{'symbol':'MNQ','stream':'bars','timeframe':'1m','metadata':{'session':'ETH'}}]}
    result=await service._qualified_risk_calendar_deployment(None,deployment,_spec())
    metadata=service._risk_runtime_session_metadata(_spec(),deployment=result)
    assert metadata['sessionCalendarSources'][0]['contractIdentity']['contractId']==123
    assert metadata['sessionCalendarSources'][0]['session']=='RTH'
    await service._qualified_risk_calendar_deployment(None,deployment,_spec())
    service._broker_contract_qualifier.assert_awaited_once()
    assert 'contractIdentity' not in deployment['subscription_bindings'][0]


def test_risk_target_precedes_subscription_fallback():
    spec = _spec()
    spec.risk_management_spec.target = {"symbols": ["ES", "ES"]}
    assert StrategySpecService._risk_runtime_target_symbols(spec) == ("ES",)


def test_override_never_relabels_original_contract_identity():
    spec = _spec()
    spec.data_subscription_spec.subscriptions[0].metadata["contractIdentity"] = {"contractId": 123, "symbol": "MNQ"}
    result = StrategySpecService._risk_runtime_session_metadata(spec, deployment={"symbol_override": "MES"})
    assert result["sessionCalendarSources"] == []


@pytest.mark.asyncio
async def test_fixed_clock_registration_and_refresh_do_not_read_broker_calendar():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from risk_service.service import RiskService
    spec = _spec()
    clock = {'timezone':'America/New_York','open':'09:30','close':'16:00','weekdays':[0,1,2,3,4]}
    spec.risk_management_spec.rules['position'][0]['params']['fixedSession'] = clock
    qualifier = AsyncMock(side_effect=AssertionError('fixed clock cannot request broker calendar'))
    service = StrategySpecService(broker_contract_qualifier=qualifier)
    deployment = {'symbol_override':'MNQ'}
    actual = await service._qualified_risk_calendar_deployment(None, deployment, spec)
    assert actual == deployment
    metadata = service._risk_runtime_session_metadata(spec, deployment=actual)
    assert metadata['sessionCalendarStatus'] == 'fixed_clock'
    assert metadata['sessionCalendarSources'] == [] and metadata['fixedSession'] == clock
    qualifier.assert_not_awaited()
    risk = object.__new__(RiskService)
    risk._session_calendar_loader = AsyncMock(side_effect=AssertionError('unexpected calendar lookup'))
    record = SimpleNamespace(risk_management_spec=spec.risk_management_spec, metadata={})
    from datetime import datetime, timezone
    await risk.refresh_session_calendar(record, 'MNQ', datetime(2026,10,29,14,tzinfo=timezone.utc))
    assert record.metadata['sessionCalendarStatus'] == 'fixed_clock'
    risk._session_calendar_loader.assert_not_awaited()
    result = StrategySpecService._risk_runtime_session_metadata(spec, deployment={"subscription_bindings": [{
        "symbol": "MNQ", "stream": "bars", "timeframe": "1m", "contractIdentity": {"symbol": "MES", "contractId": 123},
    }]})
    assert result["sessionCalendarSources"] == []
