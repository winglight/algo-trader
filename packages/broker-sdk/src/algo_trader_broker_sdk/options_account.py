"""Exact broker account evidence. Account owns normalization and lot comparison."""

from dataclasses import dataclass, field
from datetime import date
from typing import Literal
import re

from .options import (
    BrokerOptionBinding, OptionContract, OptionDTO, OptionLifecycleEvent, OptionScope,
    check, decimal_wire, timestamp,
)

Permission = Literal["ALLOWED", "DENIED", "UNKNOWN"]
BPSemantics = Literal["OPTIONS_BUYING_POWER", "AVAILABLE_FUNDS", "UNKNOWN"]


def reference(value):
    check(bool(value.strip()) and len(value) <= 128, "Evidence reference must contain 1..128 characters")


@dataclass(frozen=True, slots=True)
class OptionAccountPermissions(OptionDTO):
    scope: OptionScope
    approval_status: Permission
    approval_level: str | None
    permitted_structures: tuple[str, ...]
    trading_entitlement: Permission
    data_entitlement: Permission
    lifecycle_support: Literal["SUPPORTED", "UNSUPPORTED", "UNKNOWN"]
    bp_semantics: BPSemantics
    observed_at: str
    expires_at: str
    source_ref: str
    reason_codes: tuple[str, ...]
    approval_authority: Literal["ACCOUNT_OBSERVATION", "ORDER_VALIDATION"] | None = field(default=None, metadata={"omit_if_none": True})
    trading_authority: Literal["ACCOUNT_OBSERVATION", "ORDER_VALIDATION"] | None = field(default=None, metadata={"omit_if_none": True})
    advisory_reason_codes: tuple[str, ...] | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        reference(self.source_ref)
        check(timestamp(self.observed_at) < timestamp(self.expires_at), "Account permissions must have bounded validity")
        check(self.approval_status == "ALLOWED" or not self.permitted_structures, "Unknown or denied permissions cannot enable structures")
        check(len(self.permitted_structures) <= 32 and len(set(self.permitted_structures)) == len(self.permitted_structures), "Invalid permitted structures")


@dataclass(frozen=True, slots=True)
class NativeBuyingPower(OptionDTO):
    name: str
    value: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        reference(self.name)
        decimal_wire(self.value)


@dataclass(frozen=True, slots=True)
class OptionAccountPosition(OptionDTO):
    contract: OptionContract
    binding: BrokerOptionBinding
    broker_position_ref: str
    signed_contracts: int
    raw_cost_value: str | None
    raw_cost_unit: Literal["PREMIUM_PER_UNIT", "CASH_PER_CONTRACT", "CASH_TOTAL", "UNKNOWN"]
    raw_ref: str
    raw_payload_hash: str
    broker_as_of: str
    received_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        reference(self.broker_position_ref)
        reference(self.raw_ref)
        check(bool(re.fullmatch(r"[0-9a-f]{64}", self.raw_payload_hash)), "Raw position payload hash is required")
        check(self.contract.canonical_id == self.binding.canonical_id, "Position binding changes economic identity")
        if self.raw_cost_value is not None:
            cost = decimal_wire(self.raw_cost_value)
            if self.raw_cost_unit in {"PREMIUM_PER_UNIT", "CASH_PER_CONTRACT"}:
                check(cost >= 0, "Per-unit carrying cost cannot be negative")
            if self.raw_cost_unit == "CASH_TOTAL":
                check((self.signed_contracts != 0 or cost == 0) and
                      (cost == 0 or (cost > 0 and self.signed_contracts > 0) or (cost < 0 and self.signed_contracts < 0)),
                      "Signed total carrying cost must agree with position direction")
        check(timestamp(self.broker_as_of) <= timestamp(self.received_at), "Position received before broker observation")


@dataclass(frozen=True, slots=True)
class UnresolvedOptionPosition(OptionDTO):
    broker_position_ref: str
    provider_contract_id: str
    asset_type: str
    signed_quantity: str
    raw_ref: str
    raw_payload_hash: str
    reason_codes: tuple[str, ...]

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for value in (self.broker_position_ref, self.provider_contract_id, self.asset_type, self.raw_ref):
            reference(value)
        decimal_wire(self.signed_quantity)
        check(bool(re.fullmatch(r"[0-9a-f]{64}", self.raw_payload_hash)), "Raw payload hash is required")
        check(bool(self.reason_codes), "Unresolved positions need explicit reasons")


@dataclass(frozen=True, slots=True)
class NativeOrderReference(OptionDTO):
    broker_order_session_key: str
    broker_order_id: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for value in (self.broker_order_session_key, self.broker_order_id):
            reference(value)
            check(value == value.strip(), "Native order identity cannot contain surrounding whitespace")


@dataclass(frozen=True, slots=True)
class NativeAccountFee(OptionDTO):
    source: str
    activity_id: str
    fee_subtype: str | None
    fee_cash: str
    currency: Literal["USD"]
    effective_at: str | None
    effective_date: str | None
    broker_execution_id: str | None
    raw_ref: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for value in (self.source, self.activity_id, self.raw_ref): reference(value)
        for value in (self.fee_subtype, self.broker_execution_id):
            if value is not None: reference(value)
        decimal_wire(self.fee_cash)
        check((self.effective_at is None) != (self.effective_date is None), "Fee requires an exact time or broker date")
        if self.effective_at is not None: timestamp(self.effective_at)
        if self.effective_date is not None:
            check(bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.effective_date)), "Invalid fee date")
            try:
                date.fromisoformat(self.effective_date)
            except ValueError:
                check(False, "Invalid fee date")


@dataclass(frozen=True, slots=True)
class NativeCashExecution(OptionDTO):
    source: str
    activity_id: str
    execution_id: str
    broker_order_id: str
    instrument_id: str
    symbol: str
    side: Literal["BUY", "SELL"]
    quantity: str
    price: str
    currency: Literal["USD"]
    effective_at: str
    activity_ref: str
    order_ref: str
    provider_id: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for value in (self.source, self.activity_id, self.execution_id, self.broker_order_id, self.instrument_id, self.symbol):
            reference(value)
        for value in (self.activity_ref, self.order_ref):
            check(bool(re.fullmatch(r"[0-9a-f]{64}", value)), "Cash execution needs retained native evidence")
        quantity = decimal_wire(self.quantity)
        check(quantity > 0 and quantity == quantity.to_integral_value() and decimal_wire(self.price) >= 0,
              "Cash execution must contain exact whole-share economics")
        timestamp(self.effective_at)


@dataclass(frozen=True, slots=True)
class NativeStockPosition(OptionDTO):
    instrument_id: str
    symbol: str
    signed_quantity: str
    currency: Literal["USD"]
    raw_ref: str
    broker_as_of: str
    received_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        reference(self.symbol)
        reference(self.instrument_id)
        check(all(self.instrument_id.partition(':')[::2]) and not any(char.isspace() for char in self.instrument_id),
              "Stock inventory needs an opaque namespaced asset identity")
        check(bool(re.fullmatch(r"[0-9a-f]{64}", self.raw_ref)), "Stock inventory needs retained native evidence")
        decimal_wire(self.signed_quantity)
        check(timestamp(self.broker_as_of) <= timestamp(self.received_at), "Stock received before observation")


@dataclass(frozen=True, slots=True)
class NativeStockInventory(OptionDTO):
    source: str
    positions: tuple[NativeStockPosition, ...]
    complete: bool
    reason_codes: tuple[str, ...]
    as_of: str
    received_at: str
    raw_ref: str
    provider_id: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(len(self.positions) <= 10000 and len({item.instrument_id for item in self.positions}) == len(self.positions),
              "Stock inventory must be bounded and net per native asset")
        check(len(self.reason_codes) <= 1000 and (not self.complete or not self.reason_codes),
              "Unresolved stock inventory cannot claim completeness")
        check(bool(re.fullmatch(r"[0-9a-f]{64}", self.raw_ref)), "Stock inventory needs its native collection")
        check(timestamp(self.as_of) <= timestamp(self.received_at), "Stock inventory received before observation")
        reference(self.source)
        if self.provider_id is not None:
            reference(self.provider_id)
        check(len({item.instrument_id.partition(":")[0] for item in self.positions}) <= 1, "Inventory cannot mix provider namespaces")
        for item in self.positions:
            check((self.provider_id is None or item.instrument_id.startswith(self.provider_id + ":")) and timestamp(item.received_at) <= timestamp(self.received_at)
                  and timestamp(item.broker_as_of) <= timestamp(self.as_of), "Stock position differs from enclosing inventory")


@dataclass(frozen=True, slots=True)
class OptionAccountState(OptionDTO):
    scope: OptionScope
    snapshot_id: str
    observed_at: str
    received_at: str
    currency: Literal["USD"]
    equity_cash: str
    cash_available: str
    option_buying_power: str | None
    raw_buying_power: tuple[NativeBuyingPower, ...]
    bp_semantics: BPSemantics
    source_checkpoint: str
    positions: tuple[OptionAccountPosition, ...]
    unresolved_positions: tuple[UnresolvedOptionPosition, ...]
    open_order_refs: tuple[NativeOrderReference, ...]
    activities: tuple[OptionLifecycleEvent, ...]
    positions_complete: bool
    orders_complete: bool
    executions_complete: bool
    lifecycle_complete: bool
    quality_reasons: tuple[str, ...]
    fees: tuple[NativeAccountFee, ...] = ()
    fees_complete: bool = False
    fee_quality_reasons: tuple[str, ...] = ()
    cash_executions: tuple[NativeCashExecution, ...] | None = field(default=None, metadata={"omit_if_none": True})
    stock_inventory: NativeStockInventory | None = field(default=None, metadata={"omit_if_none": True})
    advisory_quality_reasons: tuple[str, ...] | None = field(default=None, metadata={"omit_if_none": True})
    result_source: Literal["ALPACA_TRADE_UPDATES"] | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for value in (self.snapshot_id, self.source_checkpoint):
            reference(value)
        decimal_wire(self.equity_cash)
        decimal_wire(self.cash_available)
        if self.option_buying_power is not None:
            decimal_wire(self.option_buying_power)
        check(self.bp_semantics != "UNKNOWN" or self.option_buying_power is None, "Unknown native buying power cannot produce option BP")
        check(timestamp(self.observed_at) <= timestamp(self.received_at), "Account received before broker observation")
        if self.result_source == 'ALPACA_TRADE_UPDATES':
            check(not any((self.positions_complete, self.orders_complete, self.executions_complete,
                          self.lifecycle_complete, self.fees_complete)), 'Alpaca equity trading updates have no complete account snapshot')
        check(1 <= len(self.raw_buying_power) <= 100 and len({item.name for item in self.raw_buying_power}) == len(self.raw_buying_power), "Native BP fields must be present and unique")
        for rows in (self.positions, self.unresolved_positions, self.open_order_refs, self.activities, self.fees):
            check(len(rows) <= 10000, "Account evidence exceeds batch limit")
        check(len({item.contract.canonical_id for item in self.positions}) == len(self.positions), "Position facts must be net per contract")
        check(len(set(self.open_order_refs)) == len(self.open_order_refs), "Duplicate open order reference")
        for item in self.positions:
            check(item.binding.account_scope == self.scope.account and item.binding.environment == self.scope.environment, "Position account binding differs")
            check(timestamp(item.received_at) <= timestamp(self.received_at), "Position newer than enclosing account observation")
        for activity in self.activities:
            check(timestamp(activity.observed_at) <= timestamp(self.received_at), "Activity newer than enclosing account observation")
        cash = self.cash_executions or ()
        check(len(cash) <= 10000 and len({item.activity_id for item in cash}) == len(cash), "Duplicate or excessive cash activities")
        for item in cash:
            check(timestamp(item.effective_at) <= timestamp(self.observed_at), "Cash activity must precede account funds observation")
        if self.stock_inventory is not None:
            check(timestamp(self.stock_inventory.received_at) <= timestamp(self.received_at),
                  "Stock inventory is newer than enclosing account observation")
