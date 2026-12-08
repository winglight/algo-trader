"""Bounded projections of an immutable, revision-scoped performance ledger."""

from bisect import bisect_left
from collections import OrderedDict
from copy import deepcopy

from ati_shared_sdk.common.accounting.performance import decimal


MISSING_FLAT_BOUNDARY = "strategy_position_flat_boundary_unavailable"


class CachedPerformanceLedger:
    def __init__(self, ledger, *, capacity=128):
        self._ledger = ledger
        self._capacity = capacity
        self._projections = OrderedDict()
        self._missing_boundaries = OrderedDict()
        self._read_model = None
        # Moving 'now' bounds select the same facts until an execution boundary
        # is crossed. Cache those equivalent ranges without rounding timestamps.
        times = [row.get("at") for row in [*ledger.events, *ledger.issues]]
        times.extend(cycle.closed_at for cycle in getattr(ledger, "rounds", {}).values())
        self._times = sorted({at for at in times if at is not None})

    def __getattr__(self, name):
        return getattr(self._ledger, name)

    def snapshot(self, **filters):
        key = []
        for name in ("start", "end", "owners", "package_id", "version_id", "symbol", "symbols", "reporting_policy"):
            value = filters.get(name)
            if name in {"start", "end"}:
                value = bisect_left(self._times, value) if value is not None else (0 if name == "start" else len(self._times))
            elif name in {"owners", "symbols"} and value is not None:
                value = frozenset(value)
            key.append(value)
        key = tuple(key)
        if key not in self._projections:
            self._projections[key] = self._ledger.snapshot(**filters)
            if len(self._projections) > self._capacity:
                self._projections.popitem(last=False)
        self._projections.move_to_end(key)
        # Report callers add scope metadata and may filter the returned lists.
        return deepcopy(self._projections[key])

    def to_read_model(self):
        if self._read_model is None:
            self._read_model = self._ledger.to_read_model()
        return deepcopy(self._read_model)

    def active_strategy_positions(self, *, account, instrument, quantity):
        # Missing evidence is deterministic for the same broker observation and
        # immutable fill replay. A new quantity or ledger must be evaluated again.
        key = (account, instrument, decimal(quantity))
        if key in self._missing_boundaries:
            self._missing_boundaries.move_to_end(key)
            raise ValueError(MISSING_FLAT_BOUNDARY)
        try:
            return self._ledger.active_strategy_positions(account=account, instrument=instrument, quantity=quantity)
        except ValueError as exc:
            if str(exc) == MISSING_FLAT_BOUNDARY:
                self._missing_boundaries[key] = None
                if len(self._missing_boundaries) > self._capacity:
                    self._missing_boundaries.popitem(last=False)
            raise
