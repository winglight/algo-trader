"""WebSocket routes for the FastAPI backend."""

from __future__ import annotations

import copy
import inspect
import uuid
import asyncio
from datetime import date, datetime, time, timezone
from decimal import Decimal
import logging
from typing import Any
from collections.abc import Mapping, Sequence
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from starlette.websockets import WebSocketState

from src.server.websocket import WebSocketHub
from src.server.market_subscriptions import MarketSubscriptionCoordinator, SubscriptionDetails
from src.server.market_stream import MarketSubscriptionStreamManager
from src.server.market_data import MarketDataServiceError, MarketDataServiceResponseError

router = APIRouter()
LOGGER = logging.getLogger(__name__)

@router.websocket("/ws")
async def websocket_legacy(websocket: WebSocket) -> None:
    """Legacy WebSocket endpoint that redirects to /ws/events."""
    # Accept the connection first, then immediately close with redirect message
    await websocket.accept()
    await websocket.close(
        code=status.WS_1014_BAD_GATEWAY, 
        reason="Please connect to /ws/events instead"
    )


@router.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    """Handle incoming WebSocket connections for real-time events."""

    app = websocket.app
    settings = getattr(app.state, "settings", None)
    hub: WebSocketHub | None = getattr(app.state, "websocket_hub", None)
    coordinator: MarketSubscriptionCoordinator | None = getattr(
        app.state, "market_subscription_coordinator", None
    )
    stream_manager: MarketSubscriptionStreamManager | None = getattr(
        app.state, "market_stream_manager", None
    )
    if settings is None or hub is None:
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR, reason="Server not ready")
        return

    metadata: dict[str, Any] = {}

    client_id = websocket.query_params.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        client_id = uuid.uuid4().hex

    await websocket.accept()
    LOGGER.info("WebSocket client %s connected", client_id)
    await hub.register_client(client_id, websocket, user=metadata)
    signal_monitor_task: asyncio.Task[None] | None = None

    try:
        await _send_json_safe(
            websocket,
            {
                "type": "welcome",
                "client_id": client_id,
                "username": metadata.get("username"),
                "roles": metadata.get("roles", []),
                "topics": await hub.list_subscriptions(client_id),
            },
        )

        while True:
            try:
                payload = await websocket.receive_json()
                LOGGER.info("Received WebSocket payload from %s: %s", client_id, payload)
            except ValueError:
                LOGGER.warning("Invalid JSON payload received from %s", client_id)
                await _send_json_safe(
                    websocket, {"type": "error", "message": "Invalid JSON payload"}
                )
                continue
            if not isinstance(payload, dict):
                LOGGER.warning("Non-object payload received from %s: %s", client_id, payload)
                await _send_json_safe(
                    websocket, {"type": "error", "message": "Payload must be an object"}
                )
                continue

            action = str(payload.get("action") or "").lower()

            if action == "services.refresh":
                refresh_callback = getattr(app.state, "refresh_service_status_cache", None)
                if not callable(refresh_callback):
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "action": "services.refresh",
                            "message": "Service refresh is unavailable",
                        },
                    )
                    continue

                try:
                    result = refresh_callback()
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:
                    LOGGER.exception("Failed to refresh service status cache: %s", exc)
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "action": "services.refresh",
                            "message": f"Failed to refresh services: {exc}",
                        },
                    )
                else:
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "ack",
                            "action": "services.refresh",
                        },
                    )
                continue

            response = await hub.route_message(client_id, payload)
            if response is None:
                LOGGER.debug("No response generated for payload from %s", client_id)
                continue

            subscribed_topics: list[str] = []
            if action == "subscribe":
                raw_topics = response.get("topics")
                if isinstance(raw_topics, list):
                    subscribed_topics = [
                        topic for topic in raw_topics if isinstance(topic, str)
                    ]
                elif isinstance(raw_topics, str):
                    subscribed_topics = [raw_topics]
            strategy_market_topics: list[str] = []

            if (
                coordinator
                and action == "subscribe"
                and response.get("type") == "ack"
                and response.get("action") == "subscribe"
            ):
                raw_symbol = payload.get("symbol")
                symbol = raw_symbol.strip() if isinstance(raw_symbol, str) else ""
                raw_timeframe = payload.get("timeframe")
                timeframe = (
                    raw_timeframe.strip()
                    if isinstance(raw_timeframe, str) and raw_timeframe.strip()
                    else None
                )
                topics = subscribed_topics or []
                if coordinator.topics_require_symbol(topics):
                    if not symbol:
                        await hub.unsubscribe(client_id, topics)
                        await _send_json_safe(
                            websocket,
                            {
                                "type": "error",
                                "action": "subscribe",
                                "message": "Symbol is required for market data subscriptions",
                            },
                        )
                        continue
                    try:
                        details = await coordinator.subscribe(
                            client_id,
                            symbol=symbol,
                            timeframe=timeframe,
                            topics=topics,
                        )
                    except MarketDataServiceError as exc:
                        await hub.unsubscribe(client_id, topics)
                        message = (
                            exc.detail
                            if isinstance(exc, MarketDataServiceResponseError)
                            else str(exc)
                        )
                        await _send_json_safe(
                            websocket,
                            {
                                "type": "error",
                                "action": "subscribe",
                                "message": message
                                or "Failed to start market data subscription",
                            },
                        )
                        continue

                    if details is not None:
                        response.update(
                            _build_subscription_ack(details)
                        )
                        if stream_manager is not None:
                            try:
                                await stream_manager.register_subscription(
                                    client_id,
                                    details,
                                )
                            except Exception as exc:  # pragma: no cover - defensive
                                LOGGER.warning(
                                    "Failed to register polling stream for subscription %s: %s",
                                    details.record.subscription_id,
                                    exc,
                                )

            if action == "subscribe" and response.get("type") == "ack":
                strategy_market_topics = [
                    topic
                    for topic in subscribed_topics
                    if topic.endswith("strategy.market_data")
                ]

            if (
                coordinator
                and action == "unsubscribe"
                and response.get("type") == "ack"
                and response.get("action") == "unsubscribe"
            ):
                topics = response.get("topics") or []
                LOGGER.info(
                    "Client %s unsubscribed from topics: %s",
                    client_id,
                    ", ".join(topics) if topics else "<none>",
                )
                to_stop = await coordinator.unsubscribe(client_id, topics)
                if stream_manager is not None:
                    await stream_manager.remove_topics(client_id, topics)
                    if to_stop:
                        await stream_manager.stop_streams(to_stop)

            if action == "subscribe" and response.get("type") == "ack":
                subscribed_topics = response.get("topics") or []
                if isinstance(subscribed_topics, list) and "audit.signal_monitor" in subscribed_topics:
                    strategy_filter = str(payload.get("strategy_filter") or "active").strip().lower()
                    if strategy_filter not in {"active", "enabled"}:
                        strategy_filter = "active"
                    interval_seconds = _coerce_interval_seconds(payload.get("interval_seconds"))
                    if signal_monitor_task is not None and not signal_monitor_task.done():
                        signal_monitor_task.cancel()
                    signal_monitor_task = asyncio.create_task(
                        _push_audit_signal_monitor_updates(
                            app,
                            hub,
                            client_id,
                            strategy_filter=strategy_filter,
                            interval_seconds=interval_seconds,
                        )
                    )

            if action == "unsubscribe" and response.get("type") == "ack":
                unsubscribed_topics = response.get("topics") or []
                if isinstance(unsubscribed_topics, list) and "audit.signal_monitor" in unsubscribed_topics:
                    if signal_monitor_task is not None and not signal_monitor_task.done():
                        signal_monitor_task.cancel()
                        signal_monitor_task = None

            LOGGER.info("Sending WebSocket response to %s: %s", client_id, response)
            await _send_json_safe(websocket, response)
            if strategy_market_topics:
                snapshot = getattr(app.state, "strategy_market_data_snapshot", None)
                if isinstance(snapshot, Mapping):
                    snapshot_payload = copy.deepcopy(snapshot)
                    timestamp_value = datetime.now(timezone.utc).isoformat()
                    for topic in strategy_market_topics:
                        await hub.send_direct(
                            client_id,
                            {
                                "type": "event",
                                "event": topic,
                                "payload": snapshot_payload,
                                "timestamp": timestamp_value,
                            },
                        )
    except WebSocketDisconnect:
        LOGGER.info("WebSocket client %s disconnected", client_id)
        pass
    finally:
        if signal_monitor_task is not None and not signal_monitor_task.done():
            signal_monitor_task.cancel()
        LOGGER.info("Cleaning up WebSocket client %s", client_id)
        await hub.unregister_client(client_id)
        if stream_manager is not None:
            await stream_manager.release_client(client_id)
        if coordinator is not None:
            await coordinator.release_client(client_id)


def _build_subscription_ack(details: SubscriptionDetails) -> dict[str, object]:
    record = details.record
    payload: dict[str, object] = {
        "subscription_id": record.subscription_id,
        "symbol": record.symbol,
        "enable_dom": record.enable_dom,
        "enable_ticker": record.enable_ticker,
        "enable_bars": record.enable_bars,
    }
    if record.timeframe is not None:
        payload["timeframe"] = record.timeframe
    if record.metadata:
        payload["metadata"] = dict(record.metadata)
    subscribers = record.subscribers
    if subscribers:
        payload["subscribers"] = [_json_safe(entry) for entry in subscribers]

    stream_entries: dict[str, Any] = {}
    for stream_name, enabled, collection in (
        ("dom", record.dom_stream_enabled, record.dom_subscribers),
        ("ticker", record.ticker_stream_enabled, record.ticker_subscribers),
        ("bars", record.bar_stream_enabled, record.bar_subscribers),
    ):
        stream_payload: dict[str, Any] = {"enabled": bool(enabled)}
        if collection:
            stream_payload["subscribers"] = [
                _json_safe(entry) for entry in collection
            ]
        stream_entries[stream_name] = stream_payload
    if stream_entries:
        payload["streams"] = stream_entries

    topics = sorted(details.topics) if details.topics else sorted(details.topic_map)
    payload["topics"] = topics

    def _canonical_stream(base_topic: str) -> str | None:
        mapping = {
            "market.dom": "dom",
            "market.depth": "dom",
            "market.ticker": "ticker",
            "market.bar": "bars",
        }
        return mapping.get(base_topic)

    topic_streams: dict[str, Any] = {}
    for topic in sorted(details.topic_map):
        base_topic = details.topic_map[topic]
        stream_type = _canonical_stream(base_topic)
        if stream_type is None:
            continue
        stream_state = stream_entries.get(stream_type, {})
        topic_streams[topic] = {
            "stream_type": stream_type,
            "enabled": stream_state.get("enabled", False),
        }
    if topic_streams:
        payload["topic_streams"] = topic_streams

    return payload


def _normalize_url(value: str | None) -> str | None:
    if not value:
        return None
    stripped = value.strip().rstrip("/")
    return stripped or None


def _base_url_from_health(health_url: str | None) -> str | None:
    if not health_url:
        return None
    parsed = urlparse(health_url)
    if not parsed.scheme or not parsed.netloc:
        return None
    path = parsed.path or ""
    if path.endswith("/healthz"):
        path = path[: -len("/healthz")]
    return f"{parsed.scheme}://{parsed.netloc}{path.rstrip('/')}"


def _resolve_service_base_url(app: Any, service: str, setting_attr: str) -> str | None:
    settings = getattr(app.state, "settings", None)
    direct = _normalize_url(getattr(settings, setting_attr, None))
    registry = getattr(app.state, "service_registry", None)
    if registry is not None:
        try:
            item = registry.get(service)
        except Exception:
            item = None
        if item is not None:
            registry_url = _base_url_from_health(getattr(item, "health_url", None))
            if registry_url:
                return registry_url
    return direct


def _coerce_interval_seconds(value: Any) -> int:
    try:
        parsed = int(value)
    except Exception:
        parsed = 15
    return max(5, min(parsed, 60))


def _as_record(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _as_list_of_records(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    items: list[dict[str, Any]] = []
    for entry in value:
        if isinstance(entry, Mapping):
            items.append(dict(entry))
    return items


def _latest_time_by_stage(details: Sequence[dict[str, Any]], stage: str) -> str | None:
    for item in reversed(details):
        if str(item.get("stage") or "") == stage:
            value = str(item.get("time") or "").strip()
            if value:
                return value
    return None


def _extract_runtime_telemetry(payload: Mapping[str, Any]) -> dict[str, Any]:
    runtime = _as_record(payload.get("runtime")) or _as_record(payload.get("snapshot")) or dict(payload)
    telemetry = _as_record(runtime.get("telemetry"))
    phases = _as_list_of_records(telemetry.get("phases"))

    def find_phase(name: str) -> dict[str, Any]:
        for phase in phases:
            if str(phase.get("name") or "").strip() == name:
                return phase
        return {}

    subscription = find_phase("subscription")
    signal = find_phase("signal_generation")
    execution = find_phase("execution")
    subscription_metrics = _as_record(subscription.get("metrics"))
    signal_metrics = _as_record(signal.get("metrics"))
    signal_logs = _as_list_of_records(signal.get("logs"))
    latest_signal_log = signal_logs[-1] if signal_logs else {}
    try:
        signals_generated = int(signal_metrics.get("signals_generated") or 0)
    except Exception:
        signals_generated = 0
    return {
        "subscription_status_code": str(subscription.get("status_code") or ""),
        "subscription_status_reason": str(subscription.get("status_reason") or ""),
        "stream_status": str(subscription_metrics.get("stream_status") or ""),
        "last_bar_at": str(subscription_metrics.get("last_bar_at") or ""),
        "signals_generated": max(0, signals_generated),
        "latest_signal_log": latest_signal_log,
        "execution_status_code": str(execution.get("status_code") or ""),
    }


async def _fetch_json(client: httpx.AsyncClient, url: str, *, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    response = await client.get(url, params=params)
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, Mapping):
        return dict(payload)
    return {}


async def _push_audit_signal_monitor_updates(
    app: Any,
    hub: WebSocketHub,
    client_id: str,
    *,
    strategy_filter: str,
    interval_seconds: int,
) -> None:
    strategy_base = _resolve_service_base_url(app, "strategy", "strategy_service_url")
    orders_base = _resolve_service_base_url(app, "orders", "orders_service_url")
    audit_base = _resolve_service_base_url(app, "audit", "audit_service_url")
    if not strategy_base or not orders_base or not audit_base:
        await hub.send_direct(
            client_id,
            {
                "type": "event",
                "event": "audit.signal_monitor",
                "payload": {
                    "ok": False,
                    "error": "监控推送初始化失败：strategy/orders/audit 服务地址不可用",
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )
        return

    started_at = datetime.now(timezone.utc).isoformat()
    poll_count = 0
    previous_last_polled_at = started_at
    states: dict[str, dict[str, Any]] = {}
    timeout = httpx.Timeout(20.0)

    async with httpx.AsyncClient(timeout=timeout) as client:
        while True:
            now_iso = datetime.now(timezone.utc).isoformat()
            try:
                strategies_payload = await _fetch_json(client, f"{strategy_base}/strategies")
                strategies = _as_list_of_records(strategies_payload.get("strategies") or strategies_payload.get("items"))
                monitored = []
                for strategy in strategies:
                    enabled = bool(strategy.get("enabled"))
                    active = bool(strategy.get("active"))
                    if not enabled:
                        continue
                    if strategy_filter == "active" and not active:
                        continue
                    monitored.append(strategy)

                runtime_payloads: list[tuple[dict[str, Any], dict[str, Any]]] = []
                for strategy in monitored:
                    strategy_id = str(strategy.get("id") or "").strip()
                    if not strategy_id:
                        continue
                    try:
                        runtime_payload = await _fetch_json(
                            client,
                            f"{strategy_base}/strategies/{strategy_id}/runtime",
                            params={"refresh": "true"},
                        )
                    except Exception:
                        runtime_payload = {}
                    runtime_payloads.append((strategy, runtime_payload))

                events_payload = await _fetch_json(
                    client,
                    f"{audit_base}/audit/events",
                    params={"from": previous_last_polled_at, "to": now_iso, "limit": 1000},
                )
                events = _as_list_of_records(events_payload.get("items"))

                orders_payload = await _fetch_json(
                    client,
                    f"{orders_base}/orders",
                    params={"page": 1, "page_size": 300, "start": previous_last_polled_at, "end": now_iso},
                )
                orders = _as_list_of_records(orders_payload.get("items"))

                strategy_ref_map: dict[str, str] = {}
                for strategy in monitored:
                    strategy_id = str(strategy.get("id") or "").strip()
                    if not strategy_id:
                        continue
                    strategy_ref_map[str(strategy_id).strip().lower()] = strategy_id
                    strategy_name = str(strategy.get("name") or "").strip().lower()
                    if strategy_name:
                        strategy_ref_map[strategy_name] = strategy_id

                delta_signal_counts: dict[str, int] = {}
                delta_risk_counts: dict[str, int] = {}
                delta_order_counts: dict[str, int] = {}
                details_by_strategy: dict[str, list[dict[str, Any]]] = {}

                def append_detail(strategy_id: str, item: dict[str, Any]) -> None:
                    details_by_strategy.setdefault(strategy_id, []).append(item)

                for event in events:
                    refs = [
                        str(event.get("strategy_id") or "").strip().lower(),
                        str(_as_record(event.get("params")).get("strategy_id") or "").strip().lower(),
                        str(_as_record(event.get("params")).get("strategy_name") or "").strip().lower(),
                    ]
                    strategy_id = ""
                    for ref in refs:
                        if ref and ref in strategy_ref_map:
                            strategy_id = strategy_ref_map[ref]
                            break
                    if not strategy_id:
                        continue
                    stage = str(event.get("stage") or "").lower()
                    event_name = str(event.get("event_name") or "")
                    event_name_lower = event_name.lower()
                    event_time = str(event.get("event_time") or now_iso)
                    if stage == "strategy_pipeline" or "signal" in event_name_lower:
                        delta_signal_counts[strategy_id] = delta_signal_counts.get(strategy_id, 0) + 1
                        append_detail(strategy_id, {"time": event_time, "stage": "signal", "message": event_name, "metadata": _as_record(event.get("params"))})
                    elif stage == "risk_pipeline":
                        delta_risk_counts[strategy_id] = delta_risk_counts.get(strategy_id, 0) + 1
                        append_detail(strategy_id, {"time": event_time, "stage": "risk", "message": event_name, "metadata": _as_record(event.get("params"))})
                    elif stage == "order_pipeline":
                        delta_order_counts[strategy_id] = delta_order_counts.get(strategy_id, 0) + 1
                        append_detail(strategy_id, {"time": event_time, "stage": "order", "message": event_name, "metadata": _as_record(event.get("params"))})

                for order in orders:
                    strategy_ref = str(order.get("strategy") or order.get("strategy_name") or "").strip().lower()
                    strategy_id = strategy_ref_map.get(strategy_ref, "")
                    if not strategy_id:
                        continue
                    delta_order_counts[strategy_id] = delta_order_counts.get(strategy_id, 0) + 1
                    append_detail(
                        strategy_id,
                        {
                            "time": str(order.get("created_at") or order.get("updated_at") or now_iso),
                            "stage": "order",
                            "message": f"{str(order.get('side') or '').upper()} {str(order.get('symbol') or '')} {str(order.get('status') or '')}".strip(),
                            "metadata": {
                                "order_id": order.get("id") or order.get("order_id"),
                                "order_source": order.get("order_source"),
                                "strategy_name": order.get("strategy_name"),
                            },
                        },
                    )

                for strategy, runtime_payload in runtime_payloads:
                    strategy_id = str(strategy.get("id") or "").strip()
                    if not strategy_id:
                        continue
                    existing = states.get(strategy_id) or {
                        "strategy_id": strategy_id,
                        "strategy_name": str(strategy.get("name") or strategy_id),
                        "strategy_type": str(strategy.get("strategy_type") or ""),
                        "active": bool(strategy.get("active")),
                        "enabled": bool(strategy.get("enabled")),
                        "poll_count": 0,
                        "subscription_healthy_count": 0,
                        "signal_count": 0,
                        "risk_count": 0,
                        "order_count": 0,
                        "last_subscription_at": None,
                        "last_signal_at": None,
                        "last_risk_at": None,
                        "last_order_at": None,
                        "latest_status": "unknown",
                        "details": [],
                    }
                    telemetry = _extract_runtime_telemetry(runtime_payload)
                    details: list[dict[str, Any]] = list(existing.get("details") or [])
                    details.extend(details_by_strategy.get(strategy_id, []))
                    latest_signal_log = _as_record(telemetry.get("latest_signal_log"))
                    signal_message = str(latest_signal_log.get("message") or "").strip()
                    if signal_message:
                        details.append(
                            {
                                "time": str(latest_signal_log.get("time") or latest_signal_log.get("ts") or now_iso),
                                "stage": "signal",
                                "message": signal_message,
                                "metadata": _as_record(latest_signal_log.get("details")),
                            }
                        )
                    details.append(
                        {
                            "time": now_iso,
                            "stage": "subscription",
                            "message": f"{str(telemetry.get('subscription_status_code') or 'unknown')} {str(telemetry.get('subscription_status_reason') or '')}".strip(),
                            "metadata": {
                                "stream_status": telemetry.get("stream_status"),
                                "last_bar_at": telemetry.get("last_bar_at"),
                                "execution_status": telemetry.get("execution_status_code"),
                            },
                        }
                    )
                    details = details[-120:]
                    runtime_signals = int(telemetry.get("signals_generated") or 0)
                    existing_signal_count = int(existing.get("signal_count") or 0)
                    runtime_delta = max(0, runtime_signals - existing_signal_count)
                    existing.update(
                        {
                            "strategy_name": str(strategy.get("name") or strategy_id),
                            "strategy_type": str(strategy.get("strategy_type") or ""),
                            "active": bool(strategy.get("active")),
                            "enabled": bool(strategy.get("enabled")),
                            "poll_count": int(existing.get("poll_count") or 0) + 1,
                            "subscription_healthy_count": int(existing.get("subscription_healthy_count") or 0)
                            + (1 if str(telemetry.get("subscription_status_code") or "").lower() == "ok" else 0),
                            "signal_count": existing_signal_count + delta_signal_counts.get(strategy_id, 0) + runtime_delta,
                            "risk_count": int(existing.get("risk_count") or 0) + delta_risk_counts.get(strategy_id, 0),
                            "order_count": int(existing.get("order_count") or 0) + delta_order_counts.get(strategy_id, 0),
                            "last_subscription_at": now_iso,
                            "last_signal_at": _latest_time_by_stage(details, "signal") or existing.get("last_signal_at"),
                            "last_risk_at": _latest_time_by_stage(details, "risk") or existing.get("last_risk_at"),
                            "last_order_at": _latest_time_by_stage(details, "order") or existing.get("last_order_at"),
                            "latest_status": str(telemetry.get("subscription_status_code") or "unknown"),
                            "details": details,
                        }
                    )
                    states[strategy_id] = existing

                rows = sorted(states.values(), key=lambda item: str(item.get("strategy_name") or ""))
                summary = {
                    "strategy_count": len(rows),
                    "subscription_healthy_total": sum(int(item.get("subscription_healthy_count") or 0) for item in rows),
                    "signal_total": sum(int(item.get("signal_count") or 0) for item in rows),
                    "risk_total": sum(int(item.get("risk_count") or 0) for item in rows),
                    "order_total": sum(int(item.get("order_count") or 0) for item in rows),
                }

                poll_count += 1
                previous_last_polled_at = now_iso

                await hub.send_direct(
                    client_id,
                    {
                        "type": "event",
                        "event": "audit.signal_monitor",
                        "payload": {
                            "ok": True,
                            "monitor_started_at": started_at,
                            "monitor_last_polled_at": now_iso,
                            "monitor_poll_count": poll_count,
                            "strategy_filter": strategy_filter,
                            "summary": summary,
                            "strategies": rows,
                        },
                        "timestamp": now_iso,
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await hub.send_direct(
                    client_id,
                    {
                        "type": "event",
                        "event": "audit.signal_monitor",
                        "payload": {
                            "ok": False,
                            "monitor_started_at": started_at,
                            "monitor_last_polled_at": now_iso,
                            "monitor_poll_count": poll_count,
                            "strategy_filter": strategy_filter,
                            "error": f"监控推送失败: {exc}",
                            "strategies": sorted(states.values(), key=lambda item: str(item.get("strategy_name") or "")),
                        },
                        "timestamp": now_iso,
                    },
                )
            await asyncio.sleep(interval_seconds)


async def _send_json_safe(websocket: WebSocket, data: Any) -> None:
    if websocket.application_state == WebSocketState.DISCONNECTED:
        raise WebSocketDisconnect()

    try:
        await websocket.send_json(_json_safe(data))
    except WebSocketDisconnect:
        raise
    except RuntimeError as exc:
        LOGGER.debug("WebSocket send skipped because connection is closing: %s", exc)
        raise WebSocketDisconnect() from exc
    except Exception as exc:  # pragma: no cover - defensive network cleanup
        LOGGER.warning("Unexpected error while sending WebSocket message: %s", exc)
        raise WebSocketDisconnect() from exc


def _json_safe(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_safe(item) for item in value]
    return str(value)
