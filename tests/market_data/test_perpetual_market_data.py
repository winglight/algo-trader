from __future__ import annotations

from datetime import UTC, datetime, timedelta
import logging
from unittest.mock import AsyncMock
from types import SimpleNamespace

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


TARGET_ID = "okx-perpetual-demo-market-1"


def _cache():
    return PerpetualMarketDataCache(target_id=TARGET_ID, source="OKX", instrument_ids=[INSTRUMENT.instrument_id])


def _objects(*, at: datetime, first_sequence: int = 1, target: str | None = None):
    timestamp = at.isoformat().replace("+00:00", "Z")
    common = {
        "schemaVersion": "market-data-object-envelope.v1",
        "instrumentId": INSTRUMENT.instrument_id,
        "marketDataTargetId": target or TARGET_ID,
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
    cache = _cache()
    assert cache.ingest(_objects(at=now)) == 3
    assert cache.snapshot(instrument=INSTRUMENT, evaluated_at=now)["ready"] is True

    stale = _cache()
    stale.ingest(_objects(at=now - timedelta(minutes=2)))
    snapshot = stale.snapshot(instrument=INSTRUMENT, evaluated_at=now)
    assert snapshot["ready"] is False
    assert snapshot["riskDecision"]["staleDataTypes"] == [
        "funding",
        "index",
        "mark",
    ]

    missing_funding = _cache()
    missing_funding.ingest(_objects(at=now)[:2])
    missing_snapshot = missing_funding.snapshot(instrument=INSTRUMENT, evaluated_at=now)
    assert missing_snapshot["ready"] is False
    assert missing_snapshot["riskDecision"]["missingDataTypes"] == ["funding"]


def test_perpetual_cache_rejects_target_or_sequence_drift(caplog) -> None:
    now = datetime.now(UTC)
    cache = _cache()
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
        _cache().ingest(foreign)

    invalid = _objects(at=now, first_sequence=4)
    del invalid[0]["availableAt"]
    with pytest.raises(PerpetualMarketDataError, match="invalid.*envelope"):
        _cache().ingest(invalid)


def test_funding_duplicate_and_out_of_order_events_are_rejected() -> None:
    now = datetime.now(UTC)
    cache = _cache()
    funding = _objects(at=now)[2]
    assert cache.ingest([funding]) == 1

    with pytest.raises(PerpetualMarketDataError, match="sequence regressed"):
        cache.ingest([dict(funding)])

    out_of_order = {**funding, "sequence": int(funding["sequence"]) - 1}
    with pytest.raises(PerpetualMarketDataError, match="sequence regressed"):
        cache.ingest([out_of_order])


@pytest.mark.asyncio
async def test_service_uses_adapter_declared_perpetual_scope_and_rebinds_after_switch():
    from src.market_data.config import MarketDataServiceSettings
    from src.market_data.service import MarketDataService
    service = MarketDataService(MarketDataServiceSettings())
    now = datetime.now(UTC)
    metadata = INSTRUMENT.model_dump(mode="json", by_alias=True)
    client = SimpleNamespace(market_metadata_v2=AsyncMock(return_value=[metadata]),
        market_data_objects_v1=AsyncMock())
    service._ensure_ib_client = AsyncMock(return_value=client)
    for adapter_id, target, source, environment in [
        ("ccxt_crypto", TARGET_ID, "OKX", "PAPER"),
        ("third-provider", "custom-market-live", "CUSTOM", "LIVE"),
    ]:
        service._broker_manifest_cache = dict(adapter_id=adapter_id, environment=environment,
            capabilities=dict(asset_classes=["CRYPTO_PERPETUAL"], market_data_streams=["mark", "index", "funding"],
                market_data_sources={"CRYPTO_PERPETUAL": source}, native=dict(
                    executionTargets={"CRYPTO_PERPETUAL": "custom-execution"},
                    marketDataTargets={"CRYPTO_PERPETUAL": target})))
        rows = _objects(at=now, target=target)
        for row in rows: row["source"] = source
        client.market_data_objects_v1.return_value = rows
        snapshot = await service.perpetual_risk_snapshot(INSTRUMENT.instrument_id)
        assert snapshot["ready"] is True and snapshot["marketDataTargetId"] == target
        assert service._perpetual_market_data.source == source
        client.market_data_objects_v1.assert_awaited_with(target)
    client.market_data_objects_v1.return_value = _objects(at=now)
    with pytest.raises(PerpetualMarketDataError, match="target"):
        await service.perpetual_risk_snapshot(INSTRUMENT.instrument_id)


@pytest.mark.asyncio
async def test_service_rejects_missing_perpetual_capabilities_before_native_reads():
    from src.market_data.config import MarketDataServiceSettings
    from src.market_data.service import MarketDataService
    service = MarketDataService(MarketDataServiceSettings())
    client = SimpleNamespace(market_metadata_v2=AsyncMock(), market_data_objects_v1=AsyncMock())
    service._ensure_ib_client = AsyncMock(return_value=client)
    service._broker_manifest_cache = dict(adapter_id="ccxt_crypto", capabilities={})
    with pytest.raises(PerpetualMarketDataError, match="capabilities"):
        await service.perpetual_risk_snapshot(INSTRUMENT.instrument_id)
    client.market_metadata_v2.assert_not_awaited()
