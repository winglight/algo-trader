"""Deterministic linear-perpetual economics for simulation and backtest parity."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ati_shared_sdk.common.schemas import (
    FundingLedgerEntryV1,
    canonical_decimal_string,
    expected_linear_funding_amount,
)


class PerpetualEconomicEvent(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    event_time: datetime = Field(alias="eventTime")
    mark_price_decimal: str = Field(alias="markPriceDecimal")
    funding_rate_decimal: str | None = Field(default=None, alias="fundingRateDecimal")

    @field_validator("mark_price_decimal", "funding_rate_decimal", mode="before")
    @classmethod
    def _decimal(cls, value: Any) -> str | None:
        return None if value is None else canonical_decimal_string(value)


class PerpetualEconomicRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source: Literal["SIMULATION", "BACKTEST"]
    run_id: str = Field(alias="runId")
    account_id: str = Field(alias="accountId")
    execution_target_id: str = Field(alias="executionTargetId")
    instrument_id: str = Field(alias="instrumentId")
    position_group_id: str = Field(alias="positionGroupId")
    signed_contracts_decimal: str = Field(alias="signedContractsDecimal")
    contract_multiplier_decimal: str = Field(alias="contractMultiplierDecimal")
    average_entry_price_decimal: str = Field(alias="averageEntryPriceDecimal")
    collateral_decimal: str = Field(alias="collateralDecimal")
    maintenance_margin_decimal: str = Field(alias="maintenanceMarginDecimal")
    liquidation_price_decimal: str = Field(alias="liquidationPriceDecimal")
    entry_fee_decimal: str = Field(default="0", alias="entryFeeDecimal")
    events: list[PerpetualEconomicEvent] = Field(min_length=1)

    @field_validator(
        "signed_contracts_decimal",
        "contract_multiplier_decimal",
        "average_entry_price_decimal",
        "collateral_decimal",
        "maintenance_margin_decimal",
        "liquidation_price_decimal",
        "entry_fee_decimal",
        mode="before",
    )
    @classmethod
    def _decimal(cls, value: Any) -> str:
        return canonical_decimal_string(value)


def evaluate_perpetual_economics(
    request: PerpetualEconomicRequest,
) -> dict[str, Any]:
    contracts = Decimal(request.signed_contracts_decimal)
    multiplier = Decimal(request.contract_multiplier_decimal)
    entry = Decimal(request.average_entry_price_decimal)
    maintenance = Decimal(request.maintenance_margin_decimal)
    liquidation_price = Decimal(request.liquidation_price_decimal)
    equity_base = Decimal(request.collateral_decimal) - abs(
        Decimal(request.entry_fee_decimal)
    )
    funding_total = Decimal(0)
    ledger: list[dict[str, Any]] = []
    timeline: list[dict[str, Any]] = []
    liquidated_at: str | None = None
    last_unrealized = Decimal(0)
    ordered_events = sorted(request.events, key=lambda item: item.event_time)
    for index, event in enumerate(ordered_events):
        mark = Decimal(event.mark_price_decimal)
        mark_notional = abs(contracts * multiplier) * mark
        if event.funding_rate_decimal is not None:
            amount = Decimal(
                expected_linear_funding_amount(
                    signed_contracts_decimal=contracts,
                    mark_notional_decimal=mark_notional,
                    funding_rate_decimal=event.funding_rate_decimal,
                )
            )
            funding_total += amount
            event_time = event.event_time.isoformat().replace("+00:00", "Z")
            digest = sha256(
                f"{request.run_id}:{request.instrument_id}:{index}:{event_time}".encode()
            ).hexdigest()[:24]
            entry_model = FundingLedgerEntryV1(
                schemaVersion="funding-ledger-entry.v1",
                fundingEntryId=f"funding:{request.source.lower()}:{digest}",
                brokerLedgerId=f"{request.source.lower()}:{digest}",
                accountId=request.account_id,
                executionTargetId=request.execution_target_id,
                instrumentId=request.instrument_id,
                positionGroupId=request.position_group_id,
                signedContractsDecimal=request.signed_contracts_decimal,
                markNotionalDecimal=mark_notional,
                fundingRateDecimal=event.funding_rate_decimal,
                amountDecimal=amount,
                currency="USDT",
                source=request.source,
                eventTime=event.event_time,
                availableAt=event.event_time,
                reconciledAt=event.event_time,
            )
            ledger.append(entry_model.model_dump(by_alias=True, mode="json"))
        last_unrealized = contracts * multiplier * (mark - entry)
        equity = equity_base + funding_total + last_unrealized
        crossed_broker_liquidation = (
            contracts > 0 and mark <= liquidation_price
        ) or (contracts < 0 and mark >= liquidation_price)
        maintenance_breached = equity <= maintenance
        event_time = event.event_time.isoformat().replace("+00:00", "Z")
        timeline.append(
            {
                "eventTime": event_time,
                "markPriceDecimal": canonical_decimal_string(mark),
                "unrealizedPnlDecimal": canonical_decimal_string(last_unrealized),
                "fundingTotalDecimal": canonical_decimal_string(funding_total),
                "equityDecimal": canonical_decimal_string(equity),
                "liquidated": crossed_broker_liquidation or maintenance_breached,
            }
        )
        if crossed_broker_liquidation or maintenance_breached:
            liquidated_at = event_time
            break
    final_equity = equity_base + funding_total + last_unrealized
    return {
        "schemaVersion": "perpetual-economic-result.v1",
        "source": request.source,
        "runId": request.run_id,
        "instrumentId": request.instrument_id,
        "fundingLedger": ledger,
        "fundingTotalDecimal": canonical_decimal_string(funding_total),
        "unrealizedPnlDecimal": canonical_decimal_string(last_unrealized),
        "finalEquityDecimal": canonical_decimal_string(final_equity),
        "liquidated": liquidated_at is not None,
        "liquidatedAt": liquidated_at,
        "timeline": timeline,
    }
