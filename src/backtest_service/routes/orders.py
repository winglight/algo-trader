"""Order submission and query endpoints for the backtest service."""

from __future__ import annotations

from datetime import timezone
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from pydantic import BaseModel, ConfigDict, Field
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from ..matching import BacktestOrder
from ..orders import BacktestOrdersRegistry, RunOrdersContext
from ..service import BacktestService
from .backtests import get_backtest_service_dependency

__all__ = ["router"]


router = APIRouter(prefix="/api/backtests/{run_id}", tags=["orders"])


class OrderSubmissionPayload(BaseModel):
    """Subset of the live orders API payload supported in backtests."""

    symbol: str
    side: str
    quantity: float
    order_type: str = Field(alias="type", default="MARKET")
    limit_price: float | None = Field(default=None, alias="limitPrice")
    client_order_id: str | None = Field(default=None, alias="clientOrderId")
    order_source: str | None = Field(default=None, alias="orderSource")
    strategy: str | None = None
    strategy_name: str | None = Field(default=None, alias="strategyName")
    notes: str | None = None
    invoker: str | None = None
    invoker_type: str | None = Field(default=None, alias="invokerType")
    invoker_price: float | None = Field(default=None, alias="invokerPrice")
    tif: str | None = None
    raw_payload: dict[str, Any] | None = Field(default=None, alias="rawPayload")
    metrics_owner_id: str | None = Field(
        default=None, alias="metricsOwnerId"
    )

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    def metadata(self) -> dict[str, object]:
        payload = self.model_dump(by_alias=True)
        for key in ("symbol", "side", "quantity", "type", "limitPrice", "clientOrderId", "invokerPrice"):
            payload.pop(key, None)
        return {key: value for key, value in payload.items() if value is not None}


class CancelOrderPayload(BaseModel):
    id: int | None = None
    client_order_id: str | None = Field(default=None, alias="clientOrderId")
    reason: str | None = None

    model_config = ConfigDict(populate_by_name=True)

    def resolve_identifier(self) -> str | None:
        if self.id is not None:
            return str(self.id)
        return None


def _get_orders_registry(request: Request) -> BacktestOrdersRegistry:
    registry = getattr(request.app.state, "orders_registry", None)
    if registry is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Orders registry unavailable")
    return registry


async def _get_context(request: Request, run_id: str) -> RunOrdersContext:
    registry = _get_orders_registry(request)
    context = await registry.get(run_id)
    if context is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run orders context not available")
    return context


def _order_to_payload(stored) -> dict[str, Any]:
    payload = stored.as_dict()
    payload.setdefault("run_id", stored.order.run_id)
    payload.setdefault("status", stored.order.status)
    payload.setdefault("order_type", stored.order.order_type)
    payload.setdefault("side", stored.order.side)
    payload["filled_quantity"] = stored.order.filled_quantity
    payload["remaining_quantity"] = stored.order.remaining_quantity
    return payload


def _fill_to_payload(fill) -> dict[str, Any]:
    payload = fill.as_dict()
    if "timestamp" not in payload:
        payload["timestamp"] = fill.timestamp.astimezone(timezone.utc).isoformat()
    return payload


def _normalize_symbol(symbol: str) -> str:
    value = symbol.strip().upper()
    if not value:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "symbol is required")
    return value


def _normalize_side(side: str) -> str:
    value = side.strip().upper()
    if value not in {"BUY", "SELL"}:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "side must be BUY or SELL")
    return value


def _normalize_order_type(order_type: str) -> str:
    value = order_type.strip().upper()
    if value not in {"MARKET", "LIMIT"}:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unsupported order type")
    return value


@router.post(
    "/orders",
    status_code=status.HTTP_201_CREATED,
    summary="Submit a new backtest order",
)
async def submit_order(
    request: Request,
    run_id: str,
    payload: OrderSubmissionPayload,
) -> dict[str, Any]:
    context = await _get_context(request, run_id)
    symbol = _normalize_symbol(payload.symbol)
    side = _normalize_side(payload.side)
    order_type = _normalize_order_type(payload.order_type)

    if payload.quantity <= 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "quantity must be positive")

    limit_price = payload.limit_price
    if order_type == "LIMIT" and limit_price is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "limit orders require limit_price")

    async with context.lock:
        order = BacktestOrder(
            run_id=run_id,
            order_id="",
            symbol=symbol,
            side=side,
            quantity=float(payload.quantity),
            order_type=order_type,
            limit_price=float(limit_price) if limit_price is not None else None,
        )
        stored = context.register_order(
            order,
            client_order_id=payload.client_order_id,
            metadata=payload.metadata(),
        )
        await context.publish_event({"type": "order", "order": _order_to_payload(stored)})

        execution_price = payload.invoker_price
        if execution_price is None:
            execution_price = context.get_price(symbol)
        if execution_price is None:
            if order_type == "LIMIT" and order.limit_price is not None:
                execution_price = order.limit_price
            else:
                raise HTTPException(status.HTTP_409_CONFLICT, "market price unavailable for order execution")

        fills = await context.matcher.match_order(order, price=float(execution_price))
        context.record_fills(stored, fills)
        for fill in fills:
            await context.ledger.apply_fill(fill)

    return {"order": _order_to_payload(stored), "fills": [_fill_to_payload(fill) for fill in fills]}


@router.post("/orders/cancel", summary="Cancel an active order")
async def cancel_order(
    request: Request,
    run_id: str,
    payload: CancelOrderPayload,
) -> dict[str, Any]:
    context = await _get_context(request, run_id)
    identifier = payload.resolve_identifier()
    async with context.lock:
        stored = None
        if identifier is not None:
            stored = context.get_order(identifier)
        if stored is None and payload.client_order_id:
            stored = context.find_by_client_order_id(payload.client_order_id)
        if stored is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "order was not found")
        reason = payload.reason or "cancelled"
        await context.matcher.cancel_order(stored.order, reason=reason)
        stored.touch()
    return {"order": _order_to_payload(stored)}


@router.get("/orders", summary="List submitted orders")
async def list_orders(
    request: Request,
    run_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
) -> dict[str, Any]:
    context = await _get_context(request, run_id)
    orders = sorted(context.list_orders(), key=lambda entry: entry.created_at, reverse=True)
    total = len(orders)
    start = (page - 1) * page_size
    end = start + page_size
    items = [_order_to_payload(order) for order in orders[start:end]]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_next": end < total,
    }


@router.get("/orders/{order_id}", summary="Fetch a single order")
async def get_order(request: Request, run_id: str, order_id: str) -> dict[str, Any]:
    context = await _get_context(request, run_id)
    stored = context.get_order(order_id)
    if stored is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order was not found")
    return {"order": _order_to_payload(stored)}


@router.get("/fills", summary="List recorded fills for a run")
async def list_fills(request: Request, run_id: str) -> dict[str, Any]:
    context = await _get_context(request, run_id)
    fills = [_fill_to_payload(fill) for fill in context.list_fills()]
    return {"items": fills, "total": len(fills)}


@router.websocket("/orders/stream")
async def stream_orders(
    websocket: WebSocket,
    run_id: str,
    service: BacktestService = Depends(get_backtest_service_dependency),
) -> None:
    await websocket.accept()
    try:
        async for payload in service.iter_run_events(run_id):
            if payload.get("stream") != "orders" and payload.get("type") not in {"order", "fill", "cancel"}:
                continue
            if websocket.application_state != WebSocketState.CONNECTED:
                break
            await websocket.send_json(payload)
    except HTTPException:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
    except WebSocketDisconnect:  # pragma: no cover - client disconnected
        return
    except Exception:  # noqa: BLE001
        await websocket.close(code=status.WS_1011_INTERNAL_ERROR)

