"""Scoped evidence and cancellation for the original admitted cash stock order."""

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal, Protocol

from .options import OptionDTO, OptionScope, check, decimal_wire, timestamp
from .options_account import reference
from .submission_gate import SubmissionGate


@dataclass(frozen=True, slots=True)
class CashStockQualification(OptionDTO):
    provider_id: str
    instrument_id: str
    symbol: str
    currency: Literal["USD"]
    quantity_step: str
    price_step: str
    raw_hash: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for value in (self.provider_id, self.instrument_id, self.symbol):
            reference(value)
        check(self.instrument_id.startswith(self.provider_id + ':'), "Instrument belongs to another provider")
        check(decimal_wire(self.quantity_step) > 0 and decimal_wire(self.price_step) > 0,
              "Qualified increments must be positive")
        check(len(self.raw_hash) == 64 and all(c in '0123456789abcdef' for c in self.raw_hash),
              "Native qualification requires its source hash")


@dataclass(frozen=True, slots=True)
class CashOrderQuery(OptionScope):
    client_order_id: str
    broker_order_id: str | None
    instrument_id: str
    symbol: str
    side: Literal["BUY", "SELL"]
    quantity: str
    limit_price: str
    tif: Literal["DAY", "GTC"]

    def __post_init__(self):
        OptionScope.__post_init__(self)
        for value in (self.client_order_id, self.instrument_id, self.symbol):
            reference(value)
        if self.broker_order_id is not None:
            reference(self.broker_order_id)
        quantity = decimal_wire(self.quantity)
        check(quantity > 0 and quantity == quantity.to_integral_value(), "Cash order control requires whole shares")
        check(decimal_wire(self.limit_price) > 0, "Cash order control requires its original limit")


@dataclass(frozen=True, slots=True)
class CashOrderState(OptionDTO):
    query: CashOrderQuery
    broker_order_id: str
    status: Literal["WORKING", "CANCEL_PENDING", "CANCELLED", "EXPIRED", "REJECTED", "FILLED", "UNKNOWN"]
    filled_quantity: str | None
    raw_hash: str
    observed_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        reference(self.broker_order_id)
        check(len(self.raw_hash) == 64 and all(c in "0123456789abcdef" for c in self.raw_hash), "Original evidence hash is required")
        if self.filled_quantity is not None:
            filled = decimal_wire(self.filled_quantity, nonnegative=True)
            check(filled == filled.to_integral_value(), "Native cash execution quantity must be whole shares")
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class CashOrderEvidence:
    state: CashOrderState
    raw_payload: bytes = field(repr=False)

    def __post_init__(self):
        check(type(self.state) is CashOrderState and type(self.raw_payload) is bytes
              and 0 < len(self.raw_payload) <= 8 * 1024 * 1024
              and sha256(self.raw_payload).hexdigest() == self.state.raw_hash,
              "Cash order evidence must retain its exact native bytes")


class BrokerCashControlExtension(Protocol):
    cash_order_control_version: int

    async def read_cash_order(self, request: CashOrderQuery) -> CashOrderEvidence: ...
    async def cancel_cash_order_guarded(self, request: CashOrderQuery, gate: SubmissionGate) -> str: ...
