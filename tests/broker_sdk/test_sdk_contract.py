from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from algo_trader_broker_sdk import (
    BrokerAdapterV2Extension,
    BrokerAdapterManifest,
    BrokerCapabilities,
    BrokerContractError,
    BrokerHistoricalNewsRequest,
    OrderResult,
    ScreenerDiscoveryRequest,
    ScreenerPhysicalTask,
    ScreenerSnapshot,
    ScreenerSymbolRow,
    TradeUpdate,
    assert_manifest_compatible,
    dataclass_from_payload,
    dataclass_to_payload,
    validate_adapter_metadata,
)


def test_v2_extension_is_public_without_importing_host_schemas() -> None:
    assert BrokerAdapterV2Extension.__name__ == "BrokerAdapterV2Extension"


EMPTY_METADATA = {
    "schemaVersion": 1,
    "native": {},
    "diagnostics": {},
    "extensions": {},
}


def test_uuid_adapter_identifiers_remain_opaque_strings() -> None:
    native_id = "550e8400-e29b-41d4-a716-446655440000"
    result = OrderResult(
        adapter_id="uuid_fake",
        adapter_order_id=native_id,
        status="Submitted",
        filled=0,
        remaining=1,
        avg_fill_price=None,
        contract={},
        adapter_metadata=EMPTY_METADATA,
    )

    payload = dataclass_to_payload(result)
    restored = dataclass_from_payload(OrderResult, payload)

    assert restored.adapter_order_id == native_id
    assert isinstance(restored.adapter_order_id, str)


def test_trade_update_requires_adapter_namespace() -> None:
    with pytest.raises(BrokerContractError, match="adapter_id"):
        TradeUpdate(adapter_id="", adapter_order_id="1")


@pytest.mark.parametrize("key", ["apiKey", "authorization", "private_key", "session-token"])
def test_metadata_rejects_secrets_recursively(key: str) -> None:
    metadata = {**EMPTY_METADATA, "native": {"nested": {key: "secret"}}}
    with pytest.raises(BrokerContractError, match="forbidden secret"):
        validate_adapter_metadata(metadata)


def test_metadata_rejects_unknown_top_level_and_oversize() -> None:
    with pytest.raises(BrokerContractError, match="top-level"):
        validate_adapter_metadata({**EMPTY_METADATA, "other": {}})
    with pytest.raises(BrokerContractError, match="maximum size"):
        validate_adapter_metadata({**EMPTY_METADATA, "extensions": {"value": "x" * 70000}})


def test_capabilities_default_fail_closed() -> None:
    capabilities = BrokerCapabilities(adapter_name="test", environment="PAPER")
    payload = dataclass_to_payload(capabilities)
    boolean_values = [value for value in payload.values() if isinstance(value, bool)]
    assert boolean_values and not any(boolean_values)


def test_screener_capability_fails_closed() -> None:
    capabilities = BrokerCapabilities(adapter_name="test", environment="PAPER")
    assert capabilities.supports_screener is False


def test_native_market_data_routing_capabilities_roundtrip_without_provider_names() -> None:
    capabilities = BrokerCapabilities(adapter_name="third-provider", environment="LIVE",
        latest_price_snapshot_assets=["STOCK", "CRYPTO_PERPETUAL"],
        market_data_sources={"CRYPTO_PERPETUAL": "CUSTOM"})
    restored = dataclass_from_payload(BrokerCapabilities, dataclass_to_payload(capabilities))
    assert restored.latest_price_snapshot_assets == capabilities.latest_price_snapshot_assets
    assert restored.market_data_sources == capabilities.market_data_sources
    assert "latest_price_snapshot_assets" not in dataclass_to_payload(
        BrokerCapabilities(adapter_name="legacy", environment="PAPER"))


def test_screener_request_and_snapshot_are_strongly_validated() -> None:
    request = ScreenerDiscoveryRequest(
        source_key="TOP_PERC_GAIN",
        instrument="STK",
        location_code="STK.US.MAJOR",
        max_rows=50,
        parameters={"priceAbove": 2, "priceBelow": 20},
    )
    snapshot = ScreenerSnapshot(
        source_key=request.source_key,
        rows=(ScreenerSymbolRow(rank=0, symbol="AAPL", contract_id=265598),),
        received_at=datetime.now(UTC),
    )

    assert snapshot.replace is True
    assert dataclass_to_payload(snapshot)["rows"][0]["symbol"] == "AAPL"

    with pytest.raises(BrokerContractError, match="max_rows"):
        ScreenerDiscoveryRequest("TOP_PERC_GAIN", "STK", "STK.US.MAJOR", max_rows=0)
    with pytest.raises(BrokerContractError, match="requires symbol"):
        ScreenerSymbolRow(rank=0, symbol="")


def test_historical_news_request_requires_bounded_provider_query() -> None:
    now = datetime.now(UTC)
    request = BrokerHistoricalNewsRequest(
        contract_id=123,
        provider_codes=("DJNL",),
        start_at=now - timedelta(days=7),
        end_at=now,
    )
    assert request.provider_codes == ("DJNL",)

    with pytest.raises(BrokerContractError, match="start_at"):
        BrokerHistoricalNewsRequest(123, ("DJNL",), now, now - timedelta(days=1))


def test_synthetic_rest_physical_task_uses_same_interval_contract() -> None:
    task = ScreenerPhysicalTask(
        task_type="DISCOVERY_REST_REFRESH",
        logical_stage_key="discovery.source.1",
        adapter_binding_id="binding-synthetic-rest",
        input={"sourceKey": "MARKET_MOVERS"},
        schedule={"mode": "INTERVAL", "seconds": 60},
        budget={"requestsPerMinute": 1},
        semantic_profile={"coverage": "SYNTHETIC_TEST_ONLY"},
    )

    assert task.task_type == "DISCOVERY_REST_REFRESH"
    assert task.schedule["mode"] == "INTERVAL"
    assert dataclass_to_payload(task)["output_contract"] == "screener.symbol_snapshot.v1"

    with pytest.raises(BrokerContractError, match="schedule mode"):
        ScreenerPhysicalTask(
            task_type="DISCOVERY_REST_REFRESH",
            logical_stage_key="discovery.source.1",
            adapter_binding_id="binding-synthetic-rest",
            input={},
            schedule={"mode": "CRON"},
        )


def test_contract_details_physical_task_is_vendor_neutral() -> None:
    task = ScreenerPhysicalTask(
        task_type="CONTRACT_DETAILS_QUERY",
        logical_stage_key="fields.classification",
        adapter_binding_id="binding-1",
        input={"fields": ["sector", "industry", "subIndustry"]},
        schedule={"mode": "ON_SYMBOL_ENTER"},
        output_contract="screener.classification.v1",
    )

    assert task.semantic_profile == {}
    assert task.output_contract == "screener.classification.v1"


def test_protocol_major_mismatch_is_rejected() -> None:
    manifest = BrokerAdapterManifest(
        adapter_id="future_adapter",
        display_name="Future Adapter",
        adapter_version="1.0.0",
        protocol_version="2.0",
        environment="PAPER",
        entrypoint="example:Adapter",
        capabilities=BrokerCapabilities(adapter_name="test", environment="PAPER"),
    )
    with pytest.raises(BrokerContractError, match="protocol major"):
        assert_manifest_compatible(manifest, protocol_major=1)
