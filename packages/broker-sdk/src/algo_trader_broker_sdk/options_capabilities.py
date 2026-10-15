"""Explicit optional extension handshake; method existence is never permission."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from .errors import BrokerCapabilityError, BrokerContractError
from .options import OptionDTO, OptionScope, check, timestamp


@dataclass(frozen=True, slots=True)
class OptionCapability(OptionDTO):
    status: Literal["UNSUPPORTED", "UNKNOWN", "DENIED", "TEMPORARILY_UNAVAILABLE", "IMPLEMENTED", "FIXTURE_VERIFIED", "PAPER_CERTIFIED", "LIVE_CERTIFIED"]
    reason_codes: tuple[str, ...]
    evidence_refs: tuple[str, ...]

    def __post_init__(self):
        OptionDTO.__post_init__(self)


@dataclass(frozen=True, slots=True)
class OptionShapeCapability(OptionDTO):
    structure: str
    route: str
    capability: OptionCapability
    max_legs: int
    max_ratio: int
    net_tick: str | None
    zero_net_price: bool
    native_combo: bool
    native_replace: bool
    mixed_open_close: bool

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(bool(self.structure.strip()) and bool(self.route.strip()), "Structure and route are required")
        check(1 <= self.max_legs <= 4 and 1 <= self.max_ratio <= 100, "Invalid certified shape limits")
        if self.net_tick is not None:
            from .options import decimal_wire
            check(decimal_wire(self.net_tick) > 0, "Net tick must be positive")


@dataclass(frozen=True, slots=True)
class OptionCapabilities(OptionDTO):
    scope: OptionScope
    adapter_id: str
    adapter_version: str
    revision: str
    observed_at: str
    expires_at: str
    discovery: OptionCapability
    quotes: OptionCapability
    greeks: OptionCapability
    history_bars: OptionCapability
    history_quotes: OptionCapability
    history_trades: OptionCapability
    lifecycle_activities: OptionCapability
    exercise: OptionCapability
    do_not_exercise: OptionCapability
    account_permissions: OptionCapability
    calendar: OptionCapability
    feeds: tuple[str, ...]
    shapes: tuple[OptionShapeCapability, ...]
    default_feed: str | None = field(default=None, metadata={"omit_if_none": True})
    history_feeds: tuple[str, ...] | None = field(default=None, metadata={"omit_if_none": True})
    default_history_feed: str | None = field(default=None, metadata={"omit_if_none": True})

    def __post_init__(self):
        OptionDTO.__post_init__(self)
        check(all(value.strip() for value in (self.adapter_id, self.adapter_version, self.revision)), "Capability identity is required")
        check(timestamp(self.observed_at) < timestamp(self.expires_at), "Capability expiry must follow observation")
        check(self.default_feed is None or self.default_feed in self.feeds, "Default feed must be advertised")
        check(self.default_history_feed is None or self.default_history_feed in (self.history_feeds or ()), "Historical default feed must be advertised separately")
        check(len({(shape.structure, shape.route) for shape in self.shapes}) == len(self.shapes), "Duplicate capability shape/route")

    def require_entry(self, *, scope: OptionScope, structure: str, route: str, feed: str, now: datetime) -> OptionShapeCapability:
        def available(condition, code):
            if not condition:
                raise BrokerCapabilityError(code, code=code)
        available(now.tzinfo is not None, "CAPABILITY_CLOCK_INVALID")
        available(self.scope == scope, "EXECUTION_TARGET_CHANGED")
        available(timestamp(self.observed_at) <= now < timestamp(self.expires_at), "CAPABILITY_EXPIRED")
        available(feed in self.feeds, "DATA_ENTITLEMENT_DENIED")
        def supported(status):
            return status in {"IMPLEMENTED", "FIXTURE_VERIFIED", "PAPER_CERTIFIED", "LIVE_CERTIFIED"}
        for requirement in (self.quotes, self.calendar):
            available(supported(requirement.status), "NATIVE_OPERATION_UNAVAILABLE")
        matches = [shape for shape in self.shapes if shape.structure == structure and shape.route == route]
        available(len(matches) == 1, "UNSUPPORTED_STRUCTURE")
        shape = matches[0]
        available(supported(shape.capability.status) and shape.net_tick is not None, "NATIVE_OPERATION_UNAVAILABLE")
        return shape


OPTIONS_METHODS = ("bind_option_account", "set_option_event_handler", "decode_option_event", "read_option_order_evidence", "read_option_activity_page", "index_option_activity_page", "option_account_permissions", "option_account_state", "option_capabilities", "list_option_contracts", "qualify_option_contracts", "option_snapshot",
                   "stream_option_quotes", "option_history", "option_calendar", "preview_option_order", "submit_option_order",
                   "replace_option_order", "reconcile_options", "option_lifecycle_events", "instruct_option_exercise")


def require_options_extension(adapter):
    declared = getattr(adapter.capabilities(), "options_protocol_version", None)
    if declared != "options/1.0":
        raise BrokerCapabilityError("Adapter does not declare options/1.0", code="OPTIONS_EXTENSION_UNAVAILABLE")
    missing = [name for name in OPTIONS_METHODS if not callable(getattr(adapter, name, None))]
    if missing:
        raise BrokerContractError("Declared options extension is incomplete", details={"missing_methods": missing})
    return adapter
