"""Interactive Brokers scanner client built on top of :mod:`ib_async`."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from .models import ScannerSelection, ScannerSubscriptionSpec

__all__ = ["IBScannerClient", "IBScannerError"]

try:  # pragma: no cover - prefer real library when available
    from ib_async import IB, ScannerSubscription, TagValue  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - fallback for test environments
    IB = None  # type: ignore

    class ScannerSubscription:  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    @dataclass
    class TagValue:  # type: ignore[no-redef]
        tag: str
        value: str


DEFAULT_STREAM_DURATION = 60.0
DEFAULT_STREAM_INTERVAL = 15.0


class IBScannerError(RuntimeError):
    """Raised when scanner requests fail even after retries."""


class IBScannerClient:
    """Thin asynchronous wrapper around :class:`ib_async.IB` scanner APIs."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 4002,
        client_id: int = 83,
        connect_timeout: float = 15.0,
        read_only: bool = True,
        logger: logging.Logger | None = None,
        max_retries: int = 3,
        retry_delay: float = 1.5,
        min_interval: float = 1.0,
        ib_factory: Callable[[], Any] | None = None,
        monitor: Any | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._client_id = client_id
        self._connect_timeout = connect_timeout
        self._read_only = read_only
        self._logger = logger or logging.getLogger(__name__)
        self._max_retries = max(1, max_retries)
        self._retry_delay = max(0.1, retry_delay)
        self._min_interval = max(0.0, min_interval)
        self._ib_factory = ib_factory or self._default_factory
        self._ib: Any | None = None
        self._ib_lock = asyncio.Lock()
        self._throttle_lock = asyncio.Lock()
        self._last_request: float = 0.0
        self._monitor = monitor

    # ------------------------------------------------------------------
    async def fetch_once(self, spec: ScannerSubscriptionSpec) -> list[ScannerSelection]:
        """Fetch a single batch of scanner results using ``spec``."""

        await self._throttle()
        ib = await self._ensure_connected()
        subscription = self._build_subscription(spec)

        async def _execute() -> list[ScannerSelection]:
            await self._ensure_parameters(ib)
            rows = await self._request_scanner_data(ib, subscription, spec)
            return self._convert_rows(rows)

        start = time.perf_counter()
        try:
            selections = await self._call_with_retries(_execute)
        except Exception as exc:  # pragma: no cover - defensive
            duration = time.perf_counter() - start
            monitor = self._monitor
            if monitor is not None:
                try:
                    monitor.record_ib_call(
                        "scanner.fetch_once", duration=duration, success=False, error=str(exc)
                    )
                except Exception:  # pragma: no cover - defensive metrics path
                    self._logger.debug("Failed to record IB call metrics", exc_info=True)
            raise IBScannerError(f"failed to fetch scanner data: {exc}") from exc
        duration = time.perf_counter() - start
        monitor = self._monitor
        if monitor is not None:
            try:
                monitor.record_ib_call(
                    "scanner.fetch_once", duration=duration, success=True
                )
            except Exception:  # pragma: no cover - defensive metrics path
                self._logger.debug("Failed to record IB call metrics", exc_info=True)
        return selections

    # ------------------------------------------------------------------
    async def stream(
        self,
        spec: ScannerSubscriptionSpec,
        handler: Callable[[list[ScannerSelection]], Awaitable[Any] | Any],
        *,
        duration: float = DEFAULT_STREAM_DURATION,
        interval: float = DEFAULT_STREAM_INTERVAL,
    ) -> None:
        """Stream scanner data for ``duration`` seconds, invoking ``handler`` on each batch."""

        end = time.monotonic() + max(1.0, duration)
        interval = max(0.5, interval)
        while time.monotonic() < end:
            selections = await self.fetch_once(spec)
            result = handler(selections)
            if inspect.isawaitable(result):
                await result
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(interval, remaining))

    # ------------------------------------------------------------------
    async def close(self) -> None:
        """Disconnect the underlying IB client if it is connected."""

        async with self._ib_lock:
            ib = self._ib
            self._ib = None
        if ib is None:
            return
        disconnect = getattr(ib, "disconnect", None)
        if callable(disconnect):
            try:
                await asyncio.get_running_loop().run_in_executor(None, disconnect)
            except RuntimeError:  # pragma: no cover - defensive fallback
                disconnect()

    # ------------------------------------------------------------------
    async def _call_with_retries(self, func: Callable[[], Awaitable[list[ScannerSelection]]]) -> list[ScannerSelection]:
        delay = self._retry_delay
        last_exc: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                return await func()
            except Exception as exc:  # pragma: no cover - defensive
                last_exc = exc
                self._logger.warning("Scanner request failed (attempt %s/%s): %s", attempt + 1, self._max_retries, exc)
                if attempt + 1 >= self._max_retries:
                    break
                await self._reconnect()
                await asyncio.sleep(delay)
                delay *= 2
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------------
    async def _ensure_connected(self) -> Any:
        async with self._ib_lock:
            ib = self._ib
            if ib is None:
                ib = self._ib_factory()
                self._ib = ib
            if not self._is_connected(ib):
                await self._connect(ib)
        return ib

    async def _reconnect(self) -> None:
        async with self._ib_lock:
            ib = self._ib
            if ib is None:
                return
            disconnect = getattr(ib, "disconnect", None)
            if callable(disconnect):
                try:
                    await asyncio.get_running_loop().run_in_executor(None, disconnect)
                except RuntimeError:  # pragma: no cover - fallback when no loop
                    disconnect()
            await self._connect(ib)

    async def _connect(self, ib: Any) -> None:
        if IB is None:
            raise ModuleNotFoundError(
                "ib_async package is required to use IBScannerClient"
            )
        connect_async = getattr(ib, "connectAsync", None)
        if connect_async is not None and inspect.iscoroutinefunction(connect_async):
            await connect_async(
                self._host,
                self._port,
                clientId=self._client_id,
                timeout=self._connect_timeout,
                readonly=self._read_only,
            )
        else:
            connect = getattr(ib, "connect", None)
            if connect is None:
                raise RuntimeError("IB client instance does not expose connect/connectAsync")
            await asyncio.get_running_loop().run_in_executor(
                None,
                lambda: connect(
                    self._host,
                    self._port,
                    self._client_id,
                    timeout=self._connect_timeout,
                    readonly=self._read_only,
                ),
            )

    def _is_connected(self, ib: Any) -> bool:
        connected = getattr(ib, "isConnected", None)
        if callable(connected):
            try:
                return bool(connected())
            except Exception:  # pragma: no cover - defensive
                return False
        connected_attr = getattr(ib, "connected", None)
        if isinstance(connected_attr, bool):
            return connected_attr
        return False

    async def _ensure_parameters(self, ib: Any) -> None:
        fetch = getattr(ib, "reqScannerParametersAsync", None)
        if fetch is None:
            fetch = getattr(ib, "reqScannerParameters", None)
            if fetch is None:
                return
            await asyncio.get_running_loop().run_in_executor(None, fetch)
            return
        await fetch()

    async def _request_scanner_data(
        self,
        ib: Any,
        subscription: Any,
        spec: ScannerSubscriptionSpec,
    ) -> Sequence[Any]:
        request = getattr(ib, "reqScannerDataAsync", None)
        if request is not None:
            return await request(
                subscription,
                numberOfRows=spec.number_of_rows,
                scannerSubscriptionOptions=self._build_tag_values(spec.filters),
                scannerSubscriptionFilterOptions=None,
            )
        request = getattr(ib, "reqScannerData", None)
        if request is None:
            raise RuntimeError("IB client does not provide reqScannerData API")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            lambda: request(
                subscription,
                numberOfRows=spec.number_of_rows,
                scannerSubscriptionOptions=self._build_tag_values(spec.filters),
                scannerSubscriptionFilterOptions=None,
            ),
        )

    async def _throttle(self) -> None:
        if self._min_interval <= 0:
            return
        async with self._throttle_lock:
            now = time.monotonic()
            elapsed = now - self._last_request
            if elapsed < self._min_interval:
                await asyncio.sleep(self._min_interval - elapsed)
                now = time.monotonic()
            self._last_request = now

    def _build_subscription(self, spec: ScannerSubscriptionSpec) -> Any:
        payload = spec.to_ib_payload()
        if ScannerSubscription is not None:
            subscription = ScannerSubscription()
            for key, value in payload.items():
                setattr(subscription, key, value)
            return subscription
        return SimpleNamespace(**payload)

    def _build_tag_values(self, filters: Mapping[str, Any]) -> list[Any]:
        if not filters:
            return []
        tag_values: list[Any] = []
        for key, value in filters.items():
            if isinstance(value, (list, tuple, set)):
                value = ",".join(str(item) for item in value)
            tag_values.append(TagValue(tag=str(key), value=str(value)))
        return tag_values

    def _convert_rows(self, rows: Iterable[Any]) -> list[ScannerSelection]:
        selections: list[ScannerSelection] = []
        for index, row in enumerate(rows):
            selection = ScannerSelection.from_row(row, fallback_rank=index)
            selections.append(selection)
        return selections

    def _default_factory(self) -> Any:
        if IB is None:
            raise ModuleNotFoundError(
                "ib_async package is required to use IBScannerClient"
            )
        return IB()
