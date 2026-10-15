"""In-process raw evidence callback; never a caller-supplied HTTP DTO.

Adapters capture the verified scope when a native record is received, before
queueing it. The async handler must complete only after durable persistence.
Neither delivery nor an empty queue proves reconciliation complete.
"""

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Literal

from .options import OptionDTO, OptionScope, QualificationResult, check, decimal_wire, positive, timestamp


@dataclass(frozen=True, slots=True)
class OptionRawEvent:
    scope: OptionScope
    source: str
    raw_payload: bytes = field(repr=False)
    native_event_id: str | None = None
    delivery: Literal['READ', 'PUSH'] = 'READ'

    def __post_init__(self):
        check(type(self.delivery) is str and self.delivery in {'READ', 'PUSH'}, 'Raw event delivery must identify a read or native push')
        check(type(self.scope) is OptionScope, "Raw evidence requires a verified option scope")
        check(type(self.source) is str and 0 < len(self.source) <= 128 and self.source.strip() == self.source,
              "Raw evidence source is required")
        check(type(self.raw_payload) is bytes and 0 < len(self.raw_payload) <= 8 * 1024 * 1024,
              "Raw evidence must contain at most 8 MiB of native bytes")
        check(self.native_event_id is None or (type(self.native_event_id) is str
              and 0 < len(self.native_event_id) <= 128 and self.native_event_id.strip() == self.native_event_id),
              "Invalid native event identity")


OptionEventHandler = Callable[[OptionRawEvent], Awaitable[None]]

# Resolver is Runner-owned and reads retained qualification evidence, never a
# symbol heuristic or an implicit current account. Decoders perform no I/O to
# the broker and may interpret historical scopes after reconnect.
OptionContractResolver = Callable[[str, str], Awaitable[QualificationResult]]
OptionOrderResolver = Callable[[str], Awaitable[OptionRawEvent]]


@dataclass(frozen=True, slots=True)
class OptionNativeOrderQuery(OptionScope):
    order_id: str

    def __post_init__(self):
        OptionScope.__post_init__(self)
        check(0 < len(self.order_id) <= 128 and self.order_id.strip() == self.order_id, "Invalid native order query")


@dataclass(frozen=True, slots=True)
class OptionNonOptionActivity(OptionDTO):
    scope: OptionScope
    order_id: str
    local_symbol: str
    asset_class: Literal["us_equity"]

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(0 < len(value) <= 128 and value.strip() == value for value in (self.order_id, self.local_symbol)), "Invalid non-option proof")


@dataclass(frozen=True, slots=True)
class OptionNativeLeg(OptionDTO):
    order_id: str
    contract_id: str
    side: Literal["BUY", "SELL"]
    multiplier: int

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(0 < len(self.order_id) <= 128 and self.order_id.strip() == self.order_id, "Invalid native order ID")
        import re
        check(bool(re.fullmatch(r"opt_[0-9a-f]{64}", self.contract_id)), "Invalid economic identity")
        positive(self.multiplier, "multiplier")


@dataclass(frozen=True, slots=True)
class OptionExecutionOrigin(OptionDTO):
    source: str
    order_id: str
    native_contract_id: str
    local_symbol: str
    provider_id: str | None = field(default=None, metadata={"omit_if_none": True})
    order_namespace: str | None = field(default=None, metadata={"omit_if_none": True})
    match_candidate: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for value in (self.source, self.order_id, self.native_contract_id, self.local_symbol):
            check(type(value) is str and 0 < len(value) <= 128 and value.strip() == value, "Invalid execution origin reference")
        for value in (self.provider_id, self.order_namespace, self.match_candidate):
            check(value is None or (type(value) is str and 0 < len(value) <= 128 and value.strip() == value),
                  "Invalid declared execution identity")


@dataclass(frozen=True, slots=True)
class OptionNativeOrderIdentity(OptionDTO):
    """Nonfinancial identity notice; no acknowledged status or quantities."""
    scope: OptionScope
    provider_id: str
    order_id: str
    session_key: str
    client_order_ref: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(type(value) is str and 0 < len(value) <= 128 and value.strip() == value
                  for value in (self.provider_id,self.order_id,self.session_key,self.client_order_ref)), "Invalid native identity reference")
        check(len(self.client_order_ref) <= 48, "Native client order reference is too long")


@dataclass(frozen=True, slots=True)
class OptionExecutionRevision(OptionDTO):
    """Native revision authority; the full delivered execution ID stays intact."""
    source: str
    original_execution_id: str
    revision: int
    provider_id: str | None = field(default=None, metadata={"omit_if_none": True})
    order_namespace: str | None = field(default=None, metadata={"omit_if_none": True})
    native_execution_id: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        positive(self.revision, "revision")
        for value in (self.source, self.original_execution_id):
            check(type(value) is str and 0 < len(value) <= 128 and value.strip() == value, "Invalid native revision reference")
        for value in (self.provider_id, self.order_namespace, self.native_execution_id):
            check(value is None or (type(value) is str and 0 < len(value) <= 128 and value.strip() == value),
                  "Invalid declared revision identity")

    def check_native_id(self, native_id):
        check(bool(self.provider_id and self.order_namespace and self.native_execution_id),
              "Native revision requires an adapter declaration")
        check(native_id == self.native_execution_id, "Native revision changed its delivered execution ID")


@dataclass(frozen=True, slots=True)
class OptionNativeExecution(OptionDTO):
    order_id: str
    execution_id: str
    contracts: int
    price: str
    effective_at: str
    origin: OptionExecutionOrigin | None = None
    revision: OptionExecutionRevision | None = None

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(0 < len(value) <= 128 and value.strip() == value for value in (self.order_id, self.execution_id)), "Invalid native execution reference")
        positive(self.contracts, "contracts")
        decimal_wire(self.price, nonnegative=True)
        timestamp(self.effective_at)
        check(self.origin is None or self.origin.order_id == self.order_id, "Execution origin changed its native leg")
        check(self.origin is None or self.revision is None, "Execution sources cannot mix revision authorities")
        if self.revision is not None:
            self.revision.check_native_id(self.execution_id)


@dataclass(frozen=True, slots=True)
class OptionNativeFee(OptionDTO):
    order_id: str
    execution_id: str
    fee_cash: str
    currency: Literal["USD"]
    effective_at: str
    revision: OptionExecutionRevision | None = None

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(0 < len(value) <= 128 and value.strip() == value for value in (self.order_id, self.execution_id)),
              "Invalid native commission reference")
        decimal_wire(self.fee_cash)
        timestamp(self.effective_at)
        if self.revision is not None:
            self.revision.check_native_id(self.execution_id)


@dataclass(frozen=True, slots=True)
class OptionNativeInterpretation(OptionDTO):
    scope: OptionScope
    order_id: str
    client_order_ref: str | None
    session_key: str
    status: Literal["ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "CANCELED", "REJECTED", "EXPIRED"] | None
    effective_at: str
    legs: tuple[OptionNativeLeg, ...]
    executions: tuple[OptionNativeExecution, ...]
    status_contract_id: str | None = None
    fees: tuple[OptionNativeFee, ...] = ()

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(0 < len(value) <= 128 and value.strip() == value for value in (self.order_id, self.session_key)), "Invalid native order namespace")
        check(self.client_order_ref is None or (0 < len(self.client_order_ref) <= 48 and self.client_order_ref.strip() == self.client_order_ref), "Invalid native client reference")
        timestamp(self.effective_at)
        check(len(self.legs) <= 4 and len(self.executions) <= 4, "Native frame exceeds option leg bound")
        check(len({leg.order_id for leg in self.legs}) == len(self.legs), "Duplicate native leg order")
        check(len({leg.contract_id for leg in self.legs}) == len(self.legs), "Duplicate native economic leg")
        ids = {leg.order_id for leg in self.legs}
        check(all(execution.order_id in ids for execution in self.executions), "Execution lacks a proven native leg")
        check(len({(execution.order_id, execution.execution_id) for execution in self.executions}) == len(self.executions), "Duplicate native execution component")
        check(len(self.fees) <= 4 and all(fee.order_id in ids for fee in self.fees), "Fee lacks a proven native leg")
        check(len({(fee.order_id, fee.execution_id) for fee in self.fees}) == len(self.fees), "Duplicate native fee component")
        check(all(item.revision is None or item.revision.order_namespace == self.session_key for item in self.executions + self.fees),
              "Native revision authority requires its declared order namespace")
        # The scoped parent identity is itself a supported LINK fact. A replay
        # need not invent financial status when a completed order omits totals.
        check(self.client_order_ref is not None or self.status is not None or bool(self.executions) or bool(self.fees),
              "Native frame has no supported fact")
        check(self.status_contract_id is None or (self.status is not None and any(
            leg.order_id == self.order_id and leg.contract_id == self.status_contract_id for leg in self.legs)),
            "Child status requires its exact native order and economic contract")
