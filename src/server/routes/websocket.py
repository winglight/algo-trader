"""WebSocket routes for the FastAPI backend."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from decimal import Decimal
import logging
from typing import Any, TYPE_CHECKING
from collections.abc import Mapping, Sequence

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status

from ..security import InvalidTokenError, TokenExpiredError
from ..websocket import (
    WebSocketHub,
    _ensure_market_payload_normalized,
    authenticate_websocket,
)

if TYPE_CHECKING:
    from .pricing import PriceNormalizer
else:  # pragma: no cover - fallback typing when pricing module unavailable
    PriceNormalizer = Any  # type: ignore[misc,assignment]
from ..market_subscriptions import MarketSubscriptionCoordinator, SubscriptionDetails
from ..market_stream import MarketSubscriptionStreamManager
from ..market_data import MarketDataServiceError, MarketDataServiceResponseError

router = APIRouter()
LOGGER = logging.getLogger(__name__)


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
    price_normalizer = getattr(app.state, "price_normalizer", None)
    if settings is None or hub is None:
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR, reason="Server not ready")
        return

    try:
        _, metadata = await authenticate_websocket(websocket, settings.jwt_secret)
    except TokenExpiredError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Token expired")
        return
    except InvalidTokenError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Authentication failed")
        return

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

            response = await hub.route_message(client_id, payload)
            if response is None:
                LOGGER.debug("No response generated for payload from %s", client_id)
                continue

            action = str(payload.get("action") or "").lower()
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
                topics = response.get("topics") or []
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
                            _build_subscription_ack(
                                details,
                                normalizer=price_normalizer,
                            )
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


def _build_subscription_ack(
    details: SubscriptionDetails,
    *,
    normalizer: PriceNormalizer | None = None,
) -> dict[str, object]:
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

    snapshots: dict[str, Any] = {}
    dom_snapshot = details.snapshots.get("dom") if details.snapshots else None
    if dom_snapshot is not None:
        snapshots["market.dom"] = _ensure_market_payload_normalized(
            "market.dom",
            dom_snapshot,
            normalizer=normalizer,
            symbol_hint=record.symbol,
            sec_type_hint=record.sec_type,
            metadata_hint=record.metadata,
        )
        snapshots["market.depth"] = _ensure_market_payload_normalized(
            "market.depth",
            dom_snapshot,
            normalizer=normalizer,
            symbol_hint=record.symbol,
            sec_type_hint=record.sec_type,
            metadata_hint=record.metadata,
        )
    ticker_snapshot = details.snapshots.get("ticker") if details.snapshots else None
    if ticker_snapshot is not None:
        snapshots["market.ticker"] = _ensure_market_payload_normalized(
            "market.ticker",
            ticker_snapshot,
            normalizer=normalizer,
            symbol_hint=record.symbol,
            sec_type_hint=record.sec_type,
            metadata_hint=record.metadata,
        )
    bar_snapshot = details.snapshots.get("bars") if details.snapshots else None
    if bar_snapshot is not None:
        snapshots["market.bar"] = _ensure_market_payload_normalized(
            "market.bar",
            bar_snapshot,
            normalizer=normalizer,
            symbol_hint=record.symbol,
            sec_type_hint=record.sec_type,
            metadata_hint=record.metadata,
        )
        bar_metadata = snapshots["market.bar"].get("metadata")
    else:
        bar_metadata = record.metadata
    history = details.snapshots.get("historical_bars") if details.snapshots else None
    if history is not None:
        history_metadata: dict[str, Any] = {}
        if isinstance(record.metadata, Mapping):
            history_metadata.update(record.metadata)
        if isinstance(bar_metadata, Mapping):
            history_metadata.update(bar_metadata)
        history_payload = {
            "bars": history,
            "metadata": history_metadata,
        }
        normalized_history = _ensure_market_payload_normalized(
            "market.bar",
            history_payload,
            normalizer=normalizer,
            symbol_hint=record.symbol,
            sec_type_hint=record.sec_type,
            metadata_hint=record.metadata,
        )
        if isinstance(normalized_history, Mapping):
            bars = normalized_history.get("bars")
            if isinstance(bars, Sequence):
                snapshots["historical_bars"] = [
                    dict(item) if isinstance(item, Mapping) else item for item in bars
                ]
            else:
                snapshots["historical_bars"] = history
        else:
            snapshots["historical_bars"] = history
    if snapshots:
        payload["snapshots"] = _json_safe(snapshots)
        LOGGER.info(
            "Including snapshot keys for subscription %s: %s",
            record.subscription_id,
            ", ".join(sorted(snapshots.keys())),
        )

    return payload


async def _send_json_safe(websocket: WebSocket, data: Any) -> None:
    await websocket.send_json(_json_safe(data))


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
