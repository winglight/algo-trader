from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.schemas import InstrumentRefV1
from src.market_data.perpetual import (
    PerpetualMarketDataCache,
    PerpetualMarketDataError,
)


INSTRUMENT = InstrumentRefV1(
    schemaVersion="instrument.v1",
    instrumentId="crypto-perpetual:BTC-USDT:USDT:OKX",
    assetClass="CRYPTO_PERPETUAL",
    displaySymbol="BTC/USDT:USDT",
    rootSymbol="BTC",
    contractSymbol=None,
    rollPolicyId=None,
    venue="OKX",
    baseCurrency="BTC",
    quoteCurrency="USDT",
    settlementCurrency="USDT",
    perpetualContractKind="LINEAR",
    contractMultiplier="0.001",
    tickSize="0.1",
    quantityStep="1",
    minimumQuantity="1",
    tradingCalendarId="CRYPTO_24X7",
    valuationPolicyId="crypto.perpetual.linear.usdt.v1",
    metadataVersion=1,
)


def _objects(*, at: datetime, first_sequence: int = 1, target: str | None = None):
    timestamp = at.isoformat().replace("+00:00", "Z")
    common = {
        "schemaVersion": "market-data-object-envelope.v1",
        "instrumentId": INSTRUMENT.instrument_id,
        "marketDataTargetId": target or PerpetualMarketDataCache.TARGET_ID,
        "source": "OKX",
        "metadataHash": "a" * 64,
        "eventTime": timestamp,
        "availableAt": timestamp,
        "observedAt": timestamp,
    }
    return [
        {
            **common,
            "objectType": "mark",
            "objectSchemaVersion": "market-data.mark.v1",
            "sequence": first_sequence,
            "payload": {"markPriceDecimal": "60000"},
        },
        {
            **common,
            "objectType": "index",
            "objectSchemaVersion": "market-data.index.v1",
            "sequence": first_sequence + 1,
            "payload": {"indexPriceDecimal": "59990"},
        },
        {
            **common,
            "objectType": "funding",
            "objectSchemaVersion": "market-data.funding.v1",
            "sequence": first_sequence + 2,
            "payload": {
                "fundingRateDecimal": "0.0001",
                "nextFundingTime": (at + timedelta(hours=8))
                .isoformat()
                .replace("+00:00", "Z"),
            },
        },
    ]


def test_perpetual_cache_reports_fresh_and_stale_risk_state() -> None:
    now = datetime.now(UTC)
    cache = PerpetualMarketDataCache()
    assert cache.ingest(_objects(at=now)) == 3
    assert cache.snapshot(instrument=INSTRUMENT, evaluated_at=now)["ready"] is True

    stale = PerpetualMarketDataCache()
    stale.ingest(_objects(at=now - timedelta(minutes=2)))
    snapshot = stale.snapshot(instrument=INSTRUMENT, evaluated_at=now)
    assert snapshot["ready"] is False
    assert snapshot["riskDecision"]["staleDataTypes"] == [
        "funding",
        "index",
        "mark",
    ]


def test_perpetual_cache_rejects_target_or_sequence_drift() -> None:
    now = datetime.now(UTC)
    cache = PerpetualMarketDataCache()
    with pytest.raises(PerpetualMarketDataError, match="target"):
        cache.ingest(_objects(at=now, target="okx-spot-demo-market-1"))

    cache.ingest(_objects(at=now))
    with pytest.raises(PerpetualMarketDataError, match="sequence"):
        cache.ingest(_objects(at=now, first_sequence=1))

    changed = _objects(at=now, first_sequence=4)
    changed[0]["metadataHash"] = "b" * 64
    with pytest.raises(PerpetualMarketDataError, match="metadata hash"):
        cache.ingest(changed)

    foreign = _objects(at=now, first_sequence=4)
    foreign[0]["source"] = "OTHER"
    with pytest.raises(PerpetualMarketDataError, match="source"):
        PerpetualMarketDataCache().ingest(foreign)
