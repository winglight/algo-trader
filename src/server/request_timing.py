"""Bounded, privacy-safe timing for chart reads (not a request payload logger)."""
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from time import perf_counter

LOGGER = logging.getLogger(__name__)
_TARGETS = frozenset({"/account/watchlist", "/market/indicators/snapshot", "/market/kline", "/market/historical", "/market/availability"})
_current = ContextVar("chart_read_timing", default=None)


@contextmanager
def discovery_timing():
    sample = _current.get()
    if sample is None:
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        if sample is not None and not sample["closed"]:
            sample["discovery_ms"] += (perf_counter() - start) * 1000
            sample["discovery_calls"] += 1


class ChartApplicationTiming:
    """Inside existing auth middleware; includes routing and dependency IO."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        sample = _current.get()
        if scope["type"] != "http" or sample is None:
            return await self.app(scope, receive, send)
        start = perf_counter()

        async def timed_send(message):
            if message["type"] == "http.response.start":
                sample["application_ms"] = (perf_counter() - start) * 1000
            await send(message)

        await self.app(scope, receive, timed_send)


class ChartRequestTiming:
    """Outermost user middleware, no buffering or change to authentication.

    Header durations end at response.start; total includes body delivery. Spans
    are inclusive (discovery may overlap), not additive. No raw request fields
    besides allowlisted route/method are logged, including on errors/cancel.
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or scope.get("method") != "GET" or path not in _TARGETS:
            return await self.app(scope, receive, send)
        sample = {"application_ms": None, "discovery_ms": 0.0, "discovery_calls": 0, "closed": False}
        token = _current.set(sample)
        start = perf_counter()
        status = 0
        first_ms = None

        async def timed_send(message):
            nonlocal status, first_ms
            if message["type"] == "http.response.start":
                status = message["status"]
                first_ms = (perf_counter() - start) * 1000
                spans = [f"gateway;dur={first_ms:.3f}"]
                if sample["application_ms"] is not None:
                    spans.append(f'application;dur={sample["application_ms"]:.3f}')
                spans.append(f'discovery;dur={sample["discovery_ms"]:.3f}')
                message = dict(message)
                message["headers"] = list(message.get("headers", [])) + [(b"server-timing", ", ".join(spans).encode("ascii"))]
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        finally:
            sample["closed"] = True
            _current.reset(token)
            LOGGER.info("chart_request_timing route=%s status=%s first_ms=%s total_ms=%.3f application_ms=%s discovery_ms=%.3f discovery_calls=%d",
                        path, status, None if first_ms is None else round(first_ms, 3),
                        (perf_counter() - start) * 1000, sample["application_ms"],
                        sample["discovery_ms"], sample["discovery_calls"])
