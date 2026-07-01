"""Background streaming of market data streams for WebSocket clients."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from .market_data import MarketDataServiceClient, MarketDataServiceError
from .market_subscriptions import (
    MarketSubscriptionCoordinator,
    SubscriptionDetails,
    parse_market_topic,
)
from .websocket import WebSocketHub

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class MarketStreamDiagnostics:
    """Runtime diagnostics for a single polling stream."""

    subscription_id: str
    poll_count: int = 0
    update_count: int = 0
    error_count: int = 0
    last_latency: float | None = None
    last_error: str | None = None
    current_interval: float = 0.0


@dataclass(slots=True)
class _StreamHandle:
    """In-memory bookkeeping for an active market data stream."""

    subscription_id: str
    symbol: str
    timeframe: str | None
    enable_dom: bool
    enable_ticker: bool
    enable_latest_price: bool
    enable_bars: bool
    topic_counts: Counter[str] = field(default_factory=Counter)
    topic_map: dict[str, str] = field(default_factory=dict)
    last_dom: Mapping[str, Any] | None = None
    last_depth: Mapping[str, Any] | None = None
    last_ticker: Mapping[str, Any] | None = None
    last_latest_price: Mapping[str, Any] | None = None
    last_bar: Mapping[str, Any] | None = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    current_interval: float = 0.0
    min_interval: float = 0.0
    max_interval: float = 0.0


class MarketSubscriptionStreamManager:
    """Poll downstream market data when push updates are unavailable."""

    def __init__(
        self,
        hub: WebSocketHub,
        coordinator: MarketSubscriptionCoordinator,
        client: MarketDataServiceClient,
        *,
        poll_interval: float = 2.0,
        min_poll_interval: float | None = None,
        max_poll_interval: float | None = None,
        throttle_backoff: float = 1.5,
        throttle_recovery: float = 0.5,
    ) -> None:
        self._hub = hub
        self._coordinator = coordinator
        self._client = client
        self._default_interval = max(poll_interval, 0.05)
        if min_poll_interval is not None:
            self._min_interval = max(min_poll_interval, 0.01)
        else:
            self._min_interval = max(self._default_interval * 0.5, 0.25)
        if max_poll_interval is not None:
            self._max_interval = max(max_poll_interval, self._min_interval)
        else:
            self._max_interval = max(self._default_interval * 6, self._default_interval)
        self._throttle_backoff = throttle_backoff if throttle_backoff >= 1.0 else 1.0
        self._throttle_recovery = (
            throttle_recovery if 0.0 < throttle_recovery <= 1.0 else 0.5
        )
        self._lock = asyncio.Lock()
        self._handles: dict[str, _StreamHandle] = {}
        self._client_topics: dict[tuple[str, str], set[str]] = {}
        self._client_subscriptions: dict[str, set[str]] = {}
        self._diagnostics: dict[str, MarketStreamDiagnostics] = {}

    async def register_subscription(
        self, client_id: str, details: SubscriptionDetails
    ) -> None:
        """Ensure a polling task exists for the subscription."""

        topics = set(details.topics or [])
        if not topics and details.topic_map:
            topics.update(details.topic_map.keys())
        record = details.record
        stream_states = (
            dict(details.streams)
            if isinstance(details.streams, Mapping)
            else {}
        )
        pending_initial_fetch: set[str] = set()
        handle: _StreamHandle | None

        def _resolve_enabled(stream: str, fallback: bool) -> bool:
            entry = stream_states.get(stream)
            if isinstance(entry, Mapping):
                enabled_flag = entry.get("enabled")
                if isinstance(enabled_flag, bool):
                    return enabled_flag
            return fallback

        async with self._lock:
            handle = self._handles.get(record.subscription_id)
            if handle is None:
                handle = _StreamHandle(
                    subscription_id=record.subscription_id,
                    symbol=record.symbol,
                    timeframe=record.timeframe,
                    enable_dom=_resolve_enabled("dom", record.dom_stream_enabled or record.enable_dom),
                    enable_ticker=_resolve_enabled(
                        "ticker", record.ticker_stream_enabled or record.enable_ticker
                    ),
                    enable_latest_price=_resolve_enabled(
                        "latest_price",
                        record.latest_price_stream_enabled or record.enable_latest_price,
                    ),
                    enable_bars=_resolve_enabled("bars", record.bar_stream_enabled or record.enable_bars),
                    current_interval=self._default_interval,
                    min_interval=self._min_interval,
                    max_interval=self._max_interval,
                )
                self._handles[record.subscription_id] = handle
                self._diagnostics[record.subscription_id] = MarketStreamDiagnostics(
                    subscription_id=record.subscription_id,
                    current_interval=self._default_interval,
                )
            else:
                handle.symbol = record.symbol
                handle.timeframe = record.timeframe
                handle.enable_dom = _resolve_enabled("dom", record.dom_stream_enabled or record.enable_dom)
                handle.enable_ticker = _resolve_enabled(
                    "ticker", record.ticker_stream_enabled or record.enable_ticker
                )
                handle.enable_latest_price = _resolve_enabled(
                    "latest_price",
                    record.latest_price_stream_enabled or record.enable_latest_price,
                )
                handle.enable_bars = _resolve_enabled(
                    "bars", record.bar_stream_enabled or record.enable_bars
                )
                handle.min_interval = self._min_interval
                handle.max_interval = self._max_interval
                if handle.current_interval <= 0:
                    handle.current_interval = self._default_interval
                diagnostics = self._diagnostics.get(record.subscription_id)
                if diagnostics is not None:
                    diagnostics.current_interval = handle.current_interval

            if details.topic_map:
                handle.topic_map.update(details.topic_map)

            if handle.enable_dom:
                if handle.last_dom is None:
                    pending_initial_fetch.add("dom")
            else:
                handle.last_dom = None
                handle.last_depth = None

            if handle.enable_ticker:
                if handle.last_ticker is None:
                    pending_initial_fetch.add("ticker")
            else:
                handle.last_ticker = None

            if handle.enable_latest_price:
                if handle.last_latest_price is None:
                    pending_initial_fetch.add("latest_price")
            else:
                handle.last_latest_price = None

            if handle.enable_bars:
                if handle.last_bar is None:
                    pending_initial_fetch.add("bars")
            else:
                handle.last_bar = None

            # Update topic reference counts for the client
            key = (client_id, record.subscription_id)
            current = self._client_topics.get(key)
            if current:
                for topic in current:
                    handle.topic_counts[topic] = max(handle.topic_counts[topic] - 1, 0)
            self._client_topics[key] = topics
            for topic in topics:
                handle.topic_counts[topic] += 1

            self._client_subscriptions.setdefault(client_id, set()).add(
                record.subscription_id
            )

            if handle.task is None or handle.task.done():
                handle.stop_event.clear()
                handle.task = asyncio.create_task(self._run_stream(handle))

        if pending_initial_fetch:
            initial_updates: dict[str, Mapping[str, Any]] = {}
            for feature in sorted(pending_initial_fetch):
                try:
                    if feature == "dom":
                        dom_snapshot = await self._client.fetch_latest_dom(
                            record.symbol, subscription_id=record.subscription_id
                        )
                        initial_updates["dom"] = dom_snapshot.model_dump()
                    elif feature == "ticker":
                        ticker_snapshot = await self._client.fetch_latest_ticker(
                            record.symbol, subscription_id=record.subscription_id
                        )
                        initial_updates["ticker"] = ticker_snapshot.model_dump()
                    elif feature == "latest_price":
                        price_snapshot = await self._client.fetch_latest_price(
                            record.symbol, subscription_id=record.subscription_id
                        )
                        initial_updates["latest_price"] = price_snapshot.model_dump()
                    elif feature == "bars":
                        bar_snapshot = await self._client.fetch_latest_bar(
                            record.symbol,
                            subscription_id=record.subscription_id,
                            timeframe=record.timeframe,
                        )
                        initial_updates["bars"] = bar_snapshot.model_dump()
                except MarketDataServiceError as exc:
                    LOGGER.debug(
                        "Unable to obtain initial %s snapshot for %s: %s",
                        feature,
                        record.subscription_id,
                        exc,
                    )

            if initial_updates:
                async with self._lock:
                    handle = self._handles.get(record.subscription_id)
                    if handle is not None:
                        dom_entry = initial_updates.get("dom")
                        if isinstance(dom_entry, Mapping):
                            handle.last_dom = dict(dom_entry)
                            handle.last_depth = dict(dom_entry)
                        ticker_entry = initial_updates.get("ticker")
                        if isinstance(ticker_entry, Mapping):
                            handle.last_ticker = dict(ticker_entry)
                        latest_price_entry = initial_updates.get("latest_price")
                        if isinstance(latest_price_entry, Mapping):
                            handle.last_latest_price = dict(latest_price_entry)
                        bar_entry = initial_updates.get("bars")
                        if isinstance(bar_entry, Mapping):
                            handle.last_bar = dict(bar_entry)

    async def remove_topics(
        self,
        client_id: str,
        topics: Iterable[str] | None,
    ) -> None:
        """Reduce topic reference counts for a client and stop idle streams."""

        lowered = {topic for topic in topics or []}
        async with self._lock:
            subscription_ids = list(self._client_subscriptions.get(client_id, set()))
            for subscription_id in subscription_ids:
                key = (client_id, subscription_id)
                registered = self._client_topics.get(key)
                if not registered:
                    continue
                if not lowered:
                    topics_to_remove = set(registered)
                else:
                    topics_to_remove = {topic for topic in lowered if topic in registered}
                if not topics_to_remove:
                    continue
                handle = self._handles.get(subscription_id)
                if handle is None:
                    continue
                for topic in topics_to_remove:
                    handle.topic_counts[topic] = max(handle.topic_counts[topic] - 1, 0)
                    registered.discard(topic)
                if not registered:
                    self._client_topics.pop(key, None)
                    self._client_subscriptions.get(client_id, set()).discard(subscription_id)
                if all(count <= 0 for count in handle.topic_counts.values()):
                    await self._schedule_stop_locked(handle)

    async def release_client(self, client_id: str) -> None:
        """Remove all topic contributions for a client."""

        async with self._lock:
            subscription_ids = self._client_subscriptions.pop(client_id, set())
            for subscription_id in subscription_ids:
                key = (client_id, subscription_id)
                topics = self._client_topics.pop(key, set())
                handle = self._handles.get(subscription_id)
                if handle is None:
                    continue
                for topic in topics:
                    handle.topic_counts[topic] = max(handle.topic_counts[topic] - 1, 0)
                if all(count <= 0 for count in handle.topic_counts.values()):
                    await self._schedule_stop_locked(handle)

    async def stop_streams(self, subscription_ids: Iterable[str]) -> None:
        """Stop polling tasks for the provided subscription identifiers."""

        async with self._lock:
            for subscription_id in subscription_ids:
                handle = self._handles.get(subscription_id)
                if handle is None:
                    continue
                await self._schedule_stop_locked(handle)

    async def _schedule_stop_locked(self, handle: _StreamHandle) -> None:
        """Mark a handle for shutdown and detach bookkeeping state."""

        if handle.subscription_id not in self._handles:
            return
        LOGGER.info(
            "Stopping polling stream for subscription %s", handle.subscription_id
        )
        self._handles.pop(handle.subscription_id, None)
        self._diagnostics.pop(handle.subscription_id, None)
        handle.stop_event.set()
        # Remove per-client bookkeeping entries referencing the handle
        for key in [
            key
            for key in self._client_topics
            if key[1] == handle.subscription_id
        ]:
            self._client_topics.pop(key, None)
        for client_id, subscriptions in self._client_subscriptions.items():
            subscriptions.discard(handle.subscription_id)
        task = handle.task
        if task is not None and not task.done():
            task.add_done_callback(lambda _: None)

    async def _run_stream(self, handle: _StreamHandle) -> None:
        LOGGER.info(
            "Starting polling stream for subscription %s", handle.subscription_id
        )
        loop = asyncio.get_running_loop()
        try:
            while not handle.stop_event.is_set():
                (
                    topic_groups,
                    symbol,
                    timeframe,
                    fetch_dom,
                    fetch_ticker,
                    fetch_latest_price,
                    fetch_bar,
                ) = (
                    await self._snapshot_stream_requirements(handle.subscription_id)
                )
                if topic_groups is None:
                    return
                updates: list[tuple[str, Mapping[str, Any]]] = []
                error: Exception | None = None
                start = loop.time()
                try:
                    if fetch_dom:
                        dom_snapshot = await self._client.fetch_latest_dom(
                            symbol, subscription_id=handle.subscription_id
                        )
                        dom_payload = dom_snapshot.model_dump()
                        dom_broadcast = dict(dom_payload)
                        if topic_groups.get("market.dom"):
                            updates.append(("market.dom", dom_broadcast))
                        if topic_groups.get("market.depth"):
                            updates.append(("market.depth", dom_broadcast))
                    if fetch_ticker:
                        ticker_snapshot = await self._client.fetch_latest_ticker(
                            symbol, subscription_id=handle.subscription_id
                        )
                        ticker_payload = ticker_snapshot.model_dump()
                        ticker_broadcast = dict(ticker_payload)
                        updates.append(("market.ticker", ticker_broadcast))
                    if fetch_latest_price:
                        price_snapshot = await self._client.fetch_latest_price(
                            symbol, subscription_id=handle.subscription_id
                        )
                        price_payload = price_snapshot.model_dump()
                        price_broadcast = dict(price_payload)
                        updates.append(("market.price.latest", price_broadcast))
                    if fetch_bar:
                        bar_snapshot = await self._client.fetch_latest_bar(
                            symbol,
                            subscription_id=handle.subscription_id,
                            timeframe=timeframe,
                        )
                        bar_payload = bar_snapshot.model_dump()
                        bar_broadcast = await self._repair_bar_gap_payload(
                            handle,
                            dict(bar_payload),
                            symbol=symbol,
                            timeframe=timeframe,
                        )
                        updates.append(("market.bar", bar_broadcast))
                except MarketDataServiceError as exc:
                    error = exc
                    LOGGER.debug(
                        "Polling subscription %s failed: %s",
                        handle.subscription_id,
                        exc,
                    )
                except Exception as exc:  # pragma: no cover - defensive logging
                    error = exc
                    LOGGER.exception(
                        "Unexpected error while polling subscription %s",
                        handle.subscription_id,
                    )

                applied = False
                if updates:
                    applied = await self._commit_updates(
                        handle.subscription_id,
                        updates,
                        topic_groups,
                        symbol,
                        timeframe,
                    )

                latency = loop.time() - start
                await self._record_poll_outcome(
                    handle,
                    had_updates=applied,
                    latency=latency,
                    error=error,
                )

                try:
                    await asyncio.wait_for(
                        handle.stop_event.wait(), timeout=handle.current_interval
                    )
                except asyncio.TimeoutError:
                    continue
        finally:
            LOGGER.info(
                "Polling stream for subscription %s stopped", handle.subscription_id
            )

    async def _snapshot_stream_requirements(
        self, subscription_id: str
    ) -> tuple[
        dict[str, set[str]] | None,
        str,
        str | None,
        bool,
        bool,
        bool,
        bool,
    ]:
        async with self._lock:
            handle = self._handles.get(subscription_id)
            if handle is None:
                return (None, "", None, False, False, False, False)
            active_topics = {
                topic for topic, count in handle.topic_counts.items() if count > 0
            }
            topic_groups: dict[str, set[str]] = {}
            for topic in active_topics:
                base = handle.topic_map.get(topic)
                if base is None:
                    parsed = parse_market_topic(topic)
                    base = parsed.base if parsed is not None else topic
                topic_groups.setdefault(base, set()).add(topic)
            fetch_dom = handle.enable_dom and any(
                base in topic_groups for base in ("market.dom", "market.depth")
            )
            fetch_ticker = handle.enable_ticker and "market.ticker" in topic_groups
            fetch_latest_price = (
                handle.enable_latest_price and "market.price.latest" in topic_groups
            )
            fetch_bar = handle.enable_bars and "market.bar" in topic_groups
            return (
                topic_groups,
                handle.symbol,
                handle.timeframe,
                fetch_dom,
                fetch_ticker,
                fetch_latest_price,
                fetch_bar,
            )

    async def _commit_updates(
        self,
        subscription_id: str,
        updates: list[tuple[str, Mapping[str, Any]]],
        topic_groups: Mapping[str, set[str]],
        symbol: str,
        timeframe: str | None,
    ) -> bool:
        broadcasts: list[tuple[str, Mapping[str, Any]]] = []
        async with self._lock:
            handle = self._handles.get(subscription_id)
            if handle is None:
                return False
            for event, payload in updates:
                if event == "market.dom" or event == "market.depth":
                    if not payload:
                        continue
                    if event == "market.dom":
                        if handle.last_dom == payload:
                            continue
                    else:
                        if handle.last_depth == payload:
                            continue
                    targets = topic_groups.get(event)
                    if event == "market.dom":
                        handle.last_dom = dict(payload)
                    else:
                        handle.last_depth = dict(payload)
                    if targets:
                        for target in targets:
                            broadcasts.append((target, payload))
                elif event == "market.ticker":
                    if handle.last_ticker == payload:
                        continue
                    handle.last_ticker = dict(payload)
                    targets = topic_groups.get(event)
                    if targets:
                        for target in targets:
                            broadcasts.append((target, payload))
                elif event == "market.price.latest":
                    if handle.last_latest_price == payload:
                        continue
                    handle.last_latest_price = dict(payload)
                    targets = topic_groups.get(event)
                    if targets:
                        for target in targets:
                            broadcasts.append((target, payload))
                elif event == "market.bar":
                    if handle.last_bar == payload or _bar_payload_equivalent(handle.last_bar, payload):
                        continue
                    handle.last_bar = dict(payload)
                    targets = topic_groups.get(event)
                    if targets:
                        for target in targets:
                            broadcasts.append((target, payload))

        if not broadcasts:
            return False

        for event, payload in broadcasts:
            enriched = dict(payload)
            parsed_event = parse_market_topic(event)
            if parsed_event and parsed_event.symbol:
                enriched.setdefault("symbol", parsed_event.symbol)
            else:
                enriched.setdefault("symbol", symbol)
            if timeframe is not None:
                enriched.setdefault("timeframe", timeframe)
            await self._hub.broadcast(event, enriched)

        return True

    async def _repair_bar_gap_payload(
        self,
        handle: _StreamHandle,
        payload: dict[str, Any],
        *,
        symbol: str,
        timeframe: str | None,
    ) -> dict[str, Any]:
        previous_ts = _parse_bar_timestamp(handle.last_bar)
        latest_ts = _parse_bar_timestamp(payload)
        if previous_ts is None or latest_ts is None or latest_ts <= previous_ts:
            return payload

        interval_seconds = _resolve_bar_interval_seconds(
            timeframe,
            payload=payload,
            previous=handle.last_bar,
        )
        if interval_seconds is None or interval_seconds <= 0:
            return payload
        if (latest_ts - previous_ts).total_seconds() <= interval_seconds * 1.5:
            return payload

        duration_seconds = max(
            interval_seconds * 12,
            int((latest_ts - previous_ts).total_seconds()) + interval_seconds * 2,
        )
        try:
            snapshot = await self._client.fetch_kline(
                symbol=symbol,
                interval_seconds=interval_seconds,
                duration_seconds=duration_seconds,
                timeframe=timeframe,
                end=latest_ts,
            )
        except MarketDataServiceError as exc:
            LOGGER.debug(
                "Unable to repair bar gap for %s: %s",
                handle.subscription_id,
                exc,
            )
            return payload
        except Exception:
            LOGGER.exception(
                "Unexpected error while repairing bar gap for %s",
                handle.subscription_id,
            )
            return payload

        repaired_bars: list[dict[str, Any]] = []
        for item in getattr(snapshot, "items", []) or []:
            if hasattr(item, "model_dump"):
                record = item.model_dump()
            elif isinstance(item, Mapping):
                record = dict(item)
            else:
                continue
            record_ts = _parse_bar_timestamp(record)
            if record_ts is None:
                continue
            if previous_ts < record_ts <= latest_ts:
                repaired_bars.append(record)

        if len(repaired_bars) <= 1:
            return payload

        repaired_bars.sort(key=lambda item: _parse_bar_timestamp(item) or latest_ts)
        enriched = dict(payload)
        enriched["bars"] = repaired_bars
        enriched["is_snapshot"] = True
        enriched.setdefault("interval_seconds", interval_seconds)
        enriched.setdefault("duration_seconds", duration_seconds)
        LOGGER.info(
            "Repaired market bar gap for %s with %s bars",
            handle.subscription_id,
            len(repaired_bars),
            extra={
                "event": "market_stream.bar_gap_repaired",
                "subscription_id": handle.subscription_id,
                "symbol": symbol,
                "timeframe": timeframe,
                "previous_timestamp": previous_ts.isoformat(),
                "latest_timestamp": latest_ts.isoformat(),
                "bar_count": len(repaired_bars),
            },
        )
        return enriched

    async def _record_poll_outcome(
        self,
        handle: _StreamHandle,
        *,
        had_updates: bool,
        latency: float,
        error: Exception | None,
    ) -> None:
        async with self._lock:
            diagnostics = self._diagnostics.get(handle.subscription_id)
            if diagnostics is not None:
                diagnostics.poll_count += 1
                diagnostics.last_latency = latency
                if had_updates:
                    diagnostics.update_count += 1
                if error is not None:
                    diagnostics.error_count += 1
                    diagnostics.last_error = str(error)

            if error is None and had_updates:
                handle.current_interval = max(
                    handle.min_interval,
                    handle.current_interval * self._throttle_recovery,
                )
            elif error is None:
                handle.current_interval = min(
                    handle.max_interval,
                    handle.current_interval * self._throttle_backoff,
                )
            else:
                handle.current_interval = min(
                    handle.max_interval,
                    handle.current_interval * self._throttle_backoff,
                )

            if diagnostics is not None:
                diagnostics.current_interval = handle.current_interval

    async def get_diagnostics(
        self, subscription_id: str | None = None
    ) -> dict[str, MarketStreamDiagnostics] | MarketStreamDiagnostics | None:
        """Return a snapshot of polling diagnostics for active streams."""

        async with self._lock:
            if subscription_id is not None:
                diagnostics = self._diagnostics.get(subscription_id)
                if diagnostics is None:
                    return None
                return replace(diagnostics)
            return {
                key: replace(diagnostics)
                for key, diagnostics in self._diagnostics.items()
            }


def _parse_bar_timestamp(payload: Mapping[str, Any] | None) -> datetime | None:
    if not isinstance(payload, Mapping):
        return None
    value = payload.get("timestamp")
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, str):
        token = value.strip()
        if not token:
            return None
        if token.endswith("Z"):
            token = f"{token[:-1]}+00:00"
        try:
            timestamp = datetime.fromisoformat(token)
        except ValueError:
            return None
    else:
        return None
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def _resolve_bar_interval_seconds(
    timeframe: str | None,
    *,
    payload: Mapping[str, Any] | None = None,
    previous: Mapping[str, Any] | None = None,
) -> int | None:
    for source in (payload, previous):
        if isinstance(source, Mapping):
            value = source.get("interval_seconds") or source.get("intervalSeconds")
            if isinstance(value, (int, float)) and value > 0:
                return int(value)
            if isinstance(value, str):
                try:
                    parsed = int(float(value))
                except ValueError:
                    parsed = 0
                if parsed > 0:
                    return parsed

    token = str(timeframe or "").strip().lower()
    if token.startswith("bar_"):
        token = token[4:]
    if not token:
        return None
    unit = token[-1]
    number = token[:-1]
    if not number.isdigit():
        return None
    value = int(number)
    factors = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
    }
    factor = factors.get(unit)
    if factor is None:
        return None
    return max(1, value * factor)


def _bar_payload_equivalent(
    left: Mapping[str, Any] | None,
    right: Mapping[str, Any] | None,
) -> bool:
    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        return False
    if _parse_bar_timestamp(left) != _parse_bar_timestamp(right):
        return False
    for field in ("open", "high", "low", "close", "volume"):
        if left.get(field) != right.get(field):
            return False
    return True
