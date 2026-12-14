"""In-process, single-use boundary for a prepared native broker write.

This object is never accepted from JSON. Runner supplies authenticated authority
checks and a synchronous connection/payload check; adapters consume it only at
the actual native send, after their connection/qualification/queue waits.
"""

import json
from datetime import datetime, timezone
from hashlib import sha256
from threading import Lock
from time import monotonic_ns
from typing import Awaitable, Callable, Protocol

from .dto import OrderResult, StockOrderRequest
from .errors import BrokerOrderError
from .serialization import dataclass_to_payload

# Leave time inside the default 20-second HTTP read timeout for native acknowledgement.
FUTURE_PRE_SEND_SECONDS = 15.0
FUTURE_SEND_DEADLINE_PARAM = "futureSendDeadlineEpochSeconds"


def order_fingerprint(request) -> str:
    return sha256(json.dumps(dataclass_to_payload(request), sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode()).hexdigest()


class SubmissionGate:
    def __init__(self, validate: Callable[[], Awaitable[None]], check_current: Callable[[], None],
                 *, retain_native: Callable[[bytes], Awaitable[None]] | None = None, option_shape=None):
        self.validate, self.check_current = validate, check_current
        self.retain_native, self.option_shape = retain_native, option_shape
        self._native_retained = False
        self._lock = Lock()
        self._state = "NEW"
        self._send_boundary = None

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
            if self._state != "READY" or (self.retain_native is not None and not self._native_retained):
                raise BrokerOrderError("Submission gate is unavailable or already consumed", code="broker_submission_fenced")
            self._state = "CANCELLED"
            self.check_current()
            self._send_boundary = (monotonic_ns(), datetime.now(timezone.utc))
            self._state = "CONSUMED"

    async def record_native(self, payload: bytes):
        """Persist an adapter's exact native preparation before a single send."""
        with self._lock:
            if (self._state != "READY" or self._native_retained or self.retain_native is None
                    or type(payload) is not bytes or not 0 < len(payload) <= 1024 * 1024):
                raise BrokerOrderError("Native preparation requires a fresh durable gate", code="broker_submission_fenced")
            self._state = "RETAINING"
        try:
            await self.retain_native(payload)
            with self._lock:
                if self._state != "RETAINING":
                    raise BrokerOrderError("Native preparation was cancelled", code="broker_submission_fenced")
                self.check_current()
                self._native_retained = True
                self._state = "READY"
        except BaseException:
            self.cancel()
            raise

    @property
    def send_boundary(self) -> tuple[int, datetime] | None:
        with self._lock:
            return self._send_boundary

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
