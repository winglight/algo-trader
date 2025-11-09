"""WebSocket routes for the FastAPI backend."""

from __future__ import annotations

import copy
import inspect
import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
import logging
from typing import Any
from collections.abc import Mapping, Sequence

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from starlette.websockets import WebSocketState

from ..pricing import PriceNormalizer
from ..websocket import (
    WebSocketHub,
    _ensure_market_payload_normalized,
)
from ..market_subscriptions import MarketSubscriptionCoordinator, SubscriptionDetails
from ..market_stream import MarketSubscriptionStreamManager
from ..market_data import MarketDataServiceError, MarketDataServiceResponseError

router = APIRouter()
LOGGER = logging.getLogger(__name__)

_PRICE_NORMALIZER = PriceNormalizer()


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
        "capabilities": {
            "enable_dom": record.enable_dom,
            "enable_ticker": record.enable_ticker,
            "enable_bars": record.enable_bars,
        },
    }
    if record.timeframe is not None:
        payload["timeframe"] = record.timeframe
    if record.metadata:
        payload["metadata"] = dict(record.metadata)
    canonical_streams: Mapping[str, Any] = {}
    if details.streams:
        payload["streams"] = _json_safe(details.streams)
        if isinstance(details.streams, Mapping):
            canonical_streams = details.streams
    if record.subscribers:
        payload["subscribers"] = [
            _json_safe(entry) for entry in record.subscribers
        ]

    def _prepare_stream(stream_key: str) -> dict[str, Any] | None:
        stream_entry = canonical_streams.get(stream_key)
        if stream_entry is None:
            return None
        metadata: dict[str, Any] = {}
        payload_value: Any
        if isinstance(stream_entry, Mapping):
            payload_value = stream_entry.get("payload")
            if isinstance(payload_value, Mapping):
                prepared_payload: Any = dict(payload_value)
            elif payload_value is not None:
                prepared_payload = payload_value
            else:
                prepared_payload = {
                    key: stream_entry[key] for key in stream_entry.keys() if key != "metadata"
                }
            entry_metadata = stream_entry.get("metadata")
            if isinstance(entry_metadata, Mapping):
                metadata.update(entry_metadata)
        else:
            prepared_payload = stream_entry
        if not isinstance(prepared_payload, Mapping):
            return None
        prepared = dict(prepared_payload)
        raw_metadata = prepared.get("metadata")
        if isinstance(raw_metadata, Mapping):
            metadata.update(raw_metadata)
        if isinstance(record.metadata, Mapping):
            metadata.update(record.metadata)
        if metadata:
            prepared["metadata"] = metadata
        else:
            prepared.pop("metadata", None)
        identity_fields: dict[str, Any] = {
            "symbol": record.symbol,
            "sec_type": record.sec_type,
            "subscription_id": record.subscription_id,
            "timeframe": record.timeframe,
        }
        for key, value in identity_fields.items():
            if value is not None:
                prepared.setdefault(key, value)
        return prepared

    base_streams: dict[str, Any] = {}

    dom_stream = _prepare_stream("dom")
    if dom_stream is not None:
        base_streams["market.dom"] = _ensure_market_payload_normalized(
            "market.dom",
            dom_stream,
        )
        base_streams["market.depth"] = _ensure_market_payload_normalized(
            "market.depth",
            dom_stream,
        )

    ticker_stream = _prepare_stream("ticker")
    if ticker_stream is not None:
        base_streams["market.ticker"] = _ensure_market_payload_normalized(
            "market.ticker",
            ticker_stream,
        )

    bar_stream = _prepare_stream("bars")
    if bar_stream is not None:
        base_streams["market.bar"] = _ensure_market_payload_normalized(
            "market.bar",
            bar_stream,
        )
        bar_payload = base_streams.get("market.bar")
        if isinstance(bar_payload, Mapping):
            bar_metadata = bar_payload.get("metadata")
        else:
            bar_metadata = record.metadata
    else:
        bar_metadata = record.metadata

    def _normalize_history_bars(
        entries: Sequence[Any],
        *,
        symbol: str | None,
        sec_type: str | None,
        metadata: Mapping[str, Any] | None,
    ) -> list[Any]:
        context = _PRICE_NORMALIZER.resolve(symbol, sec_type, metadata)
        normalized_entries: list[Any] = []
        for item in entries:
            if not isinstance(item, Mapping):
                normalized_entries.append(item)
                continue
            scaled = dict(item)
            for field in ("open", "high", "low", "close", "wap", "last"):
                if field not in scaled:
                    continue
                value = context.apply(scaled.get(field))
                if value is not None:
                    scaled[field] = value
            normalized_entries.append(scaled)
        return normalized_entries

    history = canonical_streams.get("historical") or canonical_streams.get("historical_bars")
    history_stream: Any | None = None
    if history is not None:
        history_metadata: dict[str, Any] = {}
        if isinstance(record.metadata, Mapping):
            history_metadata.update(record.metadata)
        if isinstance(bar_metadata, Mapping):
            history_metadata.update(bar_metadata)
        if isinstance(history, Mapping):
            entry_metadata = history.get("metadata")
            if isinstance(entry_metadata, Mapping):
                history_metadata.update(entry_metadata)
            history_bars = history.get("bars")
        else:
            history_bars = history
        history_payload = {
            "bars": history_bars if history_bars is not None else history,
            "metadata": history_metadata,
            "subscription_id": record.subscription_id,
        }
        if record.symbol:
            history_payload["symbol"] = record.symbol
        if record.sec_type:
            history_payload["sec_type"] = record.sec_type
        if record.timeframe is not None:
            history_payload["timeframe"] = record.timeframe
        normalized_history = _ensure_market_payload_normalized(
            "market.bar",
            history_payload,
        )
        if isinstance(normalized_history, Mapping):
            normalized_history = dict(normalized_history)
            if record.symbol:
                normalized_history["symbol"] = record.symbol
            if record.sec_type:
                normalized_history["sec_type"] = record.sec_type
            normalized_history["subscription_id"] = record.subscription_id
            if record.timeframe is not None:
                normalized_history["timeframe"] = record.timeframe
            bars = normalized_history.get("bars")
            if isinstance(bars, Sequence):
                symbol = (
                    base_streams.get("market.bar", {}).get("symbol")
                    if isinstance(base_streams.get("market.bar"), Mapping)
                    else record.symbol
                )
                sec_type = (
                    base_streams.get("market.bar", {}).get("sec_type")
                    if isinstance(base_streams.get("market.bar"), Mapping)
                    else record.sec_type
                )
                history_stream = _normalize_history_bars(
                    bars,
                    symbol=symbol if isinstance(symbol, str) else record.symbol,
                    sec_type=sec_type if isinstance(sec_type, str) else record.sec_type,
                    metadata=history_metadata,
                )
            else:
                history_stream = history
        else:
            history_stream = history

    topic_streams: dict[str, Any] = {}
    if details.topic_map:
        for topic in sorted(details.topic_map):
            base_topic = details.topic_map[topic]
            stream_payload = base_streams.get(base_topic)
            if stream_payload is None:
                continue
            topic_streams[topic] = stream_payload
    if history_stream is not None:
        topic_streams["historical_bars"] = history_stream

    payload["topics"] = sorted(details.topics)

    if topic_streams:
        payload["topic_streams"] = _json_safe(topic_streams)
        LOGGER.info(
            "Including stream keys for subscription %s: %s",
            record.subscription_id,
            ", ".join(sorted(topic_streams.keys())),
        )

    return payload

    return payload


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
