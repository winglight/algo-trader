"""WebSocket routes for the FastAPI backend."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status

from ..security import InvalidTokenError, TokenExpiredError
from ..websocket import WebSocketHub, authenticate_websocket
from ..market_subscriptions import MarketSubscriptionCoordinator, SubscriptionDetails
from ..market_data import MarketDataServiceError, MarketDataServiceResponseError

router = APIRouter()


@router.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    """Handle incoming WebSocket connections for real-time events."""

    app = websocket.app
    settings = getattr(app.state, "settings", None)
    hub: WebSocketHub | None = getattr(app.state, "websocket_hub", None)
    coordinator: MarketSubscriptionCoordinator | None = getattr(
        app.state, "market_subscription_coordinator", None
    )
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
    await hub.register_client(client_id, websocket, user=metadata)

    try:
        await websocket.send_json(
            {
                "type": "welcome",
                "client_id": client_id,
                "username": metadata.get("username"),
                "roles": metadata.get("roles", []),
                "topics": await hub.list_subscriptions(client_id),
            }
        )

        while True:
            try:
                payload = await websocket.receive_json()
            except ValueError:
                await websocket.send_json({"type": "error", "message": "Invalid JSON payload"})
                continue
            if not isinstance(payload, dict):
                await websocket.send_json({"type": "error", "message": "Payload must be an object"})
                continue

            response = await hub.route_message(client_id, payload)
            if response is None:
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
                if not symbol:
                    await hub.unsubscribe(client_id, topics)
                    await websocket.send_json(
                        {
                            "type": "error",
                            "action": "subscribe",
                            "message": "Symbol is required for market data subscriptions",
                        }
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
                    await websocket.send_json(
                        {
                            "type": "error",
                            "action": "subscribe",
                            "message": message or "Failed to start market data subscription",
                        }
                    )
                    continue

                if details is not None:
                    response.update(_build_subscription_ack(details))

            if (
                coordinator
                and action == "unsubscribe"
                and response.get("type") == "ack"
                and response.get("action") == "unsubscribe"
            ):
                topics = response.get("topics") or []
                await coordinator.unsubscribe(client_id, topics)

            await websocket.send_json(response)
    except WebSocketDisconnect:
        pass
    finally:
        await hub.unregister_client(client_id)
        if coordinator is not None:
            await coordinator.release_client(client_id)


def _build_subscription_ack(
    details: SubscriptionDetails,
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
        "metadata": dict(record.metadata),
    }
    if record.timeframe is not None:
        payload["timeframe"] = record.timeframe

    snapshots: dict[str, Any] = {}
    dom_snapshot = details.snapshots.get("dom") if details.snapshots else None
    if dom_snapshot is not None:
        snapshots["market.dom"] = dom_snapshot
        snapshots["market.depth"] = dom_snapshot
    ticker_snapshot = details.snapshots.get("ticker") if details.snapshots else None
    if ticker_snapshot is not None:
        snapshots["market.ticker"] = ticker_snapshot
    bar_snapshot = details.snapshots.get("bars") if details.snapshots else None
    if bar_snapshot is not None:
        snapshots["market.bar"] = bar_snapshot
    history = details.snapshots.get("historical_bars") if details.snapshots else None
    if history is not None:
        snapshots["historical_bars"] = history
    if snapshots:
        payload["snapshots"] = snapshots

    return payload
