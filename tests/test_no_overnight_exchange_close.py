"""No-overnight deadlines follow native contract closes, not indicator hours."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.risk_runtime import no_overnight_positions_state
from ati_shared_sdk.common.schemas import StrategySpecDocument
from algo_trader_broker_adapter_ibkr_paper.session_calendar import request_calendar
from risk_service.session_calendar import BrokerSessionCalendar
from strategy_spec_service.service import StrategySpecService


PARAMS = {"noEntryBeforeCloseMinutes": 30, "forceCloseBeforeCloseMinutes": 15}


def spec(symbol="MNQ", metadata=None):
    return StrategySpecDocument.model_validate({
        "metadata": {"workflowId": "close-policy", "name": "Close policy"},
        "dataSubscriptionSpec": {"subscriptions": [{
            "subscriptionId": "bars", "symbol": symbol, "stream": "bars", "timeframe": "5m",
            "metadata": {"session": "RTH", "sessionProfile": "BROKER_LIQUID_HOURS", **(metadata or {})},
        }]},
        "riskManagementSpec": {"enabled": True, "rules": {"position": [{
            "ruleId": "no_overnight_positions", "type": "no_overnight_positions", "params": PARAMS,
        }]}},
    })


@pytest.mark.parametrize("feed", ["RTH", "ETH"])
def test_indicator_session_and_profile_do_not_define_the_liquidation_close(feed):
    document = spec(metadata={"session": feed})
    identity = {"contractId": 123, "symbol": "MNQ"}
    deployment = {"subscription_bindings": [{"symbol": "MNQ", "stream": "bars", "timeframe": "5m",
        "barUseRth": True, "contractIdentity": identity}]}
    metadata = StrategySpecService._risk_runtime_session_metadata(document, deployment=deployment)
    source = metadata["sessionCalendarSources"][0]
    assert source == {"subscriptionId": "bars", "symbol": "MNQ", "session": "ETH", "contractIdentity": identity}
    assert document.data_subscription_spec.subscriptions[0].metadata["session"] == feed


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol,sec_type,hours,stamp,cutoff,closed", [
    ("MNQ", "FUT", "20261102:1800-20261103:1700", "2026-11-03T13:40:09Z", "2026-11-03T21:30:00Z", "2026-11-03T22:00:00+00:00"),
    ("QQQ", "STK", "20261103:0400-20261103:2000", "2026-11-03T13:40:09Z", "2026-11-04T00:30:00Z", "2026-11-04T01:00:00+00:00"),
    ("MNQ", "FUT", "20261028:1800-20261029:1700", "2026-10-29T12:40:09Z", "2026-10-29T20:30:00Z", "2026-10-29T21:00:00+00:00"),
    ("MNQ", "FUT", "20261126:1800-20261127:1300", "2026-11-27T13:40:09Z", "2026-11-27T17:30:00Z", "2026-11-27T18:00:00+00:00"),
])
async def test_native_contract_close_drives_entry_and_exit_across_eth_dst_and_early_close(
    symbol, sec_type, hours, stamp, cutoff, closed,
):
    # Explicit dated broker fixtures: these are deliberately different for
    # stocks/futures; production never derives either from a symbol timetable.
    identity = {"contractId": 123, "symbol": symbol, "secType": sec_type}
    details = AsyncMock(return_value=[{"contract": {"conId": 123, "symbol": symbol},
        "timeZoneId": "America/New_York", "tradingHours": hours,
        "liquidHours": "20261103:0930-20261103:1600"}])
    adapter = SimpleNamespace(request_contract_details=details)

    async def native(contract, **kwargs):
        return await request_calendar(adapter, contract, **kwargs)

    record = SimpleNamespace(metadata=StrategySpecService._risk_runtime_session_metadata(spec(symbol),
        deployment={"subscription_bindings": [{"symbol": symbol, "stream": "bars", "timeframe": "5m",
            "contractIdentity": identity}]}))
    provider = BrokerSessionCalendar(SimpleNamespace(request_session_calendar=native))
    windows = await provider(record, symbol, datetime.fromisoformat(stamp.replace("Z", "+00:00")))

    def state(at, entry=None):
        return no_overnight_positions_state(at, PARAMS, session_windows=windows, symbol=symbol, position_entry=entry)

    assert windows[0]["sessionClose"] == closed
    assert not state(stamp)["entryBlocked"]  # 08:40 NY, before cash RTH.
    assert state(cutoff)["reasonCode"] == "SESSION_ENTRY_CUTOFF"
    force = datetime.fromisoformat(closed)
    from datetime import timedelta
    due = force - timedelta(minutes=15)
    assert state(due, stamp)["reasonCode"] == "SESSION_LIQUIDATION_DUE"
    assert state(force + timedelta(minutes=1), stamp)["forceCloseDue"]
    details.assert_awaited_once_with({"symbol": symbol, "secType": sec_type, "conId": 123})


def test_summary_exposes_fixed_window_instead_of_hiding_effective_time_restriction():
    document = spec()
    rule = document.risk_management_spec.rules["position"][0]
    rule["params"] = {**PARAMS, "fixedSession": {"timezone": "America/New_York", "open": "09:30",
        "close": "16:00", "weekdays": [0, 1, 2, 3, 4]}}
    summary = StrategySpecService._summarize_risk_spec(document.risk_management_spec.model_dump(by_alias=True))
    assert "fixed window 09:30–16:00 America/New_York" in summary[-1]
    assert "30 min before close" in summary[-1] and "15 min before close" in summary[-1]
