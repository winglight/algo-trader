from __future__ import annotations

from datetime import UTC, datetime, timedelta

from src.analysis.perpetual_economics import (
    PerpetualEconomicEvent,
    PerpetualEconomicRequest,
    evaluate_perpetual_economics,
)


def _request(source: str) -> PerpetualEconomicRequest:
    start = datetime(2026, 8, 15, tzinfo=UTC)
    return PerpetualEconomicRequest(
        source=source,
        runId="phase5-fixture-1",
        accountId="phase5-fixture-account",
        executionTargetId="okx-perpetual-demo-paper-1",
        instrumentId="crypto-perpetual:BTC-USDT:USDT:OKX",
        positionGroupId="phase5-paper",
        signedContractsDecimal="10",
        contractMultiplierDecimal="0.001",
        averageEntryPriceDecimal="55000",
        collateralDecimal="300",
        maintenanceMarginDecimal="6",
        liquidationPriceDecimal="30000",
        entryFeeDecimal="0.5",
        events=[
            {
                "eventTime": start,
                "markPriceDecimal": "60000",
                "fundingRateDecimal": "0.0001",
            },
            {
                "eventTime": start + timedelta(hours=8),
                "markPriceDecimal": "58000",
                "fundingRateDecimal": "-0.0002",
            },
        ],
    )


def _economics(result: dict[str, object]) -> dict[str, object]:
    normalized = dict(result)
    normalized.pop("source")
    normalized["fundingLedger"] = [
        {
            key: value
            for key, value in entry.items()
            if key not in {"source", "fundingEntryId", "brokerLedgerId"}
        }
        for entry in normalized["fundingLedger"]
    ]
    return normalized


def test_simulation_and_backtest_share_funding_and_liquidation_economics() -> None:
    simulation = evaluate_perpetual_economics(_request("SIMULATION"))
    backtest = evaluate_perpetual_economics(_request("BACKTEST"))

    assert _economics(simulation) == _economics(backtest)
    assert simulation["fundingTotalDecimal"] == "0.056"
    assert simulation["unrealizedPnlDecimal"] == "30"
    assert simulation["finalEquityDecimal"] == "329.556"
    assert simulation["liquidated"] is False


def test_perpetual_fixture_stops_at_liquidation_boundary() -> None:
    request = _request("SIMULATION")
    request.events.append(
        PerpetualEconomicEvent(
            eventTime=datetime(2026, 8, 16, tzinfo=UTC),
            markPriceDecimal="29999",
        )
    )
    request.events.append(
        PerpetualEconomicEvent(
            eventTime=datetime(2026, 8, 17, tzinfo=UTC),
            markPriceDecimal="65000",
        )
    )

    result = evaluate_perpetual_economics(request)

    assert result["liquidated"] is True
    assert len(result["timeline"]) == 3
    assert result["timeline"][-1]["liquidated"] is True
