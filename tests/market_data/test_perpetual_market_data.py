from __future__ import annotations

from datetime import UTC, datetime, timedelta
import logging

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

    missing_funding = PerpetualMarketDataCache()
    missing_funding.ingest(_objects(at=now)[:2])
    missing_snapshot = missing_funding.snapshot(instrument=INSTRUMENT, evaluated_at=now)
    assert missing_snapshot["ready"] is False
    assert missing_snapshot["riskDecision"]["missingDataTypes"] == ["funding"]


def test_perpetual_cache_rejects_target_or_sequence_drift(caplog) -> None:
    now = datetime.now(UTC)
    cache = PerpetualMarketDataCache()
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PerpetualMarketDataError, match="target"):
            cache.ingest(_objects(at=now, target="okx-spot-demo-market-1"))
    rejected = next(
        record
        for record in caplog.records
        if getattr(record, "event", None) == "market_data.perpetual_event_rejected"
    )
    assert rejected.alert is True
    assert rejected.market_data_target_id == "okx-spot-demo-market-1"
    assert rejected.reason == "perpetual market-data target mismatch"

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

    invalid = _objects(at=now, first_sequence=4)
    del invalid[0]["availableAt"]
    with pytest.raises(PerpetualMarketDataError, match="invalid.*envelope"):
        PerpetualMarketDataCache().ingest(invalid)


def test_funding_duplicate_and_out_of_order_events_are_rejected() -> None:
    now = datetime.now(UTC)
    cache = PerpetualMarketDataCache()
    funding = _objects(at=now)[2]
    assert cache.ingest([funding]) == 1

    with pytest.raises(PerpetualMarketDataError, match="sequence regressed"):
        cache.ingest([dict(funding)])

    out_of_order = {**funding, "sequence": int(funding["sequence"]) - 1}
    with pytest.raises(PerpetualMarketDataError, match="sequence regressed"):
        cache.ingest([out_of_order])
