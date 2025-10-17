"""Interactive Brokers market depth subscriber implementation."""

from __future__ import annotations

import asyncio
import atexit
import logging
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from threading import Lock
from typing import Any, Awaitable, Callable, Dict, Iterable, Mapping, Optional, Protocol

from .service import DomDepthUpdate, DomLevel

LOGGER = logging.getLogger(__name__)

_SUBSCRIBE_TIMEOUT_SEC = 15.0
_CANCEL_TIMEOUT_SEC = 5.0


class ConnectionManagerProtocol(Protocol):
    """Protocol describing the subset of methods required from the connection manager."""

    def is_connected(self) -> bool:  # pragma: no cover - interface definition
        raise NotImplementedError

    def get_ib_instance(self) -> Any:  # pragma: no cover - interface definition
        raise NotImplementedError

    def run_in_connection_thread(  # pragma: no cover - interface definition
        self,
        func: Callable[[], Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        raise NotImplementedError


@dataclass(slots=True)
class _DepthStream:
    symbol: str
    contract: Any
    ticker: Any
    callbacks: list[Callable[[DomDepthUpdate], Awaitable[None] | None]]


class DepthSubscriptionError(RuntimeError):
    """Raised when subscribing to market depth fails."""


class DepthSubscriber:
    """Manage Interactive Brokers market depth subscriptions.

    The subscriber coordinates with a connection manager that owns the underlying
    ``ib_async.IB`` client instance. Callbacks passed to :meth:`subscribe` are
    executed on the event loop that initiated the subscription and receive
    :class:`~src.dom.service.DomDepthUpdate` payloads.
    """

    def __init__(
        self,
        connection_manager: ConnectionManagerProtocol,
        *,
        subscribe_timeout: float = _SUBSCRIBE_TIMEOUT_SEC,
        cancel_timeout: float = _CANCEL_TIMEOUT_SEC,
    ) -> None:
        self._connection_manager = connection_manager
        self._subscribe_timeout = subscribe_timeout
        self._cancel_timeout = cancel_timeout
        self._streams: Dict[str, _DepthStream] = {}
        self._streams_lock = Lock()
        self._last_error: Optional[str] = None
        self._last_error_status: int = 200
        self._loop: asyncio.AbstractEventLoop | None = None
        atexit.register(self._shutdown_callbacks)

    async def subscribe(
        self,
        symbol: str,
        callback: Callable[[DomDepthUpdate], Awaitable[None] | None],
        *,
        depth_levels: int = 10,
        force_restart: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Subscribe to market depth updates for ``symbol``."""

        # 添加详细日志来追踪订阅操作
        LOGGER.warning(
            "Starting subscription for symbol %s, force_restart=%s. Call stack:\n%s",
            symbol,
            force_restart,
            "".join(traceback.format_stack())
        )

        if self._loop is None:
            self._loop = asyncio.get_running_loop()

        metadata = dict(metadata or {})
        depth_levels = self._sanitize_depth_levels(depth_levels)
        self._set_last_error(None, 200)

        if not self._connection_manager.is_connected():
            message = "IB connection inactive when starting depth stream"
            self._set_last_error(message, 400)
            LOGGER.error(message)
            raise DepthSubscriptionError(message)

        prior_stream: _DepthStream | None = None
        callbacks: list[Callable[[DomDepthUpdate], Awaitable[None] | None]]

        with self._streams_lock:
            existing = self._streams.get(symbol)
            if existing and not force_restart:
                if callback not in existing.callbacks:
                    existing.callbacks.append(callback)
                LOGGER.debug("Reused existing depth stream for %s", symbol)
                return
            if existing and force_restart:
                LOGGER.warning("Force restarting existing stream for symbol %s", symbol)
                callbacks = list(existing.callbacks)
                if callback not in callbacks:
                    callbacks.append(callback)
                prior_stream = existing
                self._streams.pop(symbol, None)
            else:
                callbacks = [callback]

        if prior_stream is not None:
            LOGGER.warning("Cancelling prior stream for symbol %s due to restart", symbol)
            await self._cancel_depth_stream(symbol, prior_stream)

        ticker, contract = await self._start_depth_stream(symbol, depth_levels, metadata)

        def _on_update(*_: Any) -> None:
            bids = self._convert_depth(getattr(ticker, "domBids", ()))
            asks = self._convert_depth(getattr(ticker, "domAsks", ()))
            update = DomDepthUpdate(
                symbol=symbol,
                bids=tuple(bids),
                asks=tuple(asks),
                received_at=datetime.now(timezone.utc),
                metadata=dict(metadata),
            )
            for cb in self._get_callbacks(symbol):
                self._schedule_callback(cb, update)

        try:
            ticker.updateEvent += _on_update
        except Exception as exc:  # pragma: no cover - depends on IB API behaviour
            message = f"Unable to bind depth update handler for {symbol}: {exc}"
            self._set_last_error(message, 500)
            LOGGER.error(message)
            raise DepthSubscriptionError(message) from exc

        with self._streams_lock:
            self._streams[symbol] = _DepthStream(
                symbol=symbol,
                contract=contract,
                ticker=ticker,
                callbacks=callbacks,
            )
        LOGGER.info("Started depth stream for %s", symbol)

    async def unsubscribe(self, symbol: str) -> None:
        """Stop streaming market depth for ``symbol`` if active."""

        # 添加详细日志来追踪取消订阅操作
        LOGGER.warning(
            "Unsubscribing from symbol %s. Call stack:\n%s",
            symbol,
            "".join(traceback.format_stack())
        )

        with self._streams_lock:
            stream = self._streams.pop(symbol, None)
        if stream is None:
            LOGGER.debug("No active depth stream for %s", symbol)
            return

        await self._cancel_depth_stream(symbol, stream)
        try:
            stream.ticker.updateEvent.clear()
        except Exception:  # pragma: no cover - depends on IB API behaviour
            pass
        LOGGER.info("Stopped depth stream for %s", symbol)

    def active_symbols(self) -> tuple[str, ...]:
        """Return the symbols with active subscriptions."""

        with self._streams_lock:
            return tuple(self._streams.keys())

    def get_last_error(self) -> tuple[Optional[str], int]:
        """Return the last subscription error message and HTTP-like status code."""

        return self._last_error, self._last_error_status

    # ------------------------------------------------------------------
    async def _start_depth_stream(
        self,
        symbol: str,
        depth_levels: int,
        metadata: Mapping[str, Any],
    ) -> tuple[Any, Any]:
        def _subscribe() -> tuple[Any, Any] | None:
            ib = self._connection_manager.get_ib_instance()
            if ib is None:
                return None

            ibkr_client = self._resolve_ibkr_client()
            if ibkr_client is None:
                return None

            try:
                contract = self._build_contract(ibkr_client, symbol, metadata)
            except Exception as exc:  # pragma: no cover - defensive guard
                LOGGER.error("Contract build failed for %s: %s", symbol, exc)
                self._set_last_error(f"Contract build failed for {symbol}", 500)
                return None
            ticker = ib.reqMktDepth(contract, numRows=depth_levels, isSmartDepth=False)
            return ticker, contract

        result = await asyncio.to_thread(
            self._connection_manager.run_in_connection_thread,
            _subscribe,
            timeout=self._subscribe_timeout,
        )

        if not result:
            message = f"Failed to subscribe market depth for {symbol}"
            self._set_last_error(message, 500)
            LOGGER.error(message)
            raise DepthSubscriptionError(message)

        ticker, contract = result
        return ticker, contract

    async def _cancel_depth_stream(self, symbol: str, stream: _DepthStream) -> None:
        """Cancel a depth stream and clean up resources."""
        
        # 添加详细日志来追踪取消操作的调用栈
        LOGGER.warning(
            "Cancelling depth stream for symbol %s, reqId %s. Call stack:\n%s",
            symbol,
            stream.req_id,
            "".join(traceback.format_stack())
        )
        
        try:
            if stream.req_id is not None:
                LOGGER.info("Cancelling market depth for symbol %s with reqId %s", symbol, stream.req_id)
                await self.ib.cancelMktDepth(stream.req_id)
            elif stream.ticker is not None:
                LOGGER.info("Cancelling market depth for symbol %s with ticker %s", symbol, stream.ticker)
                await self.ib.cancelMktDepth(stream.ticker)
            else:
                LOGGER.warning("No reqId or ticker available for cancelling depth stream for symbol %s", symbol)
        except Exception as e:
            LOGGER.error("Error cancelling depth stream for symbol %s: %s", symbol, e)
        
        # Clean up the stream
        if stream.ticker is not None:
            stream.ticker.updateEvent -= stream.callback
        
        LOGGER.info("Depth stream cancelled for symbol %s", symbol)

    def _get_callbacks(
        self, symbol: str
    ) -> Iterable[Callable[[DomDepthUpdate], Awaitable[None] | None]]:
        with self._streams_lock:
            stream = self._streams.get(symbol)
            if stream is None:
                return ()
            return tuple(stream.callbacks)

    def _schedule_callback(
        self,
        callback: Callable[[DomDepthUpdate], Awaitable[None] | None],
        update: DomDepthUpdate,
    ) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            LOGGER.debug("Event loop unavailable for depth callback on %s", update.symbol)
            return

        async def _invoke() -> None:
            try:
                result = callback(update)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # pragma: no cover - defensive guard
                LOGGER.exception("Depth callback failed for %s", update.symbol)

        loop.call_soon_threadsafe(asyncio.create_task, _invoke())

    @staticmethod
    def _convert_depth(levels: Iterable[Any]) -> list[DomLevel]:
        converted: list[DomLevel] = []
        for entry in levels:
            price = getattr(entry, "price", None)
            size = getattr(entry, "size", None)
            if price is None or size is None:
                continue
            converted.append(DomLevel(price=_to_decimal(price), size=_to_decimal(size)))
        return converted

    @staticmethod
    def _sanitize_depth_levels(raw: Any) -> int:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 10
        return max(1, min(value, 30))

    def _set_last_error(self, message: Optional[str], status: int) -> None:
        self._last_error = message
        self._last_error_status = status

    @staticmethod
    def _build_contract(
        ibkr_client: Any,
        symbol: str,
        metadata: Mapping[str, Any],
    ) -> Any:
        symbol_upper = symbol.upper()
        if metadata.get("contract_type") == "future":
            exchange = metadata.get("exchange", "CME")
            return ibkr_client.get_future_contract(symbol_upper, exchange=exchange)
        if symbol_upper in getattr(ibkr_client, "INDEX_FUTURE_SYMBOLS", set()):
            return ibkr_client.get_future_contract(symbol_upper, exchange="CME")
        return ibkr_client.get_stock_contract(symbol_upper)

    @staticmethod
    def _resolve_ibkr_client() -> Any:
        try:
            from importlib import import_module

            core = import_module("core")
        except Exception as exc:  # pragma: no cover - defensive guard
            LOGGER.error("Unable to import core module for depth stream: %s", exc)
            return None

        client = getattr(core, "ibkr_client", None)
        if client is not None:
            return client

        LOGGER.error("IBKR client is not initialised on core module")
        return None

    def _shutdown_callbacks(self) -> None:
        with self._streams_lock:
            self._streams.clear()
        self._loop = None


def _to_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:  # pragma: no cover - fallback path
        return Decimal(0)


__all__ = ["DepthSubscriber", "DepthSubscriptionError"]
