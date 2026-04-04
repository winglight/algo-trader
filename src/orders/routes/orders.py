"""Order management API routes for the Orders service."""


from typing import Any, List, Mapping

from datetime import datetime, timezone, timedelta
import logging

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.common.schemas import ExitSignal as RuntimeExitSignal
from src.common.schemas import OrderExecutionResult as RuntimeOrderExecutionResult
from src.common.schemas import OrderIntent as RuntimeOrderIntent
from src.common.orders import OrderSide
from src.orders.models import OrderQuery, OrderSource, OrderStatus, OrderType, OrderRecord
from src.orders.repository import OrderRepository
from src.orders.service import (
    BulkCancelResult,
    OrderExecutionError,
    OrderExecutionService,
    OrderNotFoundError,
    OrderSubmission,
)

__all__ = ["router"]


router = APIRouter(tags=["orders"])
LOGGER = logging.getLogger(__name__)


class OrderSubmissionPayload(BaseModel):
    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    limit_price: float | None = None
    stop_price: float | None = None
    tif: str | None = None
    exchange: str | None = None
    currency: str | None = None
    account: str | None = None
    sec_type: str = "STK"
    last_trade_date: str | None = None
    multiplier: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    command_id: str | None = None
    client_order_id: str | None = None
    order_source: OrderSource | None = None
    strategy: str | None = None
    strategy_name: str | None = None
    rule_id: str | None = None
    parent_order_id: str | None = None
    notes: str | None = None
    raw_payload: dict[str, Any] | None = None
    decision_trace_id: str | None = None
    sim_run_id: str | None = None
    exec_plan_id: str | None = None
    invoker: str | None = None
    invoker_type: str | None = None
    invoker_price: float | None = None
    metrics_owner_id: str | None = None
    outside_rth: bool | None = Field(default=None, alias="outsideRth")

    model_config = ConfigDict(
        use_enum_values=False,
        extra="allow",
        populate_by_name=True,
    )

    def to_submission(self) -> OrderSubmission:
        data = self.model_dump()
        field_names = set(OrderSubmission.__dataclass_fields__.keys())

        submission_data: dict[str, Any] = {
            key: value for key, value in data.items() if key in field_names
        }

        extras = {key: value for key, value in data.items() if key not in field_names}

        if extras:
            raw_payload = submission_data.get("raw_payload")
            if raw_payload is None:
                submission_data["raw_payload"] = extras
            elif isinstance(raw_payload, dict):
                # Preserve any explicit raw payload data while tracking extras.
                submission_data["raw_payload"] = {**raw_payload, **extras}

        return OrderSubmission(**submission_data)



class CancelAllPayload(BaseModel):
    reason: str | None = None


class OrderExecutionResponse(BaseModel):
    order: dict[str, Any]
    executionResult: dict[str, Any] | None = None


class CancelOrderPayload(BaseModel):
    id: int | None = None
    ib_order_id: str | None = None
    client_order_id: str | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _validate_identifier(cls, values: Any) -> Any:
        if not any((values.id, values.ib_order_id, values.client_order_id)):
            raise ValueError("at least one identifier must be provided")
        return values


def _get_service(request: Request) -> OrderExecutionService:
    service = getattr(request.app.state, "order_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Orders service unavailable",
        )
    return service


def _get_repository(request: Request) -> OrderRepository:
    repository = getattr(request.app.state, "order_repository", None)
    if repository is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Order repository unavailable",
        )
    return repository


def _record_payload(record: OrderRecord) -> dict[str, Any]:
    payload = record.as_dict()
    payload["pnl_estimated"] = False
    raw_payload = payload.get("raw_payload")
    metadata: Mapping[str, Any] | None = None
    if isinstance(raw_payload, Mapping):
        metadata_value = raw_payload.get("metadata")
        if isinstance(metadata_value, Mapping):
            metadata = metadata_value
    execution_kind = None
    if isinstance(metadata, Mapping):
        execution_kind = metadata.get("execution_kind") or metadata.get("executionKind")
    if execution_kind is not None:
        payload["execution_kind"] = str(execution_kind)
    if isinstance(raw_payload, Mapping):
        intent_id = raw_payload.get("intent_id") or raw_payload.get("intentId")
        if intent_id is None and isinstance(metadata, Mapping):
            intent_id = metadata.get("intent_id") or metadata.get("intentId")
        if intent_id is not None:
            payload["intent_id"] = str(intent_id)
        exit_id = raw_payload.get("exit_id") or raw_payload.get("exitId")
        if exit_id is None and isinstance(metadata, Mapping):
            exit_id = metadata.get("exit_id") or metadata.get("exitId")
        if exit_id is not None:
            payload["exit_id"] = str(exit_id)
    return payload


def _execution_status_for_order(status_value: OrderStatus | None) -> str:
    if status_value in {OrderStatus.SUBMITTED, OrderStatus.PENDING_SUBMIT, OrderStatus.PRESUBMITTED}:
        return "submitted"
    if status_value is OrderStatus.FILLED:
        return "filled"
    if status_value in {OrderStatus.CANCELLED, OrderStatus.API_CANCELLED}:
        return "cancelled"
    if status_value in {OrderStatus.REJECTED, OrderStatus.INACTIVE}:
        return "rejected"
    return "accepted"


def _build_execution_result(
    *,
    record: OrderRecord,
    intent_id: str | None = None,
    exit_id: str | None = None,
) -> dict[str, Any]:
    result = RuntimeOrderExecutionResult(
        executionId=f"order-exec:{record.id or record.command_id or 'unknown'}",
        status=_execution_status_for_order(record.status),
        ts=datetime.now(timezone.utc).isoformat(),
        orderId=str(record.id) if record.id is not None else None,
        intentId=intent_id,
        exitId=exit_id,
        reason=record.rejection_reason,
        metadata={
            "executionKind": "exit" if exit_id else "intent",
            "commandId": record.command_id,
            "decisionTraceId": record.decision_trace_id,
            "simRunId": record.sim_run_id,
            "execPlanId": record.exec_plan_id,
        },
    )
    return result.model_dump(by_alias=True, mode="json")


def _combine_status_filters(request: Request, initial: List[OrderStatus]) -> List[OrderStatus]:
    filters = list(initial)
    for key in ("status", "statuses"):
        for value in request.query_params.getlist(key):
            try:
                status_enum = OrderStatus(value)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Unknown order status: {value}",
                ) from exc
            if status_enum not in filters:
                filters.append(status_enum)
    return filters


@router.get("/orders", summary="List orders with optional filters")
async def list_orders(
    request: Request,
    command_id: str | None = Query(None, description="Filter by command id"),
    symbol: str | None = Query(None, description="Filter by symbol"),
    decision_trace_id: str | None = Query(None, description="Filter by decision trace id"),
    sim_run_id: str | None = Query(None, description="Filter by simulation run id"),
    exec_plan_id: str | None = Query(None, description="Filter by execution plan id"),
    status: List[OrderStatus] = Query(default_factory=list, description="Filter by status"),
    strategy: str | None = Query(None, description="Filter by strategy identifier"),
    metrics_owner_id: str | None = Query(
        None, description="Filter by metrics owner identifier"
    ),
    order_source: OrderSource | None = Query(
        None,
        description="Filter by order source",
        alias="source",
    ),
    rule_id: str | None = Query(
        None,
        description="Filter by originating risk rule identifier",
        alias="rule_id",
    ),
    account: str | None = Query(None, description="Filter by IB account"),
    start: datetime | None = Query(None, description="Filter orders created after this timestamp"),
    end: datetime | None = Query(None, description="Filter orders created before this timestamp"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=500, description="Number of orders per page"),
    include_deleted: bool = Query(False, description="Include soft-deleted orders"),
    include_child_orders: bool = Query(
        False,
        description="Include child fill records linked through parent_order_id",
    ),
) -> dict[str, Any]:
    repository = _get_repository(request)
    statuses = _combine_status_filters(request, list(status))
    query = OrderQuery(
        command_id=command_id,
        symbol=symbol,
        statuses=statuses or None,
        strategy=strategy,
        decision_trace_id=decision_trace_id,
        sim_run_id=sim_run_id,
        exec_plan_id=exec_plan_id,
        metrics_owner_id=metrics_owner_id,
        order_source=order_source,
        rule_id=rule_id,
        account=account,
        created_from=start,
        created_to=end,
        include_deleted=include_deleted,
        include_child_orders=include_child_orders,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    records = await repository.list(query)
    total = await repository.count(query)
    return {
        "items": [_record_payload(record) for record in records],
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_next": page * page_size < total,
    }


@router.post(
    "/orders",
    status_code=status.HTTP_201_CREATED,
    summary="Submit a new order",
)
@router.post(
    "/orders/submit",
    status_code=status.HTTP_201_CREATED,
    include_in_schema=False,
)
async def submit_order(request: Request, payload: OrderSubmissionPayload) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.submit_order(payload.to_submission())
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        repository = None
        try:
            repository = _get_repository(request)
        except Exception:
            repository = None
        data = payload.model_dump()
        side = data.get("side")
        record = OrderRecord(
            symbol=payload.symbol,
            action=getattr(side, "value", str(side)) if side is not None else None,
            side=payload.side,
            quantity=payload.quantity,
            order_type=payload.order_type,
            limit_price=payload.limit_price,
            stop_price=payload.stop_price,
            status=OrderStatus.REJECTED,
            order_source=payload.order_source,
            strategy=payload.strategy,
            strategy_name=payload.strategy_name,
            rule_id=payload.rule_id,
            parent_order_id=payload.parent_order_id,
            exchange=payload.exchange,
            sec_type=payload.sec_type,
            notes=payload.notes,
            account=payload.account,
            raw_payload=payload.raw_payload,
            decision_trace_id=payload.decision_trace_id,
            sim_run_id=payload.sim_run_id,
            exec_plan_id=payload.exec_plan_id,
            rejection_reason=str(exc) or None,
        )
        try:
            if repository is not None:
                created = await repository.create(record)
                if created is not None:
                    if getattr(created, "rejection_reason", None) in (None, "") and getattr(record, "rejection_reason", None):
                        created.rejection_reason = record.rejection_reason
                    record = created
        except Exception:
            pass
        return {"order": _record_payload(record)}
    return {"order": _record_payload(record)}


@router.post(
    "/orders/intent",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderExecutionResponse,
    summary="Submit a standardized order intent",
)
async def submit_order_intent(
    request: Request,
    payload: RuntimeOrderIntent,
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.submit_order_intent(payload)
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {
        "order": _record_payload(record),
        "executionResult": _build_execution_result(
            record=record,
            intent_id=payload.intent_id,
        ),
    }


@router.post(
    "/orders/exit",
    status_code=status.HTTP_201_CREATED,
    response_model=OrderExecutionResponse,
    summary="Submit a standardized exit signal",
)
async def submit_exit_signal(
    request: Request,
    payload: RuntimeExitSignal,
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.submit_exit_signal(payload)
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {
        "order": _record_payload(record),
        "executionResult": _build_execution_result(
            record=record,
            exit_id=payload.exit_id,
        ),
    }



@router.delete(
    "/orders/{order_id}",
    summary="Cancel a single order",
)
async def cancel_order(
    order_id: int,
    request: Request,
    reason: str | None = Query(None, description="Optional cancellation reason"),
    wait_for_identifier: bool = Query(
        False,
        description="Wait for broker identifier before attempting cancellation",
    ),
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.cancel_order(
            order_id,
            reason=reason,
            wait_for_identifier=wait_for_identifier,
        )
    except OrderNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"order": _record_payload(record)}


@router.post(
    "/orders/cancel",
    summary="Cancel an order using any identifier",
)
async def cancel_order_with_payload(
    request: Request, payload: CancelOrderPayload
) -> dict[str, Any]:
    service = _get_service(request)
    try:
        record = await service.cancel_order_by_identifier(
            id=payload.id,
            ib_order_id=payload.ib_order_id,
            client_order_id=payload.client_order_id,
            reason=payload.reason,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except OrderNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderExecutionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return {"order": _record_payload(record)}


@router.post("/orders/cancel_all", summary="Cancel all active orders")
async def cancel_all_orders(
    request: Request,
    payload: CancelAllPayload | None = None,
) -> dict[str, Any]:
    service = _get_service(request)
    result: BulkCancelResult = await service.cancel_all_orders(
        reason=payload.reason if payload else None
    )
    return {
        "cancelled": result.cancelled,
        "failed": [
            {"order_id": order_id, "reason": reason}
            for order_id, reason in result.failed
        ],
    }


@router.post("/orders/sync", summary="Synchronize order status with IB")
async def sync_orders(request: Request) -> dict[str, Any]:
    service = _get_service(request)
    request_id = getattr(request.state, "request_id", None)
    try:
        job_id, started = await service.start_manual_sync_with_broker(
            lookback=timedelta(minutes=30),
            match_window=timedelta(minutes=20),
            include_stale=True,
            trigger="api",
            request_id=request_id,
        )
    except Exception as exc:
        LOGGER.exception("orders.sync.enqueue_failed", exc_info=exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to schedule orders synchronisation",
        ) from exc

    sync_state = "running" if started else "already_running"
    return {
        "accepted": True,
        "job_id": job_id,
        "started": started,
        "status": sync_state,
        "received_at": datetime.now(timezone.utc).isoformat(),
    }
