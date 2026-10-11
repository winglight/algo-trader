from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from risk_service.session_calendar import BrokerSessionCalendar, BrokerSessionCalendarError, parse_broker_session_windows


def detail(**overrides):
    return {"contract": {"conId": 123, "symbol": "MNQ"}, "timeZoneId": "America/New_York",
            "liquidHours": "20261126:CLOSED;20261127:0930-20261127:1300;20261130:0930-20261130:1600",
            "tradingHours": "20261126:1800-20261127:1300;20261129:1800-20261130:1700", **overrides}


def test_actual_holiday_early_close_and_selected_eth_are_distinct():
    rth = parse_broker_session_windows(detail(), session="RTH", symbol="MNQ")
    eth = parse_broker_session_windows(detail(), session="ETH", symbol="MNQ")
    assert len(rth) == 2
    assert rth[0]["sessionClose"] == "2026-11-27T18:00:00+00:00"
    assert rth[0]["sessionOpen"] == "2026-11-27T14:30:00+00:00"
    assert eth[0]["sessionOpen"] == "2026-11-26T23:00:00+00:00"
    assert eth[-1]["sessionClose"] == "2026-11-30T22:00:00+00:00"


def test_dst_uses_exchange_zone_not_fixed_utc():
    data = detail(liquidHours="20260306:0930-20260306:1600;20260309:0930-20260309:1600")
    rows = parse_broker_session_windows(data, session="RTH", symbol="ES")
    assert rows[0]["sessionOpen"].endswith("14:30:00+00:00")
    assert rows[1]["sessionOpen"].endswith("13:30:00+00:00")


@pytest.mark.parametrize("overrides", [
    {"timeZoneId": "EST"}, {"timeZoneId": "Unknown/Zone"}, {"liquidHours": ""},
    {"liquidHours": "20260308:0230-20260308:1600"},
    {"liquidHours": "20261101:0130-20261101:1600"},
    {"liquidHours": "20260102:1600-0930"},
    {"liquidHours": "20260102:0930-20260102:1600;20260102:1500-20260102:1700"},
])
def test_ambiguous_or_missing_broker_evidence_is_rejected(overrides):
    with pytest.raises(BrokerSessionCalendarError):
        parse_broker_session_windows(detail(**overrides), session="RTH", symbol="MNQ")


@pytest.mark.asyncio
async def test_provider_uses_matching_qualified_contract_and_deduplicates_short_reads():
    calls = []
    async def request(identity):
        calls.append(identity)
        return [detail()]
    provider = BrokerSessionCalendar(SimpleNamespace(request_contract_details=request))
    record = {"metadata": {"sessionCalendarSources": [{"symbol": "MNQ", "session": "RTH", "contractIdentity": {"contractId": 123}}]}}
    now = datetime(2026, 11, 27, 15, tzinfo=UTC)
    one = await provider(record, "MNQ", now)
    one[0]["sessionClose"] = "corrupted"
    two = await provider(record, "MNQ", now)
    assert len(calls) == 1
    assert two[0]["sessionClose"] == "2026-11-27T18:00:00+00:00"
    with pytest.raises(BrokerSessionCalendarError, match="EXPIRED"):
        await provider(record, "MNQ", datetime(2026, 12, 2, tzinfo=UTC))


@pytest.mark.asyncio
async def test_unknown_contract_and_conflicting_session_never_select_first_result():
    async def request(identity):
        return [detail(contract={"conId": 999})]
    provider = BrokerSessionCalendar(SimpleNamespace(request_contract_details=request))
    row = {"symbol": "MNQ", "session": "RTH", "contractIdentity": {"conId": 123}}
    record = {"metadata": {"sessionCalendarSources": [row]}}
    now = datetime(2026, 11, 27, 15, tzinfo=UTC)
    with pytest.raises(BrokerSessionCalendarError, match="AMBIGUOUS"):
        await provider(record, "MNQ", now)
    record["metadata"]["sessionCalendarSources"].append({**row, "session": "ETH"})
    with pytest.raises(BrokerSessionCalendarError, match="CONFLICT"):
        await provider(record, "MNQ", now)


def test_valid_dst_aware_iana_alias_is_supported():
    data = detail(timeZoneId="CET", liquidHours="20260327:0930-20260327:1600;20260330:0930-20260330:1600")
    rows = parse_broker_session_windows(data, session="RTH", symbol="TEST")
    assert rows[0]["sessionOpen"].endswith("08:30:00+00:00")
    assert rows[1]["sessionOpen"].endswith("07:30:00+00:00")


@pytest.mark.asyncio
async def test_profile_and_symbol_mismatches_fail_closed():
    async def request(identity):
        return [detail()]
    provider = BrokerSessionCalendar(SimpleNamespace(request_contract_details=request))
    row = {"symbol": "MNQ", "session": "RTH", "sessionProfile": "CME_US_CASH_RTH", "contractIdentity": {"conId": 123}}
    record = {"metadata": {"sessionCalendarSources": [row]}}
    now = datetime(2026, 11, 27, 15, tzinfo=UTC)
    with pytest.raises(BrokerSessionCalendarError, match="PROFILE_MISMATCH"):
        await provider(record, "MNQ", now)
    row.pop("sessionProfile")
    row["symbol"] = "MES"
    with pytest.raises(BrokerSessionCalendarError, match="AMBIGUOUS"):
        await provider(record, "MES", now)
