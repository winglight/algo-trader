"""Phase 5 perpetual risk evaluator owned by the Risk service."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ati_shared_sdk.common.perpetual_risk import (
    PerpetualOrderRiskDecisionV1,
    evaluate_perpetual_order_risk,
)
from ati_shared_sdk.common.schemas import (
    InstrumentRefV1,
    MarketDataObjectEnvelopeV1,
    PerpetualExecutionPolicyV1,
    PerpetualPositionRiskV1,
)


POLICY_ID = "okx-demo-usdt-perpetual-isolated-2x-v1"
EXECUTION_TARGET_ID = "okx-perpetual-demo-paper-1"
MARKET_DATA_TARGET_ID = "okx-perpetual-demo-market-1"
INSTRUMENT_IDS = (
    "crypto-perpetual:BTC-USDT:USDT:OKX",
    "crypto-perpetual:ETH-USDT:USDT:OKX",
)


def phase5_perpetual_policy() -> PerpetualExecutionPolicyV1:
    return PerpetualExecutionPolicyV1(
        schemaVersion="perpetual-execution-policy.v1",
        executionPolicyId=POLICY_ID,
        executionTargetId=EXECUTION_TARGET_ID,
        marketDataTargetId=MARKET_DATA_TARGET_ID,
        riskDomainId="crypto_perpetual_24x7",
        positionMode="ONE_WAY",
        marginMode="ISOLATED",
        leverageDecimal="2",
        settlementCurrency="USDT",
        allowedInstrumentIds=list(INSTRUMENT_IDS),
        orderTypes=["MARKET", "LIMIT"],
        timeInForce=["GTC", "IOC"],
        live=False,
    )


class PerpetualRiskEvaluationRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    execution_policy_id: str = Field(alias="executionPolicyId")
    instrument: InstrumentRefV1
    side: Literal["BUY", "SELL"]
    quantity_decimal: str = Field(alias="quantityDecimal")
    reduce_only: bool = Field(alias="reduceOnly")
    position_effect: Literal["OPEN", "CLOSE", "AUTO"] = Field(
        alias="positionEffect"
    )
    current_contracts_decimal: str = Field(alias="currentContractsDecimal")
    market_data: list[MarketDataObjectEnvelopeV1] = Field(alias="marketData")
    mode_matches: bool = Field(alias="modeMatches")
    reconciliation_ready: bool = Field(alias="reconciliationReady")
    position_risk: PerpetualPositionRiskV1 | None = Field(
        default=None, alias="positionRisk"
    )
    evaluated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), alias="evaluatedAt"
    )

    @model_validator(mode="after")
    def _validate_scope(self) -> "PerpetualRiskEvaluationRequest":
        if self.execution_policy_id != POLICY_ID:
            raise ValueError("unapproved perpetual executionPolicyId")
        seen: set[str] = set()
        metadata_hashes: set[str] = set()
        for item in self.market_data:
            if item.instrument_id != self.instrument.instrument_id:
                raise ValueError("market data instrument mismatch")
            if item.market_data_target_id != MARKET_DATA_TARGET_ID:
                raise ValueError("market data target mismatch")
            if item.source != "OKX":
                raise ValueError("market data source mismatch")
            metadata_hashes.add(str(item.metadata_hash))
            if item.object_type in seen:
                raise ValueError("duplicate perpetual market data type")
            seen.add(item.object_type)
        if seen != {"mark", "index", "funding"}:
            raise ValueError("mark/index/funding market data is required")
        if len(metadata_hashes) != 1:
            raise ValueError("market data metadata hash mismatch")
        return self

    def evaluate(self) -> PerpetualOrderRiskDecisionV1:
        available = {item.object_type: item.available_at for item in self.market_data}
        return evaluate_perpetual_order_risk(
            policy=phase5_perpetual_policy(),
            instrument=self.instrument,
            side=self.side,
            quantity_decimal=self.quantity_decimal,
            reduce_only=self.reduce_only,
            position_effect=self.position_effect,
            current_contracts_decimal=self.current_contracts_decimal,
            data_available_at=available,
            evaluated_at=self.evaluated_at,
            mode_matches=self.mode_matches,
            reconciliation_ready=self.reconciliation_ready,
            position_risk=self.position_risk,
        )
