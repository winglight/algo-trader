"""Native perpetual policy, sources and final admission owned by Runner."""
from datetime import datetime, timezone
from typing import Any, Mapping
from algo_trader_broker_sdk import dataclass_to_payload
from ati_shared_sdk.common.broker.errors import BrokerError
from ati_shared_sdk.common.perpetual_risk import evaluate_perpetual_order_risk
from ati_shared_sdk.common.schemas import (FundingLedgerEntryV1, InstrumentRefV1,
    MarketDataObjectEnvelopeV1, PerpetualExecutionPolicyV1, PerpetualPositionRiskV1,
)


async def prepare_perpetual_order(client, request, target, *, include_funding: bool = True):
    instrument_id, quantity_decimal = request.instrument_id, request.quantity_decimal
    manifest = dataclass_to_payload(client.manifest())
    native = manifest.get("capabilities", {}).get("native", {})
    perpetual_policy = native.get("perpetualPolicy") if isinstance(native, Mapping) else None
    live = manifest.get("environment") == "LIVE"
    market_targets = native.get("marketDataTargets", {}) if isinstance(native, Mapping) else {}
    market_target = market_targets.get("CRYPTO_PERPETUAL") if isinstance(market_targets, Mapping) else None
    if not market_target:
        raise BrokerError("Perpetual market-data target is unavailable")
    ledger_unavailable = (
        isinstance(perpetual_policy, Mapping)
        and perpetual_policy.get("fundingLedgerCoverage") == "unavailable"
    )
    read_funding = include_funding and not request.reduce_only and not ledger_unavailable
    required_methods = ("market_metadata_v2", "market_data_objects_v1", "position_risk_v1")
    if read_funding:
        required_methods += ("funding_ledger_v1",)
    if any(not callable(getattr(client, name, None)) for name in required_methods):
        raise BrokerError(
            "Perpetual risk inputs are unavailable from Broker Runner"
        )
    try:
        metadata_rows = await client.market_metadata_v2(target)
        market_rows = await client.market_data_objects_v1(market_target)
        risk_rows = await client.position_risk_v1(target)
        funding_rows = await client.funding_ledger_v1(target) if read_funding else []
        funding_entries = [
            FundingLedgerEntryV1.model_validate(row) for row in funding_rows
        ]
        metadata_by_instrument = {
            str(item.get("instrumentId") or ""): item for item in metadata_rows
        }
        if any(
            item.execution_target_id != target
            or item.source != "BROKER_ACTUAL"
            or item.instrument_id not in metadata_by_instrument
            or item.currency != metadata_by_instrument[item.instrument_id].get("settlementCurrency")
            for item in funding_entries
        ):
            raise ValueError("perpetual funding ledger market/target mismatch")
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
                item.market_data_target_id != market_target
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
        current_contracts = position_risk.signed_contracts_decimal if position_risk is not None else "0"
        leverage = str((perpetual_policy or {}).get("fixedLeverage") or "")
        mode_matches = (
            isinstance(perpetual_policy, Mapping)
            and perpetual_policy.get("positionMode") == "ONE_WAY"
            and perpetual_policy.get("marginMode") == "ISOLATED"
            and (live or leverage == "2")
            and (position_risk is None or position_risk.leverage_decimal == leverage)
            and native.get("paperOnly") is (not live)
        )
        policy = PerpetualExecutionPolicyV1(
            schemaVersion="perpetual-execution-policy.v1",
            executionPolicyId=f"okx-{'live' if live else 'demo'}-{instrument.settlement_currency.lower()}-perpetual-isolated-{leverage}x-v1",
            executionTargetId=target,
            marketDataTargetId=market_target,
            riskDomainId="crypto_perpetual_24x7",
            positionMode="ONE_WAY",
            marginMode="ISOLATED",
            leverageDecimal=leverage,
            settlementCurrency=instrument.settlement_currency,
            allowedInstrumentIds=[instrument.instrument_id],
            orderTypes=["MARKET", "LIMIT"],
            timeInForce=["GTC", "IOC"],
            live=live,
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
            reconciliation_ready=bool(client.connection_state_snapshot().connected),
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

    coverage = "unavailable" if ledger_unavailable else "not_requested"
    if read_funding:
        coverage = "broker_observed"
    return {
        "fundingEntries": [item.model_dump(by_alias=True, mode="json") for item in funding_entries],
        "fundingLedgerCoverage": coverage,
        **({"executionPolicy": policy.model_dump(by_alias=True, mode="json")} if live else {}),
    }
