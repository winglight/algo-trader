"""Native perpetual policy, sources and final admission owned by Runner."""
from datetime import datetime, timezone
from typing import Any, Mapping
from algo_trader_broker_sdk import dataclass_to_payload
from ati_shared_sdk.common.broker.errors import BrokerError
from ati_shared_sdk.common.perpetual_risk import evaluate_perpetual_order_risk
from ati_shared_sdk.common.schemas import (FundingLedgerEntryV1, InstrumentRefV1,
    MarketDataObjectEnvelopeV1, PerpetualExecutionPolicyV1, PerpetualPositionRiskV1,
    canonical_decimal_string)


async def prepare_perpetual_order(client, request, target):
    instrument_id, quantity_decimal = request.instrument_id, request.quantity_decimal
    required_methods = (
        "market_metadata_v2",
        "market_data_objects_v1",
        "position_risk_v1",
        "funding_ledger_v1",
        "reconcile_v2",
    )
    if any(not callable(getattr(client, name, None)) for name in required_methods):
        raise BrokerError(
            "Perpetual risk inputs are unavailable from Broker Runner"
        )
    try:
        metadata_rows = await client.market_metadata_v2(target)
        market_rows = await client.market_data_objects_v1(
            "okx-perpetual-demo-market-1"
        )
        risk_rows = await client.position_risk_v1(target)
        funding_rows = await client.funding_ledger_v1(target)
        reconciliation = await client.reconcile_v2(target)
        if str(reconciliation.get("executionTargetId") or "") != target:
            raise ValueError("perpetual reconciliation target mismatch")
        funding_entries = [
            FundingLedgerEntryV1.model_validate(row) for row in funding_rows
        ]
        if any(
            item.execution_target_id != target or item.source != "BROKER_ACTUAL"
            for item in funding_entries
        ):
            raise ValueError("perpetual funding ledger target/source mismatch")
        metadata_by_instrument = {
            str(item.get("instrumentId") or ""): item for item in metadata_rows
        }
        metadata = next(
            item
            for item in metadata_rows
            if str(item.get("instrumentId") or "") == instrument_id
        )
        aliases = {
            field.alias or name
            for name, field in InstrumentRefV1.model_fields.items()
        }
        instrument = InstrumentRefV1.model_validate(
            {key: value for key, value in metadata.items() if key in aliases}
        )
        all_envelopes = [
            MarketDataObjectEnvelopeV1.model_validate(item) for item in market_rows
        ]
        for item in all_envelopes:
            item_metadata = metadata_by_instrument.get(item.instrument_id)
            if (
                item.market_data_target_id != "okx-perpetual-demo-market-1"
                or item.source != "OKX"
                or not isinstance(item_metadata, Mapping)
                or item.metadata_hash != item_metadata.get("metadataHash")
            ):
                raise ValueError("perpetual market-data provenance mismatch")
        envelopes = [
            item for item in all_envelopes if item.instrument_id == instrument_id
        ]
        if {item.object_type for item in envelopes} != {
            "mark",
            "index",
            "funding",
        }:
            raise ValueError("perpetual market-data coverage is incomplete")
        data_available_at = {
            item.object_type: item.available_at for item in envelopes
        }
        parsed_risk_rows = [
            PerpetualPositionRiskV1.model_validate(item) for item in risk_rows
        ]
        if any(item.execution_target_id != target for item in parsed_risk_rows):
            raise ValueError("perpetual position-risk target mismatch")
        position_risk = next(
            (
                item
                for item in parsed_risk_rows
                if item.instrument_id == instrument_id
            ),
            None,
        )
        positions = reconciliation.get("positions")
        current_contracts = "0"
        if isinstance(positions, list):
            current = next(
                (
                    item
                    for item in positions
                    if isinstance(item, Mapping)
                    and str(item.get("instrumentId") or "") == instrument_id
                ),
                None,
            )
            if current is not None:
                current_contracts = canonical_decimal_string(
                    current.get("quantityDecimal") or "0"
                )
        native = (
            dataclass_to_payload(client.manifest()).get("capabilities", {}).get(
                "native", {}
            )
        )
        perpetual_policy = (
            native.get("perpetualPolicy") if isinstance(native, Mapping) else None
        )
        mode_matches = (
            isinstance(perpetual_policy, Mapping)
            and perpetual_policy.get("positionMode") == "ONE_WAY"
            and perpetual_policy.get("marginMode") == "ISOLATED"
            and str(perpetual_policy.get("fixedLeverage")) == "2"
            and native.get("paperOnly") is True
        )
        policy = PerpetualExecutionPolicyV1(
            schemaVersion="perpetual-execution-policy.v1",
            executionPolicyId="okx-demo-usdt-perpetual-isolated-2x-v1",
            executionTargetId=target,
            marketDataTargetId="okx-perpetual-demo-market-1",
            riskDomainId="crypto_perpetual_24x7",
            positionMode="ONE_WAY",
            marginMode="ISOLATED",
            leverageDecimal="2",
            settlementCurrency="USDT",
            allowedInstrumentIds=[
                "crypto-perpetual:BTC-USDT:USDT:OKX",
                "crypto-perpetual:ETH-USDT:USDT:OKX",
            ],
            orderTypes=["MARKET", "LIMIT"],
            timeInForce=["GTC", "IOC"],
            live=False,
        )
        decision = evaluate_perpetual_order_risk(
            policy=policy,
            instrument=instrument,
            side=request.side,
            quantity_decimal=quantity_decimal,
            reduce_only=bool(request.reduce_only),
            position_effect="CLOSE" if request.reduce_only else "OPEN",
            current_contracts_decimal=current_contracts,
            data_available_at=data_available_at,
            evaluated_at=datetime.now(timezone.utc),
            mode_matches=mode_matches,
            reconciliation_ready=(
                str(reconciliation.get("executionTargetId") or "") == target
            ),
            position_risk=position_risk,
        )
    except (StopIteration, TypeError, ValueError) as exc:
        raise BrokerError(
            "Perpetual risk inputs are invalid or incomplete"
        ) from exc
    if decision.decision == "BLOCK":
        raise BrokerError(
            "Perpetual risk gate blocked the order: "
            + ", ".join(decision.reasons)
        )

    return {"fundingEntries": [item.model_dump(by_alias=True, mode="json") for item in funding_entries]}
