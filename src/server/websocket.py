"""WebSocket gateway utilities used by the FastAPI backend."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timezone
from importlib.util import find_spec
from typing import Any, Iterable, Mapping, MutableMapping, Sequence

from fastapi import status
from fastapi.websockets import WebSocket
from starlette.websockets import WebSocketState

from .pricing import PriceNormalizationContext, PriceNormalizer
from .security import InvalidTokenError, parse_authorization_header, verify_token

LOGGER = logging.getLogger(__name__)

__all__ = ["WebSocketHub", "forward_redis_events", "authenticate_websocket"]


class WebSocketHub:
    """Manage WebSocket clients, subscriptions and event fan-out."""

    def __init__(self, *, allowed_topics: Iterable[str] | None = None) -> None:
        self._clients: MutableMapping[str, WebSocket] = {}
        self._metadata: MutableMapping[str, dict[str, Any]] = {}
        self._subscriptions: MutableMapping[str, set[str]] = defaultdict(set)
        self._lock = asyncio.Lock()
        self._allowed_topics = self._normalize_allowed_topics(allowed_topics)

    @staticmethod
    def _normalize_allowed_topics(
        topics: Iterable[str] | None,
    ) -> frozenset[str] | None:
        if topics is None:
            return None
        normalized: set[str] = set()
        for topic in topics:
            if not isinstance(topic, str):
                continue
            candidate = topic.strip()
            if candidate:
                normalized.add(candidate)
        return frozenset(normalized)

    def set_allowed_topics(self, topics: Iterable[str] | None) -> None:
        """Update the collection of topics clients are allowed to subscribe to."""

        self._allowed_topics = self._normalize_allowed_topics(topics)

    def _filter_topics(self, topics: Any) -> tuple[list[str], list[str]]:
        normalized = _normalize_topics(topics)
        if not normalized:
            return [], []
        allowed = self._allowed_topics
        if allowed is None:
            return normalized, []
        valid: list[str] = []
        rejected: list[str] = []
        for topic in normalized:
            if topic in allowed:
                valid.append(topic)
            else:
                rejected.append(topic)
        return valid, rejected

    async def register_client(
        self, client_id: str, websocket: WebSocket, *, user: Mapping[str, Any] | None = None
    ) -> None:
        """Register a newly connected WebSocket client."""

        async with self._lock:
            if client_id in self._clients:
                LOGGER.debug("Replacing existing WebSocket client: %s", client_id)
                await self._disconnect_locked(client_id)
            self._clients[client_id] = websocket
            self._metadata[client_id] = dict(user or {})
        LOGGER.info("Registered WebSocket client %s with topics %s", client_id, await self.list_subscriptions(client_id))

    async def unregister_client(self, client_id: str) -> None:
        """Remove a WebSocket client from the hub."""

        async with self._lock:
            if client_id not in self._clients:
                LOGGER.warning("Attempted to unregister unknown WebSocket client: %s", client_id)
            await self._disconnect_locked(client_id)

    async def _disconnect_locked(self, client_id: str) -> None:
        websocket = self._clients.pop(client_id, None)
        self._metadata.pop(client_id, None)
        for topic, subscribers in list(self._subscriptions.items()):
            subscribers.discard(client_id)
            if not subscribers:
                self._subscriptions.pop(topic, None)
        if not websocket:
            return

        if websocket.client_state not in {WebSocketState.CONNECTED, WebSocketState.CONNECTING}:
            return

        if websocket.application_state == WebSocketState.DISCONNECTED:
            return

        try:
            await websocket.close(code=status.WS_1000_NORMAL_CLOSURE)
        except RuntimeError as exc:
            LOGGER.debug(
                "Ignoring WebSocket close error for %s: %s",
                client_id,
                exc,
            )
        except Exception as exc:  # pragma: no cover - defensive network cleanup
            LOGGER.warning("WebSocket close failed for %s: %s", client_id, exc)

    async def subscribe(self, client_id: str, topics: Iterable[str]) -> list[str]:
        """Subscribe the client to a collection of topics."""

        normalized, _ = self._filter_topics(topics)
        async with self._lock:
            for topic in normalized:
                self._subscriptions.setdefault(topic, set()).add(client_id)
        if normalized:
            LOGGER.info("Client %s subscribed to topics: %s", client_id, ", ".join(sorted(normalized)))
        return normalized

    async def unsubscribe(self, client_id: str, topics: Iterable[str] | None = None) -> list[str]:
        """Unsubscribe the client from the provided topics or from all topics."""

        if topics is None:
            async with self._lock:
                removed = list(self._collect_and_remove(client_id))
            if removed:
                LOGGER.info("Client %s unsubscribed from all topics: %s", client_id, ", ".join(sorted(removed)))
            return removed

        normalized, _ = self._filter_topics(topics)
        async with self._lock:
            for topic in normalized:
                subscribers = self._subscriptions.get(topic)
                if subscribers is None:
                    continue
                subscribers.discard(client_id)
                if not subscribers:
                    self._subscriptions.pop(topic, None)
        if normalized:
            LOGGER.info("Client %s unsubscribed from topics: %s", client_id, ", ".join(sorted(normalized)))
        return normalized

    def _collect_and_remove(self, client_id: str) -> Iterable[str]:
        for topic, subscribers in list(self._subscriptions.items()):
            if client_id in subscribers:
                subscribers.remove(client_id)
                if not subscribers:
                    self._subscriptions.pop(topic, None)
                yield topic

    async def list_subscriptions(self, client_id: str) -> list[str]:
        """Return the list of topics the client is subscribed to."""

        async with self._lock:
            topics = [topic for topic, subscribers in self._subscriptions.items() if client_id in subscribers]
        return sorted(topics)

    async def broadcast(self, event_type: str, payload: Any, *, include_metadata: bool = False) -> None:
        """Broadcast an event payload to all subscribers of ``event_type``."""

        async with self._lock:
            recipients = [
                (client_id, self._clients.get(client_id))
                for client_id in self._subscriptions.get(event_type, set())
            ]
            metadata = dict(self._metadata)
        message = {
            "type": "event",
            "event": event_type,
            "payload": payload,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        LOGGER.info(
            "Broadcasting event %s to %d recipients", event_type, len(recipients)
        )
        LOGGER.debug("Broadcast payload for %s: %s", event_type, payload)
        if include_metadata:
            message["meta"] = metadata
        await self._dispatch(recipients, message)

    async def send_direct(self, client_id: str, message: Mapping[str, Any]) -> None:
        """Send a message to a specific client if still connected."""

        async with self._lock:
            websocket = self._clients.get(client_id)
        if websocket is None:
            return
        await self._safe_send(client_id, websocket, dict(message))

    async def _dispatch(self, recipients: list[tuple[str, WebSocket | None]], message: Mapping[str, Any]) -> None:
        for client_id, websocket in recipients:
            if websocket is None:
                continue
            await self._safe_send(client_id, websocket, dict(message))

    async def _safe_send(self, client_id: str, websocket: WebSocket, message: Mapping[str, Any]) -> None:
        try:
            await websocket.send_json(message)
        except RuntimeError as exc:
            LOGGER.debug(
                "Ignoring WebSocket send error for %s: %s",
                client_id,
                exc,
            )
        except Exception as exc:  # pragma: no cover - network failures are environment specific
            LOGGER.warning("Failed to send WebSocket message to %s: %s", client_id, exc)
            await self.unregister_client(client_id)

    async def route_message(self, client_id: str, payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """Process a message received from a client and return an optional response."""

        action = payload.get("action")
        if not isinstance(action, str):
            return {"type": "error", "message": "Action is required"}

        action = action.lower()
        if action == "subscribe":
            topics = payload.get("topics") or payload.get("topic")
            normalized, rejected = self._filter_topics(topics)
            if rejected:
                LOGGER.warning(
                    "Client %s attempted to subscribe to invalid topics: %s",
                    client_id,
                    ", ".join(sorted(rejected)),
                )
                return {
                    "type": "error",
                    "message": "Invalid topics requested: " + ", ".join(sorted(rejected)),
                }
            if not normalized:
                return {"type": "error", "message": "No topics provided"}
            subscribed = await self.subscribe(client_id, normalized)
            return {"type": "ack", "action": "subscribe", "topics": subscribed}
        if action == "unsubscribe":
            topics = payload.get("topics") or payload.get("topic")
            if topics is None:
                normalized = None
            else:
                normalized, rejected = self._filter_topics(topics)
                if rejected:
                    LOGGER.warning(
                        "Client %s attempted to unsubscribe from invalid topics: %s",
                        client_id,
                        ", ".join(sorted(rejected)),
                    )
                    return {
                        "type": "error",
                        "message": "Invalid topics requested: " + ", ".join(sorted(rejected)),
                    }
                if not normalized:
                    return {"type": "error", "message": "No topics provided"}
            removed = await self.unsubscribe(client_id, normalized)
            return {"type": "ack", "action": "unsubscribe", "topics": removed}
        if action == "list":
            subscriptions = await self.list_subscriptions(client_id)
            return {"type": "subscriptions", "topics": subscriptions}
        if action == "ping":
            return {"type": "pong", "timestamp": time.time()}
        return {"type": "error", "message": f"Unknown action: {action}"}

    def client_count(self) -> int:
        """Return the current number of connected clients."""

        return len(self._clients)


def _normalize_topics(topics: Any) -> list[str]:
    if isinstance(topics, str):
        topics = [topics]
    if not isinstance(topics, Iterable):
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for item in topics:
        if isinstance(item, str):
            candidate = item.strip()
            if candidate and candidate not in seen:
                seen.add(candidate)
                normalized.append(candidate)
    return normalized


async def authenticate_websocket(websocket: WebSocket, secret: str) -> tuple[str, dict[str, Any]]:
    """Authenticate the WebSocket connection using the JWT token."""

    raw_token = websocket.query_params.get("token")
    if isinstance(raw_token, str) and raw_token.lower().startswith("bearer "):
        raw_token = raw_token.split(" ", 1)[1]
    token = raw_token or parse_authorization_header(websocket.headers.get("Authorization"))
    if not token:
        raise InvalidTokenError("Authentication token missing")

    payload = verify_token(token, secret)
    username = payload.get("sub")
    if not isinstance(username, str) or not username:
        raise InvalidTokenError("Invalid token subject")

    roles = payload.get("roles")
    if not isinstance(roles, list):
        roles = []
    metadata = {"username": username, "roles": roles}
    return username, metadata


async def forward_redis_events(
    redis_manager: "RedisClientManager",
    hub: WebSocketHub,
    channels: Iterable[str],
    *,
    stop_event: asyncio.Event | None = None,
    channel_prefix: str = "",
    listen_timeout: float = 1.0,
    channel_mappings: Mapping[str, Any] | None = None,
    price_normalizer: PriceNormalizer | None = None,
) -> None:
    """Listen to Redis Pub/Sub channels and forward events to WebSocket clients."""

    channels = tuple(ch for ch in channels if ch)
    if not channels:
        LOGGER.debug("No Redis channels configured for WebSocket forwarding")
        return

    try:
        redis = await redis_manager.get_client()
    except Exception as exc:  # pragma: no cover - depends on redis installation
        LOGGER.error("Unable to obtain Redis client for WebSocket forwarding: %s", exc)
        return

    pubsub = redis.pubsub()
    await pubsub.subscribe(*channels)
    LOGGER.info("Forwarding Redis events for channels: %s", ", ".join(channels))

    try:
        while stop_event is None or not stop_event.is_set():
            try:
                message = await pubsub.get_message(  # type: ignore[call-arg]
                    ignore_subscribe_messages=True,
                    timeout=listen_timeout,
                )
            except asyncio.CancelledError:  # pragma: no cover - cooperative cancellation
                raise
            except Exception as exc:  # pragma: no cover - redis runtime errors
                LOGGER.warning("Error while reading from Redis Pub/Sub: %s", exc)
                await asyncio.sleep(0.5)
                continue

            if not message:
                continue

            channel_raw = message.get("channel")
            data_raw = message.get("data")
            raw_event_type = _decode_channel(channel_raw)
            event_type = raw_event_type
            if channel_prefix and event_type.startswith(channel_prefix):
                event_type = event_type[len(channel_prefix) :]

            targets = _resolve_event_targets(
                event_type,
                raw_event_type,
                channel_mappings,
            )

            payload = _decode_payload(data_raw)
            for target in targets:
                LOGGER.info(
                    "Forwarding Redis event %s to WebSocket topic %s", raw_event_type, target
                )
                normalized_payload = _ensure_market_payload_normalized(
                    target,
                    payload,
                    normalizer=price_normalizer,
                )
                LOGGER.debug("Redis payload for %s: %s", target, normalized_payload)
                await hub.broadcast(target, normalized_payload)
    finally:
        try:
            await pubsub.unsubscribe(*channels)
        finally:
            await pubsub.close()
        LOGGER.info("Stopped forwarding Redis events for channels: %s", ", ".join(channels))


def _decode_channel(channel: Any) -> str:
    if isinstance(channel, bytes):
        return channel.decode("utf-8", errors="ignore")
    return str(channel)


def _decode_payload(data: Any) -> Any:
    if isinstance(data, (bytes, bytearray)):
        text = data.decode("utf-8", errors="ignore")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return data


def _ensure_market_payload_normalized(
    event_type: str,
    payload: Any,
    *,
    normalizer: PriceNormalizer | None,
    symbol_hint: str | None = None,
    sec_type_hint: str | None = None,
    metadata_hint: Mapping[str, Any] | None = None,
) -> Any:
    if event_type not in {"market.ticker", "market.dom", "market.depth", "market.bar"}:
        return payload
    if not isinstance(payload, Mapping):
        return payload

    metadata: dict[str, Any] = {}
    if isinstance(metadata_hint, Mapping):
        metadata.update(metadata_hint)
    raw_metadata = payload.get("metadata")
    if isinstance(raw_metadata, Mapping):
        metadata.update(raw_metadata)

    existing_scale = _coerce_scale(payload.get("price_scale"))
    scale_source = payload.get("price_scale_source")
    if not isinstance(scale_source, str) or not scale_source:
        scale_source = None

    symbol = _first_non_empty_str(payload.get("symbol"), metadata.get("symbol"), symbol_hint)
    sec_type = _first_non_empty_str(
        payload.get("sec_type"), metadata.get("sec_type"), sec_type_hint
    )

    if existing_scale is not None:
        context = PriceNormalizationContext(
            scale=existing_scale,
            source=scale_source or "payload.price_scale",
        )
    else:
        context = _resolve_normalization_context(normalizer, metadata, symbol, sec_type)
        scale_source = context.source

    apply_scale = existing_scale is None

    if event_type == "market.ticker":
        result = _normalize_ticker_payload(payload, context, apply_scale)
    elif event_type in {"market.dom", "market.depth"}:
        result = _normalize_dom_payload(payload, context, apply_scale)
    else:  # market.bar
        result = _normalize_bar_payload(payload, context, apply_scale)

    result_metadata = dict(metadata)
    result_metadata.setdefault("price_scale", context.scale)
    result_metadata.setdefault("price_scale_source", context.source)

    result["metadata"] = result_metadata
    result["price_scale"] = context.scale
    result["price_scale_source"] = context.source
    return result


def _normalize_ticker_payload(
    payload: Mapping[str, Any],
    context: PriceNormalizationContext,
    apply_scale: bool,
) -> dict[str, Any]:
    result: dict[str, Any] = {key: payload[key] for key in payload.keys()}

    for field in ("bid", "ask", "last", "close", "open", "high", "low"):
        value = payload.get(field)
        if value is None:
            continue
        scaled = context.apply(value) if apply_scale else _coerce_float(value)
        if scaled is not None:
            result[field] = scaled

    best_bid = _normalize_price_entry(payload.get("best_bid"), context, apply_scale)
    if best_bid is not None:
        result["best_bid"] = best_bid
    best_ask = _normalize_price_entry(payload.get("best_ask"), context, apply_scale)
    if best_ask is not None:
        result["best_ask"] = best_ask

    mid_price = None
    spread = None
    bid_price = _extract_price(result.get("best_bid"))
    ask_price = _extract_price(result.get("best_ask"))
    if bid_price is not None and ask_price is not None:
        mid_price = (bid_price + ask_price) / 2.0
        spread = ask_price - bid_price
    elif bid_price is not None:
        mid_price = bid_price
    elif ask_price is not None:
        mid_price = ask_price

    if mid_price is None:
        value = payload.get("mid_price")
        mid_price = context.apply(value) if apply_scale else _coerce_float(value)
    if mid_price is not None:
        result["mid_price"] = mid_price

    if spread is None:
        value = payload.get("spread")
        spread = context.apply(value) if apply_scale else _coerce_float(value)
    if spread is not None:
        result["spread"] = spread

    return result


def _normalize_dom_payload(
    payload: Mapping[str, Any],
    context: PriceNormalizationContext,
    apply_scale: bool,
) -> dict[str, Any]:
    result: dict[str, Any] = {key: payload[key] for key in payload.keys()}

    bids_raw = payload.get("bids")
    if isinstance(bids_raw, Sequence):
        bids = [
            _normalize_dom_level(level, context, apply_scale)
            if isinstance(level, Mapping)
            else level
            for level in bids_raw
        ]
        result["bids"] = bids
    else:
        bids = []

    asks_raw = payload.get("asks")
    if isinstance(asks_raw, Sequence):
        asks = [
            _normalize_dom_level(level, context, apply_scale)
            if isinstance(level, Mapping)
            else level
            for level in asks_raw
        ]
        result["asks"] = asks
    else:
        asks = []

    best_bid = bids[0] if bids else None
    best_ask = asks[0] if asks else None
    result["best_bid"] = best_bid
    result["best_ask"] = best_ask

    mid_price = _compute_mid_from_levels(best_bid, best_ask)
    if mid_price is None:
        value = payload.get("mid_price")
        mid_price = context.apply(value) if apply_scale else _coerce_float(value)
    if mid_price is not None:
        result["mid_price"] = mid_price

    spread = _compute_spread_from_levels(best_bid, best_ask)
    if spread is None:
        value = payload.get("spread")
        spread = context.apply(value) if apply_scale else _coerce_float(value)
    if spread is not None:
        result["spread"] = spread

    return result


def _normalize_bar_payload(
    payload: Mapping[str, Any],
    context: PriceNormalizationContext,
    apply_scale: bool,
) -> dict[str, Any]:
    result: dict[str, Any] = {key: payload[key] for key in payload.keys()}

    bar_sequence = payload.get("bars")
    if isinstance(bar_sequence, Sequence):
        result["bars"] = [
            _normalize_bar_record(record, context, apply_scale)
            if isinstance(record, Mapping)
            else record
            for record in bar_sequence
        ]

    single_bar = payload.get("bar")
    if isinstance(single_bar, Mapping):
        result["bar"] = _normalize_bar_record(single_bar, context, apply_scale)

    for field in ("open", "high", "low", "close", "wap"):
        value = payload.get(field)
        if value is None:
            continue
        scaled = context.apply(value) if apply_scale else _coerce_float(value)
        if scaled is not None:
            result[field] = scaled

    return result


def _normalize_dom_level(
    level: Mapping[str, Any],
    context: PriceNormalizationContext,
    apply_scale: bool,
) -> dict[str, Any]:
    normalized = {key: level[key] for key in level.keys()}
    price = level.get("price")
    adjusted = context.apply(price) if apply_scale else _coerce_float(price)
    if adjusted is not None:
        normalized["price"] = adjusted
    return normalized


def _normalize_price_entry(
    entry: Any,
    context: PriceNormalizationContext,
    apply_scale: bool,
) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    normalized = {key: entry[key] for key in entry.keys()}
    price = entry.get("price")
    adjusted = context.apply(price) if apply_scale else _coerce_float(price)
    if adjusted is not None:
        normalized["price"] = adjusted
    return normalized


def _normalize_bar_record(
    record: Mapping[str, Any],
    context: PriceNormalizationContext,
    apply_scale: bool,
) -> dict[str, Any]:
    normalized = {key: record[key] for key in record.keys()}
    for field in ("open", "high", "low", "close", "wap"):
        value = record.get(field)
        if value is None:
            continue
        adjusted = context.apply(value) if apply_scale else _coerce_float(value)
        if adjusted is not None:
            normalized[field] = adjusted
    return normalized


def _resolve_normalization_context(
    normalizer: PriceNormalizer | None,
    metadata: Mapping[str, Any],
    symbol: str | None,
    sec_type: str | None,
) -> PriceNormalizationContext:
    if normalizer is not None:
        return normalizer.resolve(symbol, sec_type, metadata)

    for key in (
        "price_scale",
        "price_multiplier",
        "price_factor",
        "price_tick_scale",
        "price_tick_multiplier",
    ):
        scale = _coerce_scale(metadata.get(key))
        if scale is not None:
            return PriceNormalizationContext(scale=scale, source=f"metadata.{key}")

    for key in ("price_divisor", "price_denominator"):
        divisor = _coerce_scale(metadata.get(key))
        if divisor is not None and divisor != 0.0:
            return PriceNormalizationContext(
                scale=1.0 / divisor,
                source=f"metadata.{key}",
            )

    return PriceNormalizationContext(scale=1.0, source="default")


def _compute_mid_from_levels(
    bid: Mapping[str, Any] | None, ask: Mapping[str, Any] | None
) -> float | None:
    bid_price = _extract_price(bid)
    ask_price = _extract_price(ask)
    if bid_price is None and ask_price is None:
        return None
    if bid_price is None:
        return ask_price
    if ask_price is None:
        return bid_price
    return (bid_price + ask_price) / 2.0


def _compute_spread_from_levels(
    bid: Mapping[str, Any] | None, ask: Mapping[str, Any] | None
) -> float | None:
    bid_price = _extract_price(bid)
    ask_price = _extract_price(ask)
    if bid_price is None or ask_price is None:
        return None
    return ask_price - bid_price


def _extract_price(entry: Any) -> float | None:
    if isinstance(entry, Mapping):
        return _coerce_float(entry.get("price"))
    return _coerce_float(entry)


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_scale(value: Any) -> float | None:
    if value is None:
        return None
    try:
        scale = float(value)
    except (TypeError, ValueError):
        return None
    if scale <= 0.0:
        return None
    return scale


def _first_non_empty_str(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str):
            candidate = value.strip()
            if candidate:
                return candidate
    return None


def _resolve_event_targets(
    event_type: str,
    raw_event_type: str,
    channel_mappings: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    if channel_mappings:
        mapping = channel_mappings.get(event_type)
        if mapping is None and raw_event_type != event_type:
            mapping = channel_mappings.get(raw_event_type)
        if mapping is not None:
            if isinstance(mapping, str):
                candidate = mapping.strip()
                if candidate:
                    return (candidate,)
            elif isinstance(mapping, Iterable):
                targets: list[str] = []
                for item in mapping:
                    if not isinstance(item, str):
                        continue
                    candidate = item.strip()
                    if candidate:
                        targets.append(candidate)
                if targets:
                    return tuple(targets)
    return (event_type,)


# Import placed at end to avoid a hard dependency during type checking.
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - used only for type checking
    if find_spec("redis_client") is not None:
        from redis_client.manager import RedisClientManager
    else:  # pragma: no cover - fallback when executed as part of the src package
        from src.redis_client.manager import RedisClientManager
