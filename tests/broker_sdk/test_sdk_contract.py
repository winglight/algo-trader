from __future__ import annotations

from dataclasses import dataclass

import pytest

from algo_trader_broker_sdk import (
    BrokerAdapterV2Extension,
    BrokerAdapterManifest,
    BrokerCapabilities,
    BrokerContractError,
    OrderResult,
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
