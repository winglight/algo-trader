from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from src.risk_service.perpetual import (
    POLICY_ID,
    PerpetualRiskEvaluationRequest,
)


def _time(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _request(
    *,
    stale: bool = False,
    reduce_only: bool = False,
    existing_position: bool = False,
    liquidation_distance: str = "0.5",
):
    now = datetime.now(UTC)
    available = now - timedelta(minutes=2) if stale else now
    instrument_id = "crypto-perpetual:BTC-USDT:USDT:OKX"
    common = {
        "schemaVersion": "market-data-object-envelope.v1",
        "instrumentId": instrument_id,
        "marketDataTargetId": "okx-perpetual-demo-market-1",
        "source": "OKX",
        "metadataHash": "a" * 64,
        "eventTime": _time(available),
        "availableAt": _time(available),
        "observedAt": _time(available),
    }
    position_risk = None
    if reduce_only or existing_position:
        liquidation_price = Decimal("60000") * (
            Decimal(1) - Decimal(liquidation_distance)
        )
        position_risk = {
            "schemaVersion": "perpetual-position-risk.v1",
            "accountId": "okx-demo-perpetual",
            "executionTargetId": "okx-perpetual-demo-paper-1",
            "instrumentId": instrument_id,
            "positionGroupId": "phase5-paper",
            "signedContractsDecimal": "10",
            "contractMultiplierDecimal": "0.001",
            "baseExposureDecimal": "0.01",
            "markNotionalDecimal": "600",
            "averageEntryPriceDecimal": "55000",
            "markPriceDecimal": "60000",
            "indexPriceDecimal": "59990",
            "leverageDecimal": "2",
            "marginMode": "ISOLATED",
            "positionMode": "ONE_WAY",
            "initialMarginDecimal": "300",
            "maintenanceMarginDecimal": "6",
            "marginRatioDecimal": "0.02",
            "liquidationPriceDecimal": str(liquidation_price),
            "liquidationDistanceDecimal": liquidation_distance,
            "unrealizedPnlDecimal": "50",
            "settlementCurrency": "USDT",
            "maintenanceTierId": "okx:tier-1",
            "metadataVersion": 1,
            "eventTime": _time(now),
            "availableAt": _time(now),
            "reconciledAt": _time(now),
        }
    return PerpetualRiskEvaluationRequest(
        executionPolicyId=POLICY_ID,
        instrument={
            "schemaVersion": "instrument.v1",
            "instrumentId": instrument_id,
            "assetClass": "CRYPTO_PERPETUAL",
            "displaySymbol": "BTC/USDT:USDT",
            "rootSymbol": "BTC",
            "venue": "OKX",
            "baseCurrency": "BTC",
            "quoteCurrency": "USDT",
            "settlementCurrency": "USDT",
            "perpetualContractKind": "LINEAR",
            "contractMultiplier": "0.001",
            "tickSize": "0.1",
            "quantityStep": "1",
            "minimumQuantity": "1",
            "tradingCalendarId": "CRYPTO_24X7",
            "valuationPolicyId": "crypto.perpetual.linear.usdt.v1",
            "metadataVersion": 1,
        },
        side="SELL" if reduce_only else "BUY",
        quantityDecimal="1",
        reduceOnly=reduce_only,
        positionEffect="CLOSE" if reduce_only else "OPEN",
        currentContractsDecimal="10" if position_risk is not None else "0",
        marketData=[
            {
                **common,
                "objectType": "mark",
                "objectSchemaVersion": "market-data.mark.v1",
                "sequence": 1,
                "payload": {"markPriceDecimal": "60000"},
            },
            {
                **common,
                "objectType": "index",
                "objectSchemaVersion": "market-data.index.v1",
                "sequence": 2,
                "payload": {"indexPriceDecimal": "59990"},
            },
            {
                **common,
                "objectType": "funding",
                "objectSchemaVersion": "market-data.funding.v1",
                "sequence": 3,
                "payload": {
                    "fundingRateDecimal": "0.0001",
                    "nextFundingTime": _time(now + timedelta(hours=8)),
                },
            },
        ],
        modeMatches=True,
        reconciliationReady=True,
        positionRisk=position_risk,
        evaluatedAt=now,
    )


def test_perpetual_risk_allows_fresh_entry_and_blocks_stale_entry() -> None:
    assert _request().evaluate().decision == "ALLOW"
    stale = _request(stale=True).evaluate()
    assert stale.decision == "BLOCK"
    assert stale.reasons == ["stale_funding", "stale_index", "stale_mark"]


def test_perpetual_risk_allows_strict_reduce_only_with_stale_data() -> None:
    decision = _request(stale=True, reduce_only=True).evaluate()
    assert decision.decision == "ALLOW_REDUCE_ONLY"
    assert decision.strict_reduce_only is True


def test_liquidation_distance_jump_blocks_entry_but_keeps_bounded_reduce_only() -> None:
    entry = _request(
        existing_position=True,
        liquidation_distance="0.2",
    ).evaluate()
    assert entry.decision == "BLOCK"
    assert "liquidation_distance_block" in entry.reasons

    reduction = _request(
        reduce_only=True,
        liquidation_distance="0.18",
    ).evaluate()
    assert reduction.decision == "ALLOW_REDUCE_ONLY"
