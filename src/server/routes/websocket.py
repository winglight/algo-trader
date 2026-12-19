"""WebSocket routes for the FastAPI backend."""

from __future__ import annotations

import asyncio
import copy
import inspect
import uuid
import os
import time as time_module
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging
from typing import Any
from collections.abc import Mapping, Sequence

import httpx
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, status
from starlette.websockets import WebSocketState
from pydantic import BaseModel

from src.server.watchlist_stream import TOPIC as WATCHLIST_TOPIC, push_watchlist_snapshot
from src.server.websocket import GLOBAL_HALT_TOPIC, WebSocketHub, _normalize_topics
from src.server.market_subscriptions import (
    MarketSubscriptionCoordinator,
    SubscriptionDetails,
)
from src.server.market_stream import MarketSubscriptionStreamManager
from src.server.market_data import (
    MarketDataServiceError,
    MarketDataServiceResponseError,
)
from src.server.risk import RiskServiceResponseError, RiskServiceUnavailable
from src.server.routes.license import LICENSE_RECOVERY_TOPIC, publish_license_snapshot
from src.server.routes.auth import build_current_user_payload
from src.server.license import screeners_access_allowed
from src.server.routes.screeners import screeners_client_for_app
from ati_shared_sdk.common.screeners_api import ScreenersServiceUnavailable
from src.server.routes.strategy_spec import _resolve_service_url
from src.server.routes.system import build_system_info_payload
from ati_shared_sdk.common.http_security import (
    InvalidTokenError,
    TokenExpiredError,
)

from src.server.browser_sessions import (
    SessionUnavailable, browser_eula_accepted, guard_browser_websocket, require_browser_origin, verify_trading_access,
)

router = APIRouter()
LOGGER = logging.getLogger(__name__)

ACCOUNT_UPDATE_TOPICS = frozenset(
    {"account.snapshot", "positions.update", "positions.pricing"}
)
SCREENERS_TOPICS = frozenset(
    {
        "screener.runtime.summary",
        "screener.runtime.event",
        "screener.preview.event",
    }
)


async def _read_options_chart(websocket, metadata, *, mode, record, start=None, end=None, expected_context=None):
    """Reuse the authenticated options proxy identity; no private service roles."""
    from ati_shared_sdk.common.http_security import create_access_token
    from ati_shared_sdk.shared.service_config import ServiceConfigResolver
    from src.server.license import require_runtime_entitlement
    from .options import options_enabled
    if not options_enabled() or not await guard_browser_websocket(websocket, force=True):
        raise ValueError('options session unavailable')
    require_runtime_entitlement(websocket, 'local_trading.monitoring.enabled', label='期权交易')
    app = websocket.app
    expiry = datetime.fromisoformat(str(metadata['expires_at']))
    remaining = min(60, (expiry-datetime.now(timezone.utc)).total_seconds())
    if remaining <= 0 or not metadata.get('username'):
        raise ValueError('options session expired')
    resolver = getattr(app.state, 'options_service_resolver', None)
    if resolver is None:
        discovery = getattr(app.state, 'service_discovery', None)
        if discovery is None:
            raise ValueError('options discovery unavailable')
        resolver = ServiceConfigResolver('options', discovery=discovery)
        app.state.options_service_resolver = resolver
    base = (await resolver.resolve()).base_url
    if not base:
        raise ValueError('options service unavailable')
    client = getattr(app.state, 'options_proxy_client', None)
    if client is None:
        client = httpx.AsyncClient(transport=getattr(app.state, 'options_service_transport', None))
        app.state.options_proxy_client = client
    params = {'underlying':record.symbol} if mode == 'history' else {}
    if start is not None:
        params.update(time_from=start.isoformat().replace('+00:00','Z'), time_to=end.isoformat().replace('+00:00','Z'), timeframe='1Min')
    if mode == 'history' and expected_context is not None:
        params['expected_context'] = expected_context
    token = create_access_token(metadata['username'], secret=app.state.settings.jwt_secret,
        expire_minutes=remaining/60, roles=metadata.get('roles') or [])
    endpoint = 'chart-context' if mode == 'context' else 'underlying-catchup'
    request = client.build_request('GET' if mode == 'context' else 'POST',
        base.rstrip('/')+'/options-api/v1/research/'+endpoint,
        **({'params':params} if mode == 'context' else {'json':params}),
        headers={'authorization':'Bearer '+token}, timeout=httpx.Timeout(15))
    request.headers.pop('cookie', None)
    response = await client.send(request)
    response.raise_for_status()
    if not await guard_browser_websocket(websocket, force=True):
        raise ValueError('options session changed')
    require_runtime_entitlement(websocket, 'local_trading.monitoring.enabled', label='期权交易')
    if datetime.now(timezone.utc) >= expiry:
        raise ValueError('options session expired')
    if mode == 'context':
        from ati_shared_sdk.common.options.models import ExecutionTarget
        context = ExecutionTarget.model_validate(response.json()['context']).model_dump(mode='json')
        if expected_context is not None and context != expected_context:
            raise ValueError('native chart execution context changed')
        return context
    from ati_shared_sdk.common.options.underlying_market import UnderlyingHistoryPage
    page = UnderlyingHistoryPage.model_validate(response.json())
    if page.context.model_dump(mode='json') != expected_context:
        raise ValueError('native chart execution context changed')
    return page


def _requested_topics(payload: Mapping[str, Any]) -> set[str]:
    raw = payload.get("topics") or payload.get("topic")
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        return {str(item) for item in raw if isinstance(item, str)}
    return set()


async def _push_screeners_runtime_snapshot(
    app: Any, hub: WebSocketHub, client_id: str
) -> None:
    # Authorization can change between the subscribe acknowledgement and snapshot.
    if not screeners_access_allowed(app):
        return
    try:
        snapshots = await screeners_client_for_app(app).runtime_snapshots()
    except ScreenersServiceUnavailable as exc:
        # Classify known SDK failures without logging chained transport messages:
        # those can contain credentials or query parameters from a service URL.
        reason = {
            "Screeners service endpoint is not registered": "endpoint_not_registered",
            "Screeners service request failed": "request_failed",
            "Screeners service returned invalid JSON": "invalid_response",
            "Screeners service returned invalid definitions": "invalid_response",
            "Screeners service returned an invalid definition": "invalid_response",
        }.get(str(exc), "service_unavailable")
        LOGGER.warning(
            "Screeners runtime snapshot unavailable: reason=%s cause_type=%s client=%s",
            reason,
            type(exc.__cause__).__name__ if exc.__cause__ else "none",
            client_id,
        )
        await hub.send_direct(
            client_id,
            {
                "type": "error",
                "action": "subscribe",
                "topic": "screener.runtime.summary",
                "code": "screeners_service_unavailable",
            },
        )
        return
    except Exception:
        LOGGER.exception(
            "Failed to push Screeners runtime snapshot to WebSocket client %s",
            client_id,
        )
        return
    timestamp = datetime.now(timezone.utc).isoformat()
    for snapshot in snapshots:
        await hub.send_direct(
            client_id,
            {
                "type": "event",
                "event": "screener.runtime.summary",
                "payload": {
                    "schemaVersion": "screener.gateway-snapshot.v1",
                    "eventType": "screener.runtime.summary",
                    "screenerId": snapshot.screenerId,
                    "payload": snapshot.runtime,
                    "snapshot": True,
                },
                "timestamp": timestamp,
            },
        )


def _compact_exit_summary_payload(payload: Any) -> dict[str, Any]:
    # RiskServiceClient returns an ExitSummaryResponse model. Redis pushes
    # arrive as mappings; both must produce the same subscription snapshot.
    if isinstance(payload, BaseModel):
        payload = payload.model_dump(mode="json")
    if not isinstance(payload, Mapping):
        return {"items": [], "logs": [], "orders": [], "intents": [], "timestamp": None}
    compact_items: list[dict[str, Any]] = []
    raw_items = payload.get("items")
    if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes, bytearray)):
        for raw_item in raw_items:
            if not isinstance(raw_item, Mapping):
                continue
            settings = raw_item.get("settings") if isinstance(raw_item.get("settings"), Mapping) else {}
            runtime = raw_item.get("runtime") if isinstance(raw_item.get("runtime"), Mapping) else {}
            stats = raw_item.get("stats") if isinstance(raw_item.get("stats"), Mapping) else {}
            compact_items.append(
                {
                    "symbol": raw_item.get("symbol"),
                    "settings": {
                        "rule_id": settings.get("rule_id"),
                        "active_rule_id": settings.get("active_rule_id"),
                        "enabled": settings.get("enabled"),
                        "rule_type": settings.get("rule_type"),
                        "exit_mode": settings.get("exit_mode"),
                        "template_id": settings.get("template_id"),
                    },
                    "runtime": {
                        "strategy_positions": runtime.get("strategy_positions"),
                        "ownership_status": runtime.get("ownership_status"),
                        "ownership_reason": runtime.get("ownership_reason"),
                        "position_qty": runtime.get("position_qty"),
                        "aggregated_target_position": runtime.get("aggregated_target_position"),
                        "target_gap": runtime.get("target_gap"),
                        "local_symbol": runtime.get("local_symbol"),
                        "contract_id": runtime.get("contract_id"),
                        "atr_value": runtime.get("atr_value"),
                        "atr_timeframe": runtime.get("atr_timeframe"),
                        "atr_timeframe": runtime.get("atr_timeframe"),
                        "stop_loss_price": runtime.get("stop_loss_price"),
                        "take_profit_price": runtime.get("take_profit_price"),
                        "daily_atr": runtime.get("daily_atr"),
                    },
                    "stats": {
                        "strategy_signals_processed": stats.get("strategy_signals_processed"),
                        "risk_events": stats.get("risk_events"),
                        "triggered_orders": stats.get("triggered_orders"),
                        "intercepted_orders": stats.get("intercepted_orders"),
                        "blocked_orders": stats.get("blocked_orders"),
                    },
                }
            )
    return {
        "items": compact_items,
        "logs": [],
        "orders": [],
        "intents": [],
        "timestamp": payload.get("timestamp"),
    }


async def _push_exit_summary_snapshot(app: Any, hub: WebSocketHub, client_id: str) -> None:
    delay = 1
    while True:
        retry = True
        try:
            risk_client = getattr(app.state, "risk_client", None)
            if risk_client is None:
                raise RiskServiceUnavailable("Risk client is not configured yet")
            payload = await risk_client.exit_summary(limit=80)
            break
        except RiskServiceUnavailable:
            pass
        except RiskServiceResponseError as exc:
            retry = exc.status_code in {502, 503, 504}
        except Exception:
            LOGGER.exception("Failed to read exit summary for WebSocket client %s", client_id)
            retry = False
        if delay == 1:
            LOGGER.warning("Exit summary temporarily unavailable for WebSocket client %s", client_id)
            await hub.send_direct(client_id, {
                "type": "error",
                "action": "subscribe",
                "topic": "risk.exit.summary",
                "code": "risk_exit_summary_unavailable",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
        if not retry:
            return
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30)
    await hub.send_direct(
        client_id,
        {
            "type": "event",
            "event": "risk.exit.summary",
            "payload": _compact_exit_summary_payload(payload),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )


async def _validate_halt_subscription(websocket: WebSocket, topic: str) -> str:
    from src.server.routes.risk import _require_broker_account

    account_id = topic.removeprefix(f"{GLOBAL_HALT_TOPIC}.")
    try:
        if str(uuid.UUID(account_id)) != account_id:
            raise ValueError
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid risk account topic") from exc
    return await _require_broker_account(websocket, account_id)


async def _push_global_halt_snapshot(app, hub, client_id: str, topic: str, account_id: str) -> None:
    try:
        response = await app.state.risk_client.get_global_halt_diagnostics(account_id)
        payload = response.model_dump(mode="json")
    except Exception:
        LOGGER.warning("Global halt state unavailable for the requested account", exc_info=True)
        payload = {"unavailable": True}
    await hub.send_direct(client_id, {
        "type": "event",
        "event": topic,
        "payload": {**payload, "broker_account_id": account_id},
    })


async def _load_strategy_spec_runtime_snapshot_payloads(
    app: Any,
    *,
    deployment_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    provider = getattr(app.state, "strategy_spec_runtime_snapshot_provider", None)
    if callable(provider):
        result = provider()
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, Sequence) and not isinstance(result, (str, bytes, bytearray)):
            items = [dict(item) for item in result if isinstance(item, Mapping)]
            if deployment_ids is None:
                return items
            selected: list[dict[str, Any]] = []
            for item in items:
                try:
                    deployment_id = int(
                        item.get("deploymentId") or item.get("deployment_id") or 0
                    )
                except (TypeError, ValueError):
                    continue
                if deployment_id in deployment_ids:
                    selected.append(item)
            return selected
        return []

    request = type("LightweightRequest", (), {"app": app})()
    base_url, timeout, warning = await _resolve_service_url(request)  # type: ignore[arg-type]
    if not base_url:
        LOGGER.debug("Skipping Strategy Spec runtime snapshot push: %s", warning)
        return []

    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        if deployment_ids is None:
            deployments_response = await client.get("/spec/deployments")
            deployments_response.raise_for_status()
            deployments_payload = deployments_response.json()
            deployments = (
                deployments_payload.get("items")
                if isinstance(deployments_payload, Mapping)
                else []
            )
        else:
            deployments = []
            for deployment_id in sorted(deployment_ids):
                response = await client.get(f"/spec/deployments/{deployment_id}")
                if response.status_code == status.HTTP_404_NOT_FOUND:
                    continue
                response.raise_for_status()
                deployment = response.json()
                if isinstance(deployment, Mapping):
                    deployments.append(deployment)
        if not isinstance(deployments, Sequence) or isinstance(
            deployments, (str, bytes, bytearray)
        ):
            return []

        snapshots: list[dict[str, Any]] = []
        for deployment in deployments:
            if not isinstance(deployment, Mapping):
                continue
            deployment_id = deployment.get("deploymentId") or deployment.get("deployment_id")
            try:
                normalized_deployment_id = int(deployment_id)
            except (TypeError, ValueError):
                continue
            if normalized_deployment_id <= 0:
                continue
            log_groups_response = await client.get(
                f"/spec/deployments/{normalized_deployment_id}/runtime-log-groups",
                params={"limit": 1},
            )
            log_groups_response.raise_for_status()
            runtime_log_groups = log_groups_response.json()
            snapshots.append(
                {
                    "deploymentId": normalized_deployment_id,
                    "packageId": deployment.get("packageId")
                    or deployment.get("package_id"),
                    "versionId": deployment.get("versionId")
                    or deployment.get("version_id"),
                    "runId": deployment.get("runId") or deployment.get("run_id"),
                    "status": deployment.get("status"),
                    "reason": "subscription_snapshot",
                    "publishedAt": datetime.now(timezone.utc).isoformat(),
                    "deployment": dict(deployment),
                    "runtimeLogGroups": runtime_log_groups if isinstance(runtime_log_groups, Mapping) else {},
                }
            )
        return snapshots


async def _push_strategy_spec_runtime_snapshot(
    app: Any,
    hub: WebSocketHub,
    client_id: str,
    *,
    event_topic: str = "strategy_spec.runtime",
    deployment_ids: set[int] | None = None,
) -> None:
    try:
        snapshots = await _load_strategy_spec_runtime_snapshot_payloads(
            app,
            deployment_ids=deployment_ids,
        )
    except Exception:
        LOGGER.exception(
            "Failed to push Strategy Spec runtime snapshot to WebSocket client %s",
            client_id,
        )
        return
    timestamp = datetime.now(timezone.utc).isoformat()
    for payload in snapshots:
        await hub.send_direct(
            client_id,
            {
                "type": "event",
                "event": event_topic,
                "payload": payload,
                "timestamp": timestamp,
            },
        )


@router.websocket("/ws")
async def websocket_legacy(websocket: WebSocket) -> None:
    """Legacy WebSocket endpoint that redirects to /ws/events."""
    # Accept the connection first, then immediately close with redirect message
    await websocket.accept()
    await websocket.close(
        code=status.WS_1014_BAD_GATEWAY, reason="Please connect to /ws/events instead"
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
        await websocket.close(
            code=status.WS_1011_INTERNAL_ERROR, reason="Server not ready"
        )
        return

    accepted = False
    auth_token = None
    if not websocket.query_params.get("token") and not getattr(app.state, "auth_optional", False):
        # The browser sends its in-memory token in the first frame, never a URL.
        await websocket.accept()
        accepted = True
        try:
            require_browser_origin(websocket, csrf=False)
            frame = await asyncio.wait_for(websocket.receive_json(), timeout=10)
            if not isinstance(frame, dict) or frame.get("type") != "auth":
                raise ValueError("Expected authentication frame")
            auth_token = frame.get("token")
            if not isinstance(auth_token, str) or len(auth_token) > 8192:
                raise ValueError("Invalid authentication frame")
        except (asyncio.TimeoutError, ValueError, HTTPException):
            await websocket.close(code=4401, reason="authentication required")
            return
        except WebSocketDisconnect:
            return
    try:
        metadata = await asyncio.to_thread(_authenticate_websocket, websocket, auth_token=auth_token)
        auth_token = None
    except SessionUnavailable:
        if not accepted:
            await websocket.accept()
        await websocket.close(code=1013, reason="authentication temporarily unavailable")
        return
    if metadata and getattr(getattr(websocket, "state", None), "browser_session_id", None):
        try:
            accepted_eula = await asyncio.to_thread(browser_eula_accepted, app, metadata["username"])
        except SessionUnavailable:
            await websocket.close(code=1013, reason="authentication temporarily unavailable")
            return
        if not accepted_eula:
            await websocket.close(code=4403, reason="eula_acceptance_required")
            return
    if metadata is None:
        if not accepted:
            await websocket.accept()
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="token invalid",
        )
        return

    client_id = websocket.query_params.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        client_id = uuid.uuid4().hex

    if not accepted:
        await websocket.accept()
    LOGGER.debug("WebSocket client %s connected", client_id)
    await hub.register_client(client_id, websocket, user=metadata)
    account_updates_subscribed = False
    exit_summary_task: asyncio.Task[None] | None = None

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
                if not await guard_browser_websocket(websocket):
                    break
                if getattr(getattr(websocket, "state", None), "browser_session_id", None):
                    try:
                        payload = await asyncio.wait_for(websocket.receive_json(), timeout=5)
                    except asyncio.TimeoutError:
                        continue
                    if not await guard_browser_websocket(websocket, force=True):
                        break
                else:
                    payload = await websocket.receive_json()
                LOGGER.debug("Received WebSocket message from %s", client_id)
            except RuntimeError as exc:
                message = str(exc)
                if "WebSocket is not connected" in message:
                    LOGGER.debug(
                        "WebSocket client %s disconnected before next payload",
                        client_id,
                    )
                    raise WebSocketDisconnect() from exc
                raise
            except ValueError:
                LOGGER.warning("Invalid JSON payload received from %s", client_id)
                await _send_json_safe(
                    websocket, {"type": "error", "message": "Invalid JSON payload"}
                )
                continue
            if not isinstance(payload, dict):
                LOGGER.warning(
                    "Non-object payload received from %s: %s", client_id, payload
                )
                await _send_json_safe(
                    websocket, {"type": "error", "message": "Payload must be an object"}
                )
                continue

            action = str(payload.get("action") or "").lower()

            if action in {"subscribe", "unsubscribe"} and SCREENERS_TOPICS.intersection(
                _requested_topics(payload)
            ):
                if not screeners_access_allowed(app):
                    await _send_json_safe(
                        websocket,
                        {
                            "type": "error",
                            "action": action,
                            "code": "screeners_access_forbidden",
                            "message": "Screeners is not included in the active local runtime authorization",
                        },
                    )
                    continue

            if action == "services.refresh":
                refresh_callback = getattr(
                    app.state, "refresh_service_status_cache", None
                )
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

            broadcaster = getattr(app.state, 'orders_snapshot_broadcaster', None)
            halt_accounts: dict[str, str] = {}
            if action == "subscribe":
                for topic in _normalize_topics(payload.get("topics") or payload.get("topic")):
                    if topic != GLOBAL_HALT_TOPIC and not topic.startswith(f"{GLOBAL_HALT_TOPIC}."):
                        continue
                    try:
                        if metadata.get("anonymous"):
                            raise HTTPException(status_code=401)
                        halt_accounts[topic] = await _validate_halt_subscription(websocket, topic)
                    except HTTPException:
                        await hub.send_direct(client_id, {
                            "type": "event", "event": topic, "payload": {"unavailable": True},
                        })
                        topics = _normalize_topics(payload.get("topics") or payload.get("topic"))
                        payload = {**payload, "topics": [value for value in topics if value != topic], "topic": None}
            response = await hub.route_message(client_id, payload)
            if response is None:
                LOGGER.debug("No response generated for payload from %s", client_id)
                continue

            if action == 'subscribe' and 'orders_query' in payload and broadcaster is not None and 'orders.snapshot' in (response.get('topics') or []):
                try:
                    broadcaster.set_client_query(client_id, payload['orders_query'])
                except (ValueError, TypeError):
                    await _send_json_safe(websocket, {'type': 'error', 'action': 'subscribe',
                        'message': 'Invalid orders query'})
                    continue

            if coordinator and action == "ping":
                try:
                    await coordinator.refresh_client_lease(client_id)
                except Exception:
                    LOGGER.exception(
                        "Failed to refresh market data subscription leases for WebSocket client %s",
                        client_id,
                    )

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
                                "topics": topics,
                                "symbol": symbol,
                                "timeframe": timeframe,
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
                                "topics": topics,
                                "symbol": symbol,
                                "timeframe": timeframe,
                                "message": message
                                or "Failed to start market data subscription",
                            },
                        )
                        continue

                    if details is not None:
                        response.update(_build_subscription_ack(details))
                        if stream_manager is not None:
                            try:
                                await stream_manager.register_subscription(
                                    client_id,
                                    details,
                                )
                                response['chart_catchup_version'] = 1
                                if payload.get('chart_catchup') is not None:
                                    async def native_reader(**kwargs):
                                        kwargs.pop('client_id', None)
                                        return await _read_options_chart(websocket, metadata, **kwargs)
                                    await stream_manager.catch_up_chart(client_id, details, payload['chart_catchup'],
                                        native_reader=native_reader)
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
                if ACCOUNT_UPDATE_TOPICS.intersection(subscribed_topics):
                    account_updates_subscribed = await _subscribe_account_updates(
                        app,
                        client_id,
                    )

            unsubscribed_topics: list[str] = []
            if action == "unsubscribe" and response.get("type") == "ack":
                raw_topics = response.get("topics")
                if isinstance(raw_topics, list):
                    unsubscribed_topics = [
                        topic for topic in raw_topics if isinstance(topic, str)
                    ]
                elif isinstance(raw_topics, str):
                    unsubscribed_topics = [raw_topics]
                if "risk.exit.summary" in unsubscribed_topics and exit_summary_task is not None:
                    exit_summary_task.cancel()
                    await asyncio.gather(exit_summary_task, return_exceptions=True)
                    exit_summary_task = None
                if 'orders.snapshot' in unsubscribed_topics and broadcaster is not None:
                    broadcaster.remove_client_query(client_id)
                if account_updates_subscribed and ACCOUNT_UPDATE_TOPICS.intersection(
                    unsubscribed_topics
                ):
                    await _unsubscribe_account_updates(app, client_id)
                    account_updates_subscribed = False

            if (
                coordinator
                and action == "unsubscribe"
                and response.get("type") == "ack"
                and response.get("action") == "unsubscribe"
            ):
                LOGGER.debug(
                    "Client %s unsubscribed from topics: %s",
                    client_id,
                    ", ".join(unsubscribed_topics) if unsubscribed_topics else "<none>",
                )
                to_stop = await coordinator.unsubscribe(client_id, unsubscribed_topics)
                if stream_manager is not None:
                    await stream_manager.remove_topics(client_id, unsubscribed_topics)
                    if to_stop:
                        await stream_manager.stop_streams(to_stop)

            LOGGER.debug("Sending WebSocket response to %s: %s", client_id, response)
            await _send_json_safe(websocket, response)
            if action == "subscribe" and response.get("type") == "ack":
                topics = response.get("topics") or []
                if WATCHLIST_TOPIC in topics:
                    await push_watchlist_snapshot(
                        app, hub, client_id, username=str(metadata.get("username") or "")
                    )
                if "auth.current" in topics:
                    payload = build_current_user_payload(
                        username=str(metadata.get("username") or ""),
                        roles=metadata.get("roles") or [],
                        expires_at=str(metadata.get("expires_at") or ""),
                    )
                    await hub.send_direct(
                        client_id,
                        {
                            "type": "event",
                            "event": "auth.current",
                            "payload": payload,
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                if "license.snapshot" in topics:
                    request_state = type("RequestState", (), {"request_id": None})()
                    request = type(
                        "LightweightRequest",
                        (),
                        {"app": app, "state": request_state},
                    )()
                    payload = await publish_license_snapshot(request, broadcast=False)
                    await hub.send_direct(
                        client_id,
                        {
                            "type": "event",
                            "event": "license.snapshot",
                            "payload": payload,
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                if LICENSE_RECOVERY_TOPIC in topics:
                    recovery_events = getattr(app.state, "license_recovery_events", {})
                    if isinstance(recovery_events, Mapping):
                        for stored in recovery_events.values():
                            if not isinstance(stored, Mapping):
                                continue
                            if str(stored.get("username") or "") != str(metadata.get("username") or ""):
                                continue
                            recovery_event = stored.get("event")
                            if not isinstance(recovery_event, Mapping):
                                continue
                            await hub.send_direct(
                                client_id,
                                {
                                    "type": "event",
                                    "event": LICENSE_RECOVERY_TOPIC,
                                    "payload": dict(recovery_event),
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                },
                            )
                if "system.info" in topics:
                    payload = await build_system_info_payload(app)
                    await hub.send_direct(
                        client_id,
                        {
                            "type": "event",
                            "event": "system.info",
                            "payload": payload,
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                if "risk.exit.summary" in topics and (exit_summary_task is None or exit_summary_task.done()):
                    exit_summary_task = asyncio.create_task(_push_exit_summary_snapshot(app, hub, client_id))
                for topic, account_id in halt_accounts.items():
                    if topic in topics:
                        await _push_global_halt_snapshot(app, hub, client_id, topic, account_id)
                if "strategy_spec.runtime" in topics and payload.get("include_runtime_snapshot") is not False:
                    await _push_strategy_spec_runtime_snapshot(app, hub, client_id)
                for topic in topics:
                    prefix = "strategy_spec.runtime.deployment."
                    if not isinstance(topic, str) or not topic.startswith(prefix):
                        continue
                    try:
                        deployment_id = int(topic[len(prefix):])
                    except ValueError:
                        continue
                    if deployment_id > 0:
                        await _push_strategy_spec_runtime_snapshot(
                            app,
                            hub,
                            client_id,
                            event_topic=topic,
                            deployment_ids={deployment_id},
                        )
                if "screener.runtime.summary" in topics:
                    await _push_screeners_runtime_snapshot(app, hub, client_id)
                if "services.status" in topics:
                    cache = getattr(app.state, "service_status_cache", None) or {}
                    cache_updated_at = cache.get("updated_at")
                    next_refresh_at = cache.get("next_refresh_at")
                    refresh_interval = cache.get("refresh_interval")
                    next_refresh_in = None
                    if isinstance(next_refresh_at, datetime):
                        next_refresh_in = max(
                            0.0,
                            (
                                next_refresh_at - datetime.now(timezone.utc)
                            ).total_seconds(),
                        )
                    payload = {
                        "services": list(cache.get("services") or []),
                        "cache": {
                            "status": cache.get("status") or "unknown",
                            "last_updated": cache_updated_at.isoformat()
                            if isinstance(cache_updated_at, datetime)
                            else None,
                            "next_refresh_in": next_refresh_in,
                            "refresh_interval": float(refresh_interval)
                            if isinstance(refresh_interval, (int, float))
                            else None,
                            "error": cache.get("error"),
                        },
                    }
                    await hub.send_direct(
                        client_id,
                        {
                            "type": "event",
                            "event": "services.status",
                            "payload": payload,
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                if "notifications" in topics:
                    manager = getattr(app.state, "notifications", None)
                    if manager is not None:
                        try:
                            username = metadata.get("username") if metadata.get("anonymous") is False else None
                            if username and hasattr(manager, "list_with_stats"):
                                notifications, total, unread = await manager.list_with_stats(limit=100, username=username)
                            else:
                                notifications = await manager.list(limit=100)
                                total, unread = await manager.stats()
                        except Exception:
                            LOGGER.exception(
                                "Failed to push initial notifications snapshot to %s",
                                client_id,
                            )
                        else:
                            await hub.send_direct(
                                client_id,
                                {
                                    "type": "event",
                                    "event": "notifications",
                                    "payload": {
                                        "items": [
                                            item.to_dict() for item in notifications
                                        ],
                                        "total": total,
                                        "unread": unread,
                                        "snapshot": True,
                                    },
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                },
                            )
                if "orders.snapshot" in topics and payload.get("include_orders_snapshot") is not False:
                    broadcaster = getattr(
                        app.state, "orders_snapshot_broadcaster", None
                    )
                    if broadcaster is not None:
                        try:
                            await broadcaster.publish_snapshot_to_client(client_id)
                        except Exception:
                            LOGGER.exception(
                                "Failed to push initial orders snapshot to %s",
                                client_id,
                            )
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
        LOGGER.debug("WebSocket client %s disconnected", client_id)
        pass
    except Exception:
        LOGGER.exception("WebSocket client %s handler failed", client_id)
        raise
    finally:
        LOGGER.debug("Cleaning up WebSocket client %s", client_id)
        if exit_summary_task is not None:
            exit_summary_task.cancel()
            await asyncio.gather(exit_summary_task, return_exceptions=True)
        if account_updates_subscribed:
            try:
                await _unsubscribe_account_updates(app, client_id)
            except Exception:
                LOGGER.exception(
                    "Failed to cleanup account subscription for WebSocket client %s",
                    client_id,
                )
        try:
            await hub.unregister_client(client_id)
        except Exception:
            LOGGER.exception("Failed to unregister WebSocket client %s", client_id)
        if stream_manager is not None:
            try:
                await stream_manager.release_client(client_id)
            except Exception:
                LOGGER.exception(
                    "Failed to release market stream resources for WebSocket client %s",
                    client_id,
                )
        if coordinator is not None:
            try:
                await coordinator.release_client(client_id)
            except Exception:
                LOGGER.exception(
                    "Failed to release market subscriptions for WebSocket client %s",
                    client_id,
                )


def _authenticate_websocket(websocket: WebSocket, *, auth_token: str | None = None) -> dict[str, Any] | None:
    app = websocket.app
    settings = getattr(app.state, "settings", None)
    auth_optional = bool(getattr(app.state, "auth_optional", False))
    token = auth_token if auth_token is not None else str(websocket.query_params.get("token") or "").strip()
    public_tokens = {
        value.strip()
        for value in (
            "anonymous",
            os.environ.get("PUBLIC_ACCESS_TOKEN"),
            os.environ.get("VITE_PUBLIC_ACCESS_TOKEN"),
            os.environ.get("VITE_ACCESS_TOKEN"),
            "public-access-token",
        )
        if isinstance(value, str) and value.strip()
    }
    if auth_optional and (not token or token in public_tokens):
        username = getattr(app.state, "anonymous_username", "guest")
        roles = tuple(getattr(app.state, "anonymous_roles", tuple()))
        return {
            "username": username,
            "roles": list(roles),
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=3650)).isoformat(),
            "anonymous": True,
        }
    if not token or settings is None:
        return None
    try:
        payload = verify_trading_access(app, token, getattr(settings, "jwt_secret", "change-me"))
        if payload.get("sid"):
            if auth_token is None:
                return None
            require_browser_origin(websocket, csrf=False)
            websocket.state.browser_session_id = payload["sid"]
            websocket.state.browser_access_expires = payload["exp"]
            websocket.state.browser_validation_until = time_module.monotonic() + 5
    except TokenExpiredError:
        LOGGER.debug("Rejected WebSocket connection with expired token")
        return None
    except (InvalidTokenError, HTTPException):
        LOGGER.debug("Rejected WebSocket connection with invalid token")
        return None
    username = str(payload.get("sub") or "").strip()
    if not username:
        return None
    raw_roles = payload.get("roles")
    roles = [str(role) for role in raw_roles if role] if isinstance(raw_roles, list) else []
    expires_at = datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc).isoformat()
    return {
        "username": username,
        "roles": roles,
        "expires_at": expires_at,
        "anonymous": False,
    }


def _get_account_client(app: Any) -> Any | None:
    client = getattr(app.state, "account_client", None)
    if client is None:
        LOGGER.warning(
            "Account update subscription requested but account client is not configured"
        )
        return None
    return client


async def _subscribe_account_updates(app: Any, client_id: str) -> bool:
    client = _get_account_client(app)
    if client is None:
        return False
    try:
        await client.subscribe(client_id=client_id)
    except Exception:
        LOGGER.exception(
            "Failed to subscribe account updates for WebSocket client %s", client_id
        )
        return False
    return True


async def _unsubscribe_account_updates(app: Any, client_id: str) -> None:
    client = _get_account_client(app)
    if client is None:
        return
    try:
        await client.unsubscribe(client_id=client_id)
    except Exception:
        LOGGER.exception(
            "Failed to unsubscribe account updates for WebSocket client %s", client_id
        )


def _build_subscription_ack(details: SubscriptionDetails) -> dict[str, object]:
    record = details.record
    payload: dict[str, object] = {
        "subscription_id": record.subscription_id,
        "symbol": record.symbol,
        "enable_dom": record.enable_dom,
        "enable_ticker": record.enable_ticker,
        "enable_latest_price": record.enable_latest_price,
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
        (
            "latest_price",
            record.latest_price_stream_enabled,
            record.latest_price_subscribers,
        ),
        ("bars", record.bar_stream_enabled, record.bar_subscribers),
    ):
        stream_payload: dict[str, Any] = {"enabled": bool(enabled)}
        if collection:
            stream_payload["subscribers"] = [_json_safe(entry) for entry in collection]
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
            "market.price.latest": "latest_price",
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


async def _send_json_safe(websocket: WebSocket, data: Any) -> None:
    if websocket.application_state == WebSocketState.DISCONNECTED:
        raise WebSocketDisconnect()

    if not await guard_browser_websocket(websocket):
        return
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
