"""Dependency-free options/1.0 transport DTOs for the existing adapters.

This wire is deliberately distinct from the shared SDK's research/execution
domain. Only Orders' BrokerRunnerClient converts a domain command into it.
"""

from __future__ import annotations

from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache, reduce
from math import gcd
import re
import types
from typing import Literal, Union, get_args, get_origin, get_type_hints

from .errors import BrokerContractError


def check(condition: bool, message: str) -> None:
    if not condition:
        raise BrokerContractError(message)


def decimal_wire(value: str, *, nonnegative: bool = False) -> Decimal:
    check(type(value) is str and bool(re.fullmatch(r"-?(0|[1-9][0-9]*)(\.[0-9]{1,12})?", value)), "Expected a decimal string with at most 12 places")
    result = Decimal(value)
    check(result.copy_abs() < Decimal("1e53"), "Decimal exceeds DECIMAL(65,12)")
    check(not nonnegative or result >= 0, "Expected a nonnegative decimal")
    canonical = value.rstrip("0").rstrip(".") if "." in value else value
    canonical = "0" if result == 0 else canonical
    check(value == canonical, "Decimal wire must be canonical")
    return result


def timestamp(value: str) -> datetime:
    check(type(value) is str and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value)), "Expected UTC RFC3339 timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BrokerContractError("Invalid timestamp") from exc


def positive(value: int, field: str) -> None:
    check(type(value) is int and 0 < value <= 2**53 - 1, f"{field} must be a positive integer")


@lru_cache(maxsize=None)
def _hints(cls):
    return get_type_hints(cls)


def _decode(annotation, value, *, wire: bool):
    origin, args = get_origin(annotation), get_args(annotation)
    if origin in (Union, types.UnionType):
        for member in args:
            try:
                return _decode(member, value, wire=wire)
            except BrokerContractError:
                pass
        raise BrokerContractError("Value does not match an allowed union type")
    if origin is Literal:
        check(any(type(value) is type(allowed) and value == allowed for allowed in args), f"Invalid literal: expected {args}")
        return value
    if origin is tuple:
        check(type(value) is (list if wire else tuple), "Expected a JSON array" if wire else "Expected a tuple")
        return tuple(_decode(args[0], child, wire=wire) for child in value)
    if is_dataclass(annotation):
        if not wire:
            check(type(value) is annotation, f"Expected {annotation.__name__}")
            value.__post_init__()
            return value
        return option_from_payload(annotation, value)
    check(type(value) is annotation, f"Expected {getattr(annotation, '__name__', annotation)}")
    if annotation is int:
        check(abs(value) <= 2**53 - 1, "Integer exceeds interoperable JSON range")
    return value


def option_from_payload(cls, payload):
    """Strict, recursive decoder. Never use the permissive legacy decoder here."""
    check(is_dataclass(cls), "Options parser requires a dataclass")
    check(type(payload) is dict, "Expected an options JSON object")
    declared = {field.name: field for field in fields(cls)}
    check(not set(payload) - set(declared), f"Unknown option fields: {sorted(set(payload) - set(declared))}")
    missing = [name for name, field in declared.items() if name not in payload and field.default is MISSING and field.default_factory is MISSING]
    check(not missing, f"Missing option fields: {missing}")
    return cls(**{name: _decode(_hints(cls)[name], value, wire=True) for name, value in payload.items()})


@dataclass(frozen=True, slots=True)
class OptionDTO:
    def __post_init__(self):
        for item in fields(self):
            _decode(_hints(type(self))[item.name], getattr(self, item.name), wire=False)


@dataclass(frozen=True, slots=True)
class OptionScope(OptionDTO):
    protocol_version: Literal["options/1.0"]
    execution_target: str
    profile_id: str
    expected_generation: int
    account: str
    environment: Literal["paper", "live"]

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(re.fullmatch(r"[0-9a-f]{64}", self.execution_target)), "execution_target must be a stable account hash")
        check(bool(self.profile_id.strip()) and bool(self.account.strip()), "Explicit profile and account are required")
        positive(self.expected_generation, "expected_generation")


@dataclass(frozen=True, slots=True)
class OptionContextRequest(OptionDTO):
    """Explicit control-plane selection used to obtain the current scope."""
    protocol_version: Literal["options/1.0"]
    broker: str
    environment: Literal["paper", "live"]
    profile_id: str
    profile_account_id: str
    profile_revision: int

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}",self.broker)), "Invalid provider identity")
        check(bool(self.profile_id.strip()) and bool(self.profile_account_id.strip()), "Context discovery requires explicit verified profile and account selection")
        positive(self.profile_revision, "profile_revision")


@dataclass(frozen=True, slots=True)
class OptionConnectionContext(OptionDTO):
    scope: OptionScope
    broker: str
    profile_account_id: str
    profile_revision: int
    connection_id: str
    observed_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}",self.broker)), "Invalid provider identity")
        positive(self.profile_revision, "profile_revision")
        check(bool(self.profile_account_id.strip()), "Verified profile account is required")
        check(bool(re.fullmatch(r"[0-9a-f]{64}", self.connection_id)), "Connection ID must be a hash")
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class OptionVerifiedAccount(OptionDTO):
    """Runner-to-adapter binding only; never accepted as an HTTP request body."""
    scope: OptionScope
    broker: str
    native_account_ref: str = field(repr=False)

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}",self.broker)), "Invalid provider identity")
        check(bool(self.native_account_ref.strip()), "Native account must be independently verified by Runner")


@dataclass(frozen=True, slots=True)
class OptionContractKey(OptionDTO):
    underlying: str
    expiry: str
    right: Literal["C", "P"]
    strike: str
    currency: str
    multiplier: int
    exercise_style: Literal["AMERICAN", "EUROPEAN"]
    settlement: Literal["PHYSICAL", "CASH"]
    deliverable_id: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(self.underlying.strip()) and bool(self.deliverable_id.strip()), "Complete economic identity is required")
        check(bool(re.fullmatch(r"[A-Z]{3}", self.currency)), "Currency must be ISO 4217")
        check(bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.expiry)), "Expiry must be a date")
        try:
            date.fromisoformat(self.expiry)
        except ValueError as exc:
            raise BrokerContractError("Invalid expiry") from exc
        check(decimal_wire(self.strike) > 0, "Strike must be positive")
        positive(self.multiplier, "multiplier")


def option_contract_id(key: OptionContractKey) -> str:
    """V9.2 identity for fixed ASCII field names and string/integer values."""
    import hashlib
    import json
    check(type(key) is OptionContractKey, "Economic identity requires an exact contract key")
    key.__post_init__()
    body = {field.name: getattr(key, field.name) for field in fields(key)}
    return "opt_" + hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class OptionContract(OptionDTO):
    canonical_id: str
    key: OptionContractKey
    last_trade_at: str | None
    exercise_cutoff_at: str | None
    calendar_version: str | None
    status: Literal["ACTIVE", "INACTIVE", "UNKNOWN"]

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(re.fullmatch(r"opt_[0-9a-f]{64}", self.canonical_id)), "Invalid canonical contract ID")
        for value in (self.last_trade_at, self.exercise_cutoff_at):
            if value is not None:
                timestamp(value)


@dataclass(frozen=True, slots=True)
class BrokerOptionBinding(OptionDTO):
    adapter_id: str
    adapter_version: str
    environment: Literal["paper", "live"]
    account_scope: str
    canonical_id: str
    broker_contract_id: str
    local_symbol: str
    exchange: str | None
    qualified_at: str
    metadata_version: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for name in ("adapter_id", "adapter_version", "account_scope", "broker_contract_id", "local_symbol", "metadata_version"):
            check(bool(getattr(self, name).strip()), f"{name} is required")
        check(bool(re.fullmatch(r"opt_[0-9a-f]{64}", self.canonical_id)), "Invalid binding canonical ID")
        timestamp(self.qualified_at)


@dataclass(frozen=True, slots=True)
class OptionLegIntent(OptionDTO):
    leg_id: str
    binding: BrokerOptionBinding
    side: Literal["BUY", "SELL"]
    position_effect: Literal["OPEN", "CLOSE"]
    ratio: int

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(self.leg_id.strip()), "leg_id is required")
        positive(self.ratio, "ratio")
        check(self.ratio <= 100, "Ratio exceeds options/1.0 maximum")


@dataclass(frozen=True, slots=True)
class OptionExecutionRequest(OptionScope):
    command_id: str
    client_order_id: str
    plan_hash: str
    authorization_ref: str
    quote_snapshot_ref: str
    valid_until: str
    capability_revision: str
    groups: int
    order_type: Literal["LMT"]
    signed_limit: str
    tif: Literal["DAY"]
    max_slippage: str
    legs: tuple[OptionLegIntent, ...]
    outside_rth: Literal[True] | None = field(default=None, kw_only=True, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionScope.__post_init__(self)
        for name in ("command_id", "client_order_id", "authorization_ref", "quote_snapshot_ref", "capability_revision"):
            check(bool(getattr(self, name).strip()), f"{name} is required")
        check(len(self.client_order_id) <= 48, "client_order_id exceeds cross-broker policy")
        check(bool(re.fullmatch(r"[0-9a-f]{64}", self.plan_hash)), "Invalid plan hash")
        positive(self.groups, "groups")
        decimal_wire(self.signed_limit)
        decimal_wire(self.max_slippage, nonnegative=True)
        timestamp(self.valid_until)
        check(1 <= len(self.legs) <= 4, "Expected one to four option legs")
        if self.outside_rth:
            check(len(self.legs) == 1 and self.legs[0].binding.adapter_id == "ibkr_paper",
                  "Extended execution requires the IB single-option route")
        check(len({leg.leg_id for leg in self.legs}) == len(self.legs), "Duplicate leg ID")
        check(len({leg.binding.canonical_id for leg in self.legs}) == len(self.legs), "Duplicate economic contract")
        check(len({leg.binding.broker_contract_id for leg in self.legs}) == len(self.legs), "Duplicate broker contract")
        check(reduce(gcd, (leg.ratio for leg in self.legs)) == 1, "RATIO_NOT_NORMALIZED")
        check(len({leg.position_effect for leg in self.legs}) == 1, "Mixed open/close is not supported")
        check(len({(leg.binding.adapter_id, leg.binding.adapter_version) for leg in self.legs}) == 1, "Bindings must use one adapter version")
        for leg in self.legs:
            check(leg.binding.environment == self.environment and leg.binding.account_scope == self.account,
                  "Binding does not match execution account/environment")
        if len(self.legs) == 1:
            price = decimal_wire(self.signed_limit)
            check(price >= 0 if self.legs[0].side == "BUY" else price <= 0, "Single-leg side and signed limit disagree")


@dataclass(frozen=True, slots=True)
class OptionContractQuery(OptionScope):
    underlying: str
    expiry_from: str
    expiry_to: str
    right: Literal["C", "P"] | None
    strike_min: str | None
    strike_max: str | None
    cursor: str | None
    limit: int
    expirations_only: bool | None = field(default=None, metadata={"omit_if_none": True})
    strike_center: str | None = field(default=None, metadata={"omit_if_none": True})
    strike_page: int | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionScope.__post_init__(self)
        check(bool(self.underlying.strip()), "Underlying is required")
        try:
            check(date.fromisoformat(self.expiry_from) <= date.fromisoformat(self.expiry_to), "Expiry bounds are reversed")
        except ValueError as exc:
            raise BrokerContractError("Invalid expiry bounds") from exc
        check(1 <= self.limit <= 200, "Contract query limit must be in [1,200]")
        for value in (self.strike_min, self.strike_max):
            if value is not None:
                check(decimal_wire(value) > 0, "Strike bounds must be positive")
        if self.strike_min is not None and self.strike_max is not None:
            check(Decimal(self.strike_min) <= Decimal(self.strike_max), "Strike bounds are reversed")
        if self.expirations_only:
            check(self.cursor is None and self.strike_center is None and self.right is None
                  and self.strike_min is None and self.strike_max is None, "Expiration discovery takes only date bounds")
        if self.strike_center is not None:
            check(self.expiry_from == self.expiry_to and decimal_wire(self.strike_center) > 0,
                  "Strike-priority paging requires a positive reference and exactly one expiration")
        if self.strike_page is not None:
            check(self.strike_center is not None and self.cursor is None and 0 <= self.strike_page <= 2500,
                  "Indexed strike pages require a reference and cannot also use a cursor")


@dataclass(frozen=True, slots=True)
class QualificationRequest(OptionScope):
    contracts: tuple[OptionContract, ...]

    def __post_init__(self):
        OptionScope.__post_init__(self)
        check(1 <= len(self.contracts) <= 100, "Qualification batch must contain 1..100 contracts")
        check(len({contract.canonical_id for contract in self.contracts}) == len(self.contracts), "Duplicate qualification identity")


@dataclass(frozen=True, slots=True)
class SnapshotRequest(OptionScope):
    bindings: tuple[BrokerOptionBinding, ...]
    feed: str
    purpose: Literal["RESEARCH", "ENTRY", "PROTECTION"]
    max_age_ms: int
    max_leg_skew_ms: int
    prefer_closed_reference: bool | None = field(default=None, kw_only=True, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionScope.__post_init__(self)
        check(1 <= len(self.bindings) <= 100, "Snapshot requires 1..100 bound contracts")
        check(bool(self.feed.strip()), "Explicit feed is required")
        positive(self.max_age_ms, "max_age_ms")
        check(self.max_leg_skew_ms >= 0, "Leg skew cannot be negative")
        check(not self.prefer_closed_reference or self.purpose == "RESEARCH",
              "Closed-reference prioritization is for research snapshots only")
        check(len({binding.canonical_id for binding in self.bindings}) == len(self.bindings), "Duplicate snapshot identity")
        for binding in self.bindings:
            check(binding.account_scope == self.account and binding.environment == self.environment, "Snapshot binding scope differs")


@dataclass(frozen=True, slots=True)
class QuoteSubscription(SnapshotRequest):
    owner_id: str
    lease_seconds: int

    def __post_init__(self):
        SnapshotRequest.__post_init__(self)
        check(bool(self.owner_id.strip()), "Subscription owner is required")
        check(1 <= self.lease_seconds <= 300, "Invalid subscription lease")


@dataclass(frozen=True, slots=True)
class OptionHistoryRequest(SnapshotRequest):
    data_kind: Literal["BAR", "QUOTE", "TRADE"]
    time_from: str
    time_to: str
    adjustment: Literal["raw"]
    cursor: str | None
    limit: int
    timeframe: str = "1Min"

    def __post_init__(self):
        SnapshotRequest.__post_init__(self)
        check(timestamp(self.time_from) < timestamp(self.time_to), "History bounds are reversed")
        check(1 <= self.limit <= 10000, "Invalid history page limit")
        check(bool(re.fullmatch(r"(?:[1-9]|[1-5][0-9])Min|(?:[1-9]|1[0-9]|2[0-3])Hour|1Day|1Week|(?:1|2|3|4|6|12)Month", self.timeframe)),
              "Unsupported option bar timeframe")


@dataclass(frozen=True, slots=True)
class OptionCancelRequest(OptionScope):
    command_id: str
    parent_order_ref: str
    authorization_ref: str
    valid_until: str

    def __post_init__(self):
        OptionScope.__post_init__(self)
        check(all(value.strip() for value in (self.command_id, self.parent_order_ref, self.authorization_ref)), "Cancel requires command, parent and authority")
        timestamp(self.valid_until)


@dataclass(frozen=True, slots=True)
class OptionCancelAcknowledgement(OptionDTO):
    command_id: str
    parent_order_ref: str
    status: Literal["REQUESTED", "NOT_CANCELABLE"]
    observed_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(self.command_id.strip()) and bool(self.parent_order_ref.strip()), "Cancellation needs exact command and parent IDs")
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class ReconcileOptionsRequest(OptionScope):
    since: str | None
    cursor: str | None

    def __post_init__(self):
        OptionScope.__post_init__(self)
        if self.since is not None:
            timestamp(self.since)


@dataclass(frozen=True, slots=True)
class OptionLegOrderState(OptionDTO):
    leg_id: str
    canonical_id: str
    broker_order_ref: str | None
    filled_contracts: int
    remaining_contracts: int

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(self.filled_contracts >= 0 and self.remaining_contracts >= 0, "Leg quantities cannot be negative")


@dataclass(frozen=True, slots=True)
class OptionOrderState(OptionDTO):
    command_id: str
    client_order_id: str
    parent_order_ref: str | None
    status: Literal["SUBMISSION_UNKNOWN", "ACKNOWLEDGED", "PARTIALLY_FILLED", "FILLED", "CANCEL_PENDING", "CANCELED", "REJECTED", "EXPIRED"]
    requested_groups: int
    filled_groups: int
    remaining_groups: int
    legs: tuple[OptionLegOrderState, ...]
    residual_exposure: bool
    observed_at: str
    rejection_reason: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        positive(self.requested_groups, "requested_groups")
        check(0 <= self.filled_groups <= self.requested_groups and 0 <= self.remaining_groups <= self.requested_groups,
              "Invalid group quantities")
        check(self.filled_groups + self.remaining_groups <= self.requested_groups, "Group quantities exceed request")
        check(self.status != "FILLED" or (self.filled_groups == self.requested_groups and self.remaining_groups == 0), "FILLED requires all requested groups")
        check(self.status in ("SUBMISSION_UNKNOWN", "REJECTED") or bool(self.parent_order_ref), "Acknowledged order requires a broker reference")
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class ContractPage(OptionDTO):
    contracts: tuple[OptionContract, ...]
    next_cursor: str | None
    complete: bool
    observed_at: str
    bindings: tuple[BrokerOptionBinding, ...] | None = field(default=None, metadata={"omit_if_none": True})
    listed_expirations: tuple[str, ...] | None = field(default=None, metadata={"omit_if_none": True})
    checked_candidates: int | None = field(default=None, metadata={"omit_if_none": True})
    next_strike_page: int | None = field(default=None, metadata={"omit_if_none": True})
    unverified_candidates: int | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(not self.complete or self.next_cursor is None, "Complete page cannot contain a next cursor")
        check(len({contract.canonical_id for contract in self.contracts}) == len(self.contracts), "Duplicate contract identity")
        timestamp(self.observed_at)
        if self.listed_expirations is not None:
            check(not self.contracts and self.complete, "Expiration discovery does not contain qualified contracts")
            check(tuple(sorted({date.fromisoformat(value).isoformat() for value in self.listed_expirations}))
                  == self.listed_expirations, "Listed expirations must be unique ordered ISO dates")
        if self.checked_candidates is not None:
            check(len(self.contracts) <= self.checked_candidates <= 200, "Invalid checked-candidate count")
        if self.unverified_candidates is not None:
            check(self.checked_candidates is not None
                  and 0 <= self.unverified_candidates <= self.checked_candidates - len(self.contracts)
                  and (not self.unverified_candidates or not self.complete), "Invalid unverified-candidate count")
        if self.next_strike_page is not None:
            check(self.checked_candidates is not None and not self.complete and self.next_cursor is None
                  and 1 <= self.next_strike_page <= 2500, "Invalid next indexed strike page")
        if self.bindings is not None:
            check(len(self.bindings)==len(self.contracts) and {b.canonical_id for b in self.bindings}=={c.canonical_id for c in self.contracts}, "Catalog bindings must cover exactly the native page")
            check(all(timestamp(b.qualified_at)<=timestamp(self.observed_at) for b in self.bindings), "Catalog binding time exceeds its native observation")


@dataclass(frozen=True, slots=True)
class QualificationResult(OptionDTO):
    canonical_id: str
    status: Literal["EXACT", "NOT_FOUND", "AMBIGUOUS", "UNSUPPORTED"]
    binding: BrokerOptionBinding | None
    contract: OptionContract | None
    reason_codes: tuple[str, ...]

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        if self.status == "EXACT":
            check(self.binding is not None and self.contract is not None, "EXACT qualification requires binding and contract")
            check(self.binding.canonical_id == self.contract.canonical_id == self.canonical_id, "Qualification identity differs")
        else:
            check(self.binding is None, "Non-exact qualification cannot supply a usable binding")


@dataclass(frozen=True, slots=True)
class QualificationBatch(OptionDTO):
    results: tuple[QualificationResult, ...]
    observed_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(len({result.canonical_id for result in self.results}) == len(self.results), "Duplicate qualification identity")
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class NativeGreekObservation(OptionDTO):
    """Provider facts; optional model metadata is independent of observation freshness."""
    canonical_id: str
    provider: str
    source: Literal["PROVIDER_MODEL"]
    model_version: str | None
    inputs_asof: str | None
    units: Literal["UNKNOWN", "PER_SHARE_PER_VOL_POINT_PER_DAY"]
    observed_at: str
    raw_json: str
    raw_hash: str
    reason_codes: tuple[str, ...]

    def __post_init__(self):
        import json
        from hashlib import sha256
        OptionDTO.__post_init__(self)
        check(bool(re.fullmatch(r"opt_[0-9a-f]{64}", self.canonical_id)), "Invalid Greek contract identity")
        check(bool(self.provider.strip()) and (self.model_version is None or bool(self.model_version.strip())),
              "Greek provider and any model version must be identified")
        timestamp(self.observed_at)
        if self.inputs_asof is not None:
            check(timestamp(self.inputs_asof) <= timestamp(self.observed_at), "Greek inputs cannot follow receipt")
        check(len(self.raw_json.encode()) <= 16384 and sha256(self.raw_json.encode()).hexdigest() == self.raw_hash,
              "Greek raw evidence is missing or changed")
        try:
            check(type(json.loads(self.raw_json)) is dict, "Native Greek evidence must be an object")
        except ValueError as exc:
            raise BrokerContractError("Invalid native Greek JSON") from exc
        check(len(self.reason_codes) <= 32 and (bool(self.reason_codes) or self.units != "UNKNOWN"),
              "Incomplete Greek provenance needs explicit reasons")


@dataclass(frozen=True, slots=True)
class OptionQuote(OptionDTO):
    canonical_id: str
    bid: str | None
    ask: str | None
    bid_size: int | None
    ask_size: int | None
    quote_at: str
    received_at: str
    provider: str
    feed: str
    quality: Literal["EXECUTABLE", "RESEARCH_ONLY", "STALE", "MISSING", "CROSSED"]
    entitlement_scope: str
    delta: str | None
    gamma: str | None
    vega_per_vol_point: str | None
    theta_per_day: str | None
    iv_decimal: str | None
    greeks_source: str | None
    greeks_as_of: str | None
    oi: int | None
    oi_date: str | None
    native_greeks: NativeGreekObservation | None = field(default=None, metadata={"omit_if_none": True})
    reference_pricing_allowed: bool | None = field(default=None, metadata={"omit_if_none": True})
    volume: int | None = field(default=None, metadata={"omit_if_none": True})
    volume_as_of: str | None = field(default=None, metadata={"omit_if_none": True})
    volume_date: str | None = field(default=None, metadata={"omit_if_none": True})
    last_trade_price: str | None = field(default=None, metadata={"omit_if_none": True})
    last_trade_at: str | None = field(default=None, metadata={"omit_if_none": True})
    oi_observed_at: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(re.fullmatch(r"opt_[0-9a-f]{64}", self.canonical_id)), "Invalid quote canonical ID")
        check(all(value.strip() for value in (self.provider, self.feed, self.entitlement_scope)), "Quote source, feed and entitlement are required")
        for name in ("bid", "ask", "iv_decimal", "delta", "gamma", "vega_per_vol_point", "theta_per_day"):
            value = getattr(self, name)
            if value is not None:
                decimal_wire(value, nonnegative=name in ("bid", "ask", "iv_decimal"))
        for value in (self.bid_size, self.ask_size, self.oi):
            check(value is None or value >= 0, "Quote sizes and OI cannot be negative")
        timestamp(self.quote_at)
        timestamp(self.received_at)
        if self.greeks_as_of is not None:
            timestamp(self.greeks_as_of)
        if self.native_greeks is not None:
            check((self.native_greeks.canonical_id, self.native_greeks.provider) == (self.canonical_id, self.provider)
                  and timestamp(self.native_greeks.observed_at) <= timestamp(self.received_at),
                  "Greek evidence differs from the enclosing quote")
            if self.native_greeks.units == "UNKNOWN":
                check(all(getattr(self, name) is None for name in ("delta", "gamma", "vega_per_vol_point",
                      "theta_per_day", "iv_decimal", "greeks_as_of")),
                      "Unverified native Greeks cannot become normalized risk inputs")
            elif self.greeks_as_of is not None:
                check(self.greeks_source == "PROVIDER_MODEL"
                      and timestamp(self.greeks_as_of) == timestamp(self.native_greeks.observed_at),
                      "Provider Greek freshness must use the actual observation time")
        check(self.volume is None or type(self.volume) is int and self.volume >= 0, "Volume must be a nonnegative integer")
        check((self.volume is None) == (self.volume_as_of is None), "Volume needs its own observation clock")
        check((self.last_trade_price is None) == (self.last_trade_at is None), "Last trade needs its own source clock")
        if self.volume_as_of is not None:
            check(timestamp(self.volume_as_of) <= timestamp(self.received_at), "Volume is newer than receipt")
        if self.volume_date is not None:
            check(self.volume is not None, "Volume date requires observed volume")
            date.fromisoformat(self.volume_date)
        if self.last_trade_price is not None:
            decimal_wire(self.last_trade_price, nonnegative=True)
            check(timestamp(self.last_trade_at) <= timestamp(self.received_at), "Last trade is newer than receipt")
        if self.oi_date is not None:
            try:
                date.fromisoformat(self.oi_date)
            except ValueError as exc:
                raise BrokerContractError("Invalid OI date") from exc
        if self.oi_observed_at is not None:
            check(self.oi is not None and timestamp(self.oi_observed_at) <= timestamp(self.received_at),
                  "OI observation requires a value and cannot be newer than receipt")


@dataclass(frozen=True, slots=True)
class OptionMarketSnapshot(OptionDTO):
    snapshot_id: str
    quotes: tuple[OptionQuote, ...]
    missing_contract_ids: tuple[str, ...]
    complete: bool
    max_leg_skew_ms: int
    observed_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(self.snapshot_id.strip()), "snapshot_id is required")
        check(self.max_leg_skew_ms >= 0, "Leg skew cannot be negative")
        check(not self.complete or not self.missing_contract_ids, "Complete snapshot cannot omit contracts")
        check(len({q.canonical_id for q in self.quotes}) == len(self.quotes), "Duplicate snapshot quote")
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class OptionQuoteUpdate(OptionDTO):
    scope: OptionScope
    quote: OptionQuote


@dataclass(frozen=True, slots=True)
class OptionQuoteLease(OptionDTO):
    scope: OptionScope
    subscription_id: str
    stream_ref: str
    owner_id: str
    lease_expires_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(type(value) is str and 0 < len(value) <= 256 for value in (self.subscription_id, self.stream_ref, self.owner_id)), "Invalid quote lease identity")
        timestamp(self.lease_expires_at)


@dataclass(frozen=True, slots=True)
class OptionQuoteLeaseControl(OptionScope):
    subscription_id: str
    owner_id: str

    def __post_init__(self):
        OptionScope.__post_init__(self)
        check(all(0 < len(value) <= 256 for value in (self.subscription_id, self.owner_id)), "Invalid quote lease control")


def option_request_hash(request: OptionExecutionRequest) -> str:
    """Hash the complete exact request, including scope, intent and freshness."""
    import json
    from hashlib import sha256
    from .serialization import dataclass_to_payload
    check(type(request) is OptionExecutionRequest, "Expected exact option execution request")
    request.__post_init__()
    return sha256(json.dumps(dataclass_to_payload(request), sort_keys=True,
        separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


_NATIVE_FEE_FAMILIES = (
    ("commission", "minCommission", "maxCommission", "commissionCurrency"),
    ("commissionAndFees", "minCommissionAndFees", "maxCommissionAndFees",
     "commissionAndFeesCurrency"),
)
_IB_ASYNC_V3_FEE_FIELDS = ("commissionAndFees", "minCommission", "maxCommission", "commissionCurrency")


def _native_fee_cash(value):
    # Native UNSET_DOUBLE, nonfinite, negative and excess precision stay unknown.
    # Preserve the original representation separately; never round to fit the DTO.
    from decimal import InvalidOperation
    try:
        if type(value) not in (str, int):
            return None
        number = Decimal(value)
        if (not number.is_finite() or number < 0 or number >= Decimal("1e53")
                or (number != 0 and number.adjusted() < -12)):
            return None
        result = "0" if number == 0 else format(number, "f")
        result = result.rstrip("0").rstrip(".") if "." in result else result
        result = "0" if number == 0 else result
        decimal_wire(result, nonnegative=True)
        return result
    except (InvalidOperation, BrokerContractError, ValueError):
        return None


def _native_fee_values(native, api_version):
    check(type(native) is dict and not set(native) - set(sum(_NATIVE_FEE_FAMILIES, ())),
          "Unknown native cost field")
    check(all(type(value) in (str, int, type(None)) for value in native.values()),
          "Native cost fields must retain scalar wire values")
    if (api_version and api_version.startswith("ib_async/3.0.0;") and
            "commissionAndFees" in native and set(native) <= set(_IB_ASYNC_V3_FEE_FIELDS)):
        # ib_async 3.0 renamed the amount while retaining the decoded
        # currency and range names. Keep that exact evidence and one family.
        families = [_IB_ASYNC_V3_FEE_FIELDS]
        basis = "IB_COMMISSION_AND_FEES_FIELDS"
    else:
        families = [family for family in _NATIVE_FEE_FAMILIES if any(k in native for k in family)]
        basis = ("IB_BOTH_COMMISSION_FIELD_SETS" if len(families) == 2 else
                 "IB_COMMISSION_FIELDS" if families == [_NATIVE_FEE_FAMILIES[0]] else
                 "IB_COMMISSION_AND_FEES_FIELDS" if families else "IB_NO_COMMISSION_FIELDS")
    currencies = [native.get(family[3]) for family in families]
    currency = currencies[0] if currencies and all(c == currencies[0] for c in currencies) else ""
    currency = currency if type(currency) is str else ""
    values = []
    for index in range(3):
        candidates = [_native_fee_cash(native.get(family[index])) for family in families]
        values.append(candidates[0] if currency == "USD" and candidates
                      and all(v == candidates[0] for v in candidates) else None)
    estimate, minimum, maximum = values
    # An inconsistent native range must not supply a usable upper observation.
    if maximum is not None and any(v is not None and Decimal(v) > Decimal(maximum)
                                   for v in (estimate, minimum)):
        estimate, minimum, maximum = None, None, None
    if estimate is not None and minimum is not None and Decimal(estimate) < Decimal(minimum):
        estimate, minimum, maximum = None, None, None
    return basis, currency, estimate, minimum, maximum


@dataclass(frozen=True, slots=True)
class NativeOptionCostObservation(OptionDTO):
    """Native current-order observation, NOT a future fee guarantee or certificate.

    The raw evidence is a scoped fee-only projection of the native callback. Its
    hash detects changes, not authenticity or durable retention. The authenticated
    runner/adapter read boundary supplies provenance. It contains no native account ID.
    """
    scope: OptionScope
    request_hash: str
    native_evidence_sha256: str
    observed_at: str
    field_basis: Literal["IB_COMMISSION_FIELDS", "IB_COMMISSION_AND_FEES_FIELDS",
                         "IB_BOTH_COMMISSION_FIELD_SETS", "IB_NO_COMMISSION_FIELDS"]
    api_version: str | None
    currency: str
    estimate_cash: str | None
    min_cash: str | None
    max_cash: str | None
    coverage: Literal["EXACT_WHAT_IF_ORDER_ONLY"]
    raw_evidence_json: str

    def __post_init__(self):
        import json
        from hashlib import sha256
        from .serialization import dataclass_to_payload
        OptionDTO.__post_init__(self)
        timestamp(self.observed_at)
        check(bool(re.fullmatch(r"[0-9a-f]{64}", self.request_hash)), "Invalid native cost request hash")
        check(self.api_version is None or bool(self.api_version.strip()), "Empty native API version")
        check(len(self.raw_evidence_json.encode("utf-8")) <= 16384
              and sha256(self.raw_evidence_json.encode("utf-8")).hexdigest() == self.native_evidence_sha256,
              "Native cost raw evidence missing or changed")
        try:
            raw = json.loads(self.raw_evidence_json)
            canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"),
                                   ensure_ascii=False, allow_nan=False)
        except (ValueError, TypeError) as exc:
            raise BrokerContractError("Invalid native cost raw evidence JSON") from exc
        check(type(raw) is dict and set(raw) == {"source", "scope", "request_hash",
              "observed_at", "api_version", "native_fields"}
              and canonical == self.raw_evidence_json, "Noncanonical native cost evidence")
        check(raw["source"] == "IB_OPTION_WHAT_IF_COSTS"
              and json.dumps(raw["scope"], sort_keys=True) == json.dumps(dataclass_to_payload(self.scope), sort_keys=True)
              and raw["request_hash"] == self.request_hash
              and raw["observed_at"] == self.observed_at
              and raw["api_version"] == self.api_version,
              "Native cost evidence changed request or context")
        expected = _native_fee_values(raw["native_fields"], self.api_version)
        check((self.field_basis, self.currency, self.estimate_cash, self.min_cash, self.max_cash)
              == expected, "Native cost values differ from raw fields")
        for value in (self.estimate_cash, self.min_cash, self.max_cash):
            if value is not None:
                decimal_wire(value, nonnegative=True)

    def require_request(self, request: OptionExecutionRequest) -> None:
        from .serialization import dataclass_to_payload
        self.__post_init__()
        request_hash = option_request_hash(request)
        payload = dataclass_to_payload(request)
        scope = {item.name: payload[item.name] for item in fields(OptionScope)}
        check(scope == dataclass_to_payload(self.scope)
              and request_hash == self.request_hash,
              "Native cost observation belongs to another exact request")
        check(timestamp(self.observed_at) <= timestamp(request.valid_until),
              "Native cost observation arrived after the exact request expired")

    @classmethod
    def from_native(cls, *, scope: OptionScope, request_hash: str, observed_at: str,
                    api_version: str | None, native_fields: dict):
        import json
        from hashlib import sha256
        from .serialization import dataclass_to_payload
        basis, currency, estimate, minimum, maximum = _native_fee_values(native_fields, api_version)
        raw = json.dumps(dict(source="IB_OPTION_WHAT_IF_COSTS", scope=dataclass_to_payload(scope),
            request_hash=request_hash, observed_at=observed_at, api_version=api_version,
            native_fields=native_fields), sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False)
        return cls(scope, request_hash, sha256(raw.encode("utf-8")).hexdigest(), observed_at,
                   basis, api_version, currency, estimate, minimum, maximum,
                   "EXACT_WHAT_IF_ORDER_ONLY", raw)


@dataclass(frozen=True, slots=True)
class OrderPreview(OptionDTO):
    source: Literal["BROKER_WHAT_IF", "LOCAL_ESTIMATE"]
    required_buying_power_cash: str | None
    estimated_fee_cash: str | None
    currency: str
    warnings: tuple[str, ...]
    observed_at: str
    native_costs: NativeOptionCostObservation | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for value in (self.required_buying_power_cash, self.estimated_fee_cash):
            if value is not None:
                decimal_wire(value, nonnegative=True)
        timestamp(self.observed_at)
        if self.native_costs is not None:
            check(self.source == "BROKER_WHAT_IF"
                  and self.observed_at == self.native_costs.observed_at
                  and self.estimated_fee_cash == self.native_costs.estimate_cash,
                  "Preview and native cost observation disagree")


@dataclass(frozen=True, slots=True)
class OptionExecutionEvent(OptionDTO):
    event_id: str
    parent_order_ref: str
    leg_id: str
    canonical_id: str
    broker_execution_id: str
    kind: Literal["FILL", "FEE", "TRADE_BUST"]
    contracts: int
    side: Literal["BUY", "SELL"]
    price: str | None
    fee_cash: str | None
    currency: str
    effective_at: str
    observed_at: str
    revision: int

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(getattr(self, field).strip() for field in ("event_id", "parent_order_ref", "leg_id", "broker_execution_id")), "Execution identity must be complete")
        positive(self.revision, "revision")
        check(self.contracts >= 0, "Execution quantity cannot be negative")
        if self.kind == "FILL":
            positive(self.contracts, "contracts")
            check(self.price is not None and self.fee_cash is None, "Fills and fee facts are separate")
        if self.kind == "FEE":
            check(self.fee_cash is not None and self.price is None and self.contracts == 0, "Fee revisions must not add a fill")
        if self.price is not None:
            decimal_wire(self.price, nonnegative=True)
        if self.fee_cash is not None:
            decimal_wire(self.fee_cash)
        timestamp(self.effective_at)
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class OptionLifecycleEvent(OptionDTO):
    event_id: str
    kind: Literal["EXERCISE", "ASSIGNMENT", "EXPIRATION", "DELIVERY", "CASH_ADJUSTMENT", "CORPORATE_ACTION"]
    canonical_id: str
    signed_option_contracts_delta: int
    underlying: str
    delivered_shares: int
    cash_delta: str
    currency: str
    effective_at: str | None
    observed_at: str
    source: str
    revision: int
    correction_of_revision: int | None
    raw_ref: str
    effective_date: str | None = None

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(value.strip() for value in (self.event_id, self.underlying, self.source)), "Lifecycle identity and source are required")
        positive(self.revision, "revision")
        check(self.correction_of_revision is None or 0 < self.correction_of_revision < self.revision, "Correction must identify a prior revision")
        check(bool(self.raw_ref.strip()) and len(self.raw_ref) <= 128, "Lifecycle raw evidence reference is required")
        decimal_wire(self.cash_delta)
        check((self.effective_at is None) != (self.effective_date is None), "Lifecycle needs an exact time or a broker date")
        if self.effective_at is not None:
            timestamp(self.effective_at)
        if self.effective_date is not None:
            try:
                check(date.fromisoformat(self.effective_date).isoformat() == self.effective_date, "Invalid lifecycle broker date")
            except ValueError as exc:
                raise BrokerContractError("Invalid lifecycle broker date") from exc
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class OptionPosition(OptionDTO):
    binding: BrokerOptionBinding
    signed_contracts: int
    cost_basis_cash: str | None
    cost_basis_unit: Literal["CASH_TOTAL", "UNKNOWN"]
    observed_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        if self.cost_basis_cash is not None:
            decimal_wire(self.cost_basis_cash)
        check(self.cost_basis_unit != "UNKNOWN" or self.cost_basis_cash is None, "Unknown cost units must not fabricate cash")
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class OptionActivityPage(OptionDTO):
    events: tuple[OptionLifecycleEvent, ...]
    next_cursor: str | None
    complete: bool
    observed_at: str
    unresolved_refs: tuple[str, ...] = ()

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(not self.complete or self.next_cursor is None, "Complete activity page cannot have a next cursor")
        check(not self.complete or not self.unresolved_refs, "Unresolved lifecycle records cannot complete a page")
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class OptionReconciliation(OptionDTO):
    orders: tuple[OptionOrderState, ...]
    positions: tuple[OptionPosition, ...]
    executions: tuple[OptionExecutionEvent, ...]
    activities: tuple[OptionLifecycleEvent, ...]
    orders_complete: bool
    positions_complete: bool
    executions_complete: bool
    activities_complete: bool
    unresolved_refs: tuple[str, ...]
    cursor: str | None
    observed_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        timestamp(self.observed_at)

    @property
    def complete(self) -> bool:
        return all((self.orders_complete, self.positions_complete, self.executions_complete,
                    self.activities_complete)) and not self.unresolved_refs


@dataclass(frozen=True, slots=True)
class OptionReplaceRequest(OptionExecutionRequest):
    parent_order_ref: str

    def __post_init__(self):
        OptionExecutionRequest.__post_init__(self)
        check(bool(self.parent_order_ref.strip()), "Replace requires original parent order")


@dataclass(frozen=True, slots=True)
class ActivityQuery(ReconcileOptionsRequest):
    limit: int

    def __post_init__(self):
        ReconcileOptionsRequest.__post_init__(self)
        check(1 <= self.limit <= 200, "Invalid activity page limit")


@dataclass(frozen=True, slots=True)
class ExerciseInstruction(OptionScope):
    command_id: str
    binding: BrokerOptionBinding
    instruction: Literal["EXERCISE", "DO_NOT_EXERCISE"]
    contracts: int
    authorization_ref: str
    valid_until: str

    def __post_init__(self):
        OptionScope.__post_init__(self)
        positive(self.contracts, "contracts")
        check(bool(self.command_id.strip()) and bool(self.authorization_ref.strip()), "Exercise requires explicit command and authorization")
        check(self.binding.environment == self.environment and self.binding.account_scope == self.account, "Exercise binding scope differs")
        timestamp(self.valid_until)


@dataclass(frozen=True, slots=True)
class InstructionReceipt(OptionDTO):
    command_id: str
    instruction_ref: str | None
    status: Literal["ACCEPTED", "UNKNOWN", "REJECTED"]
    observed_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(self.command_id.strip()), "Instruction command ID is required")
        check(self.status != "ACCEPTED" or bool(self.instruction_ref), "Accepted instruction requires broker reference")
        timestamp(self.observed_at)


@dataclass(frozen=True, slots=True)
class OptionBar(OptionDTO):
    canonical_id: str
    time: str
    open: str
    high: str
    low: str
    close: str
    volume: int

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        timestamp(self.time)
        values = [decimal_wire(value, nonnegative=True) for value in (self.open, self.high, self.low, self.close)]
        check(values[2] <= min(values[0], values[3]) <= max(values[0], values[3]) <= values[1], "Invalid OHLC bounds")
        check(self.volume >= 0, "Volume cannot be negative")


@dataclass(frozen=True, slots=True)
class OptionTrade(OptionDTO):
    canonical_id: str
    time: str
    price: str
    contracts: int

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        timestamp(self.time)
        decimal_wire(self.price, nonnegative=True)
        positive(self.contracts, "contracts")


@dataclass(frozen=True, slots=True)
class OptionHistoryPage(OptionDTO):
    data_kind: Literal["BAR", "QUOTE", "TRADE"]
    bars: tuple[OptionBar, ...]
    quotes: tuple[OptionQuote, ...]
    trades: tuple[OptionTrade, ...]
    next_cursor: str | None
    complete: bool
    coverage: Literal["COMPLETE", "PARTIAL", "UNAVAILABLE"]
    source: str
    observed_at: str

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        for kind, rows in (("BAR", self.bars), ("QUOTE", self.quotes), ("TRADE", self.trades)):
            check(kind == self.data_kind or not rows, "History page mixes dataset types")
        check(not self.complete or self.next_cursor is None, "Complete page cannot have a next cursor")
        check(bool(self.source.strip()), "History source is required")
        timestamp(self.observed_at)

