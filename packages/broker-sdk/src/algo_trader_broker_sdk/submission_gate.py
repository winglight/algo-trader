"""In-process, single-use boundary for a prepared native broker write.

This object is never accepted from JSON. Runner supplies authenticated authority
checks and a synchronous connection/payload check; adapters consume it only at
the actual native send, after their connection/qualification/queue waits.
"""

import json
from hashlib import sha256
from threading import Lock
from typing import Awaitable, Callable, Protocol

from .dto import OrderResult, StockOrderRequest
from .errors import BrokerOrderError
from .serialization import dataclass_to_payload


def order_fingerprint(request) -> str:
    return sha256(json.dumps(dataclass_to_payload(request), sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode()).hexdigest()


class SubmissionGate:
    def __init__(self, validate: Callable[[], Awaitable[None]], check_current: Callable[[], None]):
        self.validate, self.check_current = validate, check_current
        self._lock = Lock()
        self._state = "NEW"

    async def prepare(self):
        with self._lock:
            if self._state != "NEW":
                raise BrokerOrderError("Submission gate cannot be reused", code="broker_submission_fenced")
            self._state = "CHECKING"
        try:
            await self.validate()
            with self._lock:
                if self._state != "CHECKING":
                    raise BrokerOrderError("Submission was cancelled before send", code="broker_submission_fenced")
                self._state = "READY"
        except BaseException:
            self.cancel()
            raise

    def consume(self):
        """Synchronous, thread-safe check immediately before native send."""
        with self._lock:
            if self._state != "READY":
                raise BrokerOrderError("Submission gate is unavailable or already consumed", code="broker_submission_fenced")
            self._state = "CANCELLED"
            self.check_current()
            self._state = "CONSUMED"

    @property
    def consumed(self):
        with self._lock:
            return self._state == "CONSUMED"

    def cancel(self):
        with self._lock:
            if self._state != "CONSUMED": self._state = "CANCELLED"


class BrokerGuardedStockExtension(Protocol):
    submission_gate_version: int

    async def place_stock_order_guarded(self, request: StockOrderRequest, gate: SubmissionGate) -> OrderResult: ...
