"""Background streaming of market data streams for WebSocket clients."""

from __future__ import annotations

import asyncio
import logging
import httpx
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta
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
    """Runtime diagnostics for a single source stream."""

    subscription_id: str
    poll_count: int = 0
    source_event_count: int = 0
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
    """Bridge own Market SSE to WebSocket when Redis forwarding is unavailable."""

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
        redis_manager=None,
        signals=None,
    ) -> None:
        self._hub = hub
        self._coordinator = coordinator
        self._client = client
        # Deprecated interval/backoff arguments stay accepted for deployed
        # configuration compatibility; SSE never schedules data acquisition.
        self._default_interval = self._min_interval = self._max_interval = 0.0
        self._lock = asyncio.Lock()
        self._handles: dict[str, _StreamHandle] = {}
        self._client_topics: dict[tuple[str, str], set[str]] = {}
        self._client_subscriptions: dict[str, set[str]] = {}
        self._diagnostics: dict[str, MarketStreamDiagnostics] = {}
        self._tasks = set()
        self._source_task = None
        self._source_epoch = 0
        self._chart_deliveries = {}
        if signals is None and redis_manager is not None:
            from ati_shared_sdk.common.change_signals import ChangeSignals
            signals = ChangeSignals(redis_manager)
        self._signals = signals

    async def register_subscription(
        self, client_id: str, details: SubscriptionDetails
    ) -> None:
        """Ensure an SSE consumer exists for the subscription."""
        if self._signals is not None and self._source_task is None:
            from ati_shared_sdk.common.change_workers import run_change_worker
            async def resume(_subjects=None):
                await self.resume_sources()
            self._source_task = asyncio.create_task(run_change_worker(self._signals,resume,
                topics={'runner.connection','runner.options.context'},logger=LOGGER,
                registry_services={'market-data','broker-runner'}))

        topics = set(details.topics or [])
        if not topics and details.topic_map:
            topics.update(details.topic_map.keys())
        record = details.record
        stream_states = (
            dict(details.streams)
            if isinstance(details.streams, Mapping)
            else {}
        )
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

            if not handle.enable_dom:
                handle.last_dom = handle.last_depth = None
            if not handle.enable_ticker:
                handle.last_ticker = None
            if not handle.enable_latest_price:
                handle.last_latest_price = None
            if not handle.enable_bars:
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
                handle.task = self._start_stream_task(handle)

        # A second client can join while the native market is quiet. Replay
        # retained state for this actual subscription without another HTTP read.
        cached = {'market.dom':handle.last_dom,'market.depth':handle.last_depth,
            'market.ticker':handle.last_ticker,'market.price.latest':handle.last_latest_price,'market.bar':handle.last_bar}
        for topic in topics:
            parsed = parse_market_topic(topic)
            base = handle.topic_map.get(topic) or (parsed.base if parsed is not None else topic)
            payload = cached.get(base)
            if isinstance(payload,Mapping):
                replay = dict(payload,subscription_id=handle.subscription_id,symbol=handle.symbol,delivery_kind='CACHED')
                if handle.timeframe is not None:
                    replay.setdefault('timeframe',handle.timeframe)
                await self._hub.broadcast(topic,replay)

    async def catch_up_chart(self, client_id, details, cursor, *, native_reader=None):
        """One native history read on a verified chart subscription, never polling."""
        record = details.record
        topic = 'market.bar-' + record.symbol
        request_id = cursor.get('request_id') if isinstance(cursor, Mapping) else None
        async def status(ok, code=None, context=None):
            await asyncio.wait_for(self._hub.send_direct(client_id, {'type': 'chart_catchup', 'version': 1,
                'request_id': request_id, 'symbol': record.symbol, 'timeframe': record.timeframe,
                'ok': ok, 'code': code, 'context':context}), 3)
        try:
            if (not isinstance(cursor, Mapping) or set(cursor) != {'version', 'after', 'request_id', 'context'}
                    or cursor['version'] != 1 or not isinstance(request_id, str)
                    or not 1 <= len(request_id) <= 64):
                raise ValueError('invalid catch-up request')
            if (record.sec_type != 'STK' or record.timeframe not in {'1m', 'bar_1m'}
                    or topic not in details.topics):
                raise ValueError('catch-up only supports subscribed native stock minute bars')
            async with self._lock:
                handle = self._handles.get(record.subscription_id)
                epoch, client = self._source_epoch, self._client
                def current():
                    return (handle is not None and self._handles.get(record.subscription_id) is handle
                        and not handle.stop_event.is_set() and self._source_epoch == epoch
                        and self._client is client and handle.symbol == record.symbol
                        and handle.timeframe == record.timeframe
                        and topic in self._client_topics.get((client_id, record.subscription_id), set()))
                if not current():
                    raise ValueError('chart ownership changed')
            async def deliver(message):
                # Reserve a generation-owned send while locked, then perform
                # socket I/O outside the global subscription lock. Revocation
                # cancels this exact delivery before it can finish.
                async with self._lock:
                    if not current():
                        raise ValueError('chart delivery ownership changed')
                    pending = asyncio.create_task(self._hub.send_direct(client_id, message))
                    delivery = {'client_id':client_id, 'subscription_id':record.subscription_id,
                        'handle':handle, 'revoked':False}
                    self._chart_deliveries[pending] = delivery
                try:
                    await asyncio.wait_for(pending, 3)
                except asyncio.CancelledError:
                    if delivery['revoked'] or not current():
                        raise ValueError('chart delivery was revoked') from None
                    raise
                finally:
                    self._chart_deliveries.pop(pending, None)
                async with self._lock:
                    if not current():
                        raise ValueError('chart source changed while delivering')
            if cursor['after'] is None:
                if not callable(native_reader):
                    raise ValueError('scoped native chart reader unavailable')
                async with asyncio.timeout(15):
                    context = await native_reader(mode='context', record=record,
                        expected_context=cursor['context'])
                await deliver({'type':'chart_catchup','version':1,'request_id':request_id,
                    'symbol':record.symbol,'timeframe':record.timeframe,'ok':True,'context':context})
                return
            if not isinstance(cursor['context'], dict):
                raise ValueError('recovery requires the original execution context')
            start = datetime.fromisoformat(cursor['after'].replace('Z', '+00:00'))
            end = datetime.now(timezone.utc)
            if start.tzinfo is None or not timedelta(0) < end-start <= timedelta(hours=24):
                raise ValueError('catch-up window is outside the bounded chart range')
            # The generic /market/historical endpoint is a cache, not native
            # scoped history. Never treat that cache as a native catch-up proof.
            if not callable(native_reader):
                raise ValueError('scoped native chart catch-up is unavailable')
            async with asyncio.timeout(15):
                snapshot = await native_reader(mode='history', record=record,
                    start=start, end=end, expected_context=cursor['context'])
            from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryPage
            snapshot = UnderlyingHistoryPage.model_validate(snapshot.model_dump(mode='json'))
            if (snapshot.context.model_dump(mode='json') != cursor['context']
                    or snapshot.underlying != record.symbol or snapshot.timeframe != '1Min'
                    or datetime.fromisoformat(snapshot.time_from.replace('Z','+00:00')) != start
                    or datetime.fromisoformat(snapshot.time_to.replace('Z','+00:00')) != end
                    or snapshot.coverage == 'UNAVAILABLE'):
                raise ValueError('native catch-up returned mismatched or unavailable coverage')
            rows = []
            items = snapshot.bars
            if not isinstance(items, list) or len(items) > 1500:
                raise ValueError('invalid or excessive native snapshot')
            previous = None
            for item in items:
                row = item.model_dump(mode='json') if hasattr(item, 'model_dump') else dict(item)
                row['timestamp'] = row.pop('time', row.get('timestamp'))
                at = _parse_bar_timestamp(row)
                if at is None or not start <= at <= end or previous is not None and at <= previous:
                    raise ValueError('native snapshot times are outside scope or unordered')
                if row.get('symbol', record.symbol) != record.symbol or row.get('sec_type', 'STK') != 'STK':
                    raise ValueError('native snapshot changed instrument')
                previous = at
                rows.append(row)
            await deliver( {'type': 'event', 'event': topic,
                    'payload': {'symbol':record.symbol, 'timeframe':record.timeframe,
                        'sec_type':'STK', 'is_snapshot':True, 'bars':rows,
                        'chart_catchup_version':1, 'chart_catchup_request_id':request_id,
                        'coverage_from':start.isoformat(), 'coverage_to':end.isoformat(),
                        'source':snapshot.source, 'received_at':snapshot.observed_at,
                        'source_context':snapshot.context.model_dump(mode='json')},
                    'timestamp':end.isoformat()})
            # The success receipt means this bounded native read completed,
            # not that no-trade minutes have artificial candles.
            await deliver({'type':'chart_catchup','version':1,'request_id':request_id,
                'symbol':record.symbol,'timeframe':record.timeframe,'ok':True,'context':cursor['context']})
        except asyncio.CancelledError:
            raise
        except Exception:
            # Keep typed gap state visible. Never fall back to cached/fabricated
            # candles or expose a provider exception containing private details.
            await status(False, 'CHART_CATCHUP_UNAVAILABLE')

    async def remove_topics(
        self,
        client_id: str,
        topics: Iterable[str] | None,
    ) -> None:
        """Reduce topic reference counts for a client and stop idle streams."""

        self._revoke_chart_deliveries(client_id=client_id)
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
        self._revoke_chart_deliveries(client_id=client_id)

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
        """Stop SSE consumers for the provided subscription identifiers."""

        async with self._lock:
            for subscription_id in subscription_ids:
                handle = self._handles.get(subscription_id)
                if handle is None:
                    continue
                await self._schedule_stop_locked(handle)

    def _revoke_chart_deliveries(self, *, client_id=None, handle=None):
        for pending, delivery in list(self._chart_deliveries.items()):
            if (client_id is None or delivery['client_id'] == client_id) and (
                    handle is None or delivery['handle'] is handle
                    and delivery['subscription_id'] == handle.subscription_id):
                delivery['revoked'] = True
                pending.cancel()

    async def _schedule_stop_locked(self, handle: _StreamHandle) -> None:
        """Mark a handle for shutdown and detach bookkeeping state."""
        self._revoke_chart_deliveries(handle=handle)

        if self._handles.get(handle.subscription_id) is not handle:
            return
        LOGGER.info(
            "Stopping source stream for subscription %s", handle.subscription_id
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
            task.cancel()

    def _start_stream_task(self, handle):
        task = asyncio.create_task(self._run_stream(handle))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def resume_sources(self, client=None):
        self._source_epoch += 1
        self._revoke_chart_deliveries()
        replaced = client is not None and client is not self._client
        if client is not None:
            self._client = client
        async with self._lock:
            for handle in self._handles.values():
                if replaced or handle.task is None or handle.task.done():
                    if handle.task is not None and not handle.task.done():
                        handle.task.cancel()
                    handle.stop_event.clear()
                    handle.task = self._start_stream_task(handle)

    async def close(self):
        self._revoke_chart_deliveries()
        source_task,self._source_task = self._source_task,None
        if source_task is not None:
            source_task.cancel()
        async with self._lock:
            tasks = list(self._tasks)
            for task in tasks:
                task.cancel()
            self._handles.clear()
        await asyncio.gather(*tasks,*([source_task] if source_task is not None else []),return_exceptions=True)

    async def _run_stream(self, handle: _StreamHandle) -> None:
        failures = 0
        while not handle.stop_event.is_set():
            try:
                async for packet in self._client.stream_subscription_snapshots(handle.subscription_id):
                    requirements = await self._snapshot_stream_requirements(handle.subscription_id)
                    topic_groups,symbol,timeframe,*_ = requirements
                    if topic_groups is None or packet.get('status') == 'closed':
                        return
                    updates = []
                    started = asyncio.get_running_loop().time()
                    for event,payload in packet['snapshots'].items():
                        if not isinstance(payload,Mapping):
                            continue
                        targets = (event,'market.depth') if event == 'market.dom' else (event,)
                        for target in targets:
                            if target in topic_groups:
                                value = dict(payload)
                                if target == 'market.bar':
                                    value = await self._repair_bar_gap_payload(handle,value,symbol=symbol,timeframe=timeframe)
                                updates.append((target,value))
                    if updates:
                        applied = await self._commit_updates(handle.subscription_id,updates,topic_groups,symbol,timeframe)
                        await self._record_stream_outcome(handle,had_updates=applied,
                            latency=asyncio.get_running_loop().time()-started,error=None)
                    failures = 0
                return
            except asyncio.CancelledError:
                raise
            except httpx.TransportError:
                # Only an interrupted streaming transport reconnects. Business
                # rejection waits for a registry/source or user subscription.
                await asyncio.sleep(min(30,.5*2**min(failures,6)))
                failures += 1
            except Exception as exc:
                await self._record_stream_outcome(handle,had_updates=False,latency=0,error=exc)
                LOGGER.exception('Market subscription awaits an actual source change | subscription=%s',handle.subscription_id)
                return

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
            enriched.setdefault('subscription_id',subscription_id)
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

    async def _record_stream_outcome(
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
                diagnostics.source_event_count += 1
                diagnostics.last_latency = latency
                if had_updates:
                    diagnostics.update_count += 1
                if error is not None:
                    diagnostics.error_count += 1
                    diagnostics.last_error = str(error)

            if diagnostics is not None:
                diagnostics.current_interval = 0

    async def get_diagnostics(
        self, subscription_id: str | None = None
    ) -> dict[str, MarketStreamDiagnostics] | MarketStreamDiagnostics | None:
        """Return a snapshot of source diagnostics for active streams."""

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
