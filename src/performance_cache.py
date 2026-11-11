"""Bounded projections of an immutable, revision-scoped performance ledger."""

from bisect import bisect_left
from collections import OrderedDict
from copy import deepcopy


class CachedPerformanceLedger:
    def __init__(self, ledger, *, capacity=128):
        self._ledger = ledger
        self._capacity = capacity
        self._projections = OrderedDict()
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
