"""Endpoints for evaluating orders and positions against risk rules."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request, status

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.risk.engine import RiskDecision
from ati_shared_sdk.common.risk.pre_entry import evaluate_pre_entry_trend_risk
from ati_shared_sdk.common.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel
from src.risk_service.global_state import GlobalRiskCache
from src.risk_service.schemas import (
    OrderEvaluationPayload,
    OrderEvaluationResponse,
    PreEntryEvaluationPayload,
    PreEntryEvaluationResponse,
    PositionEvaluationPayload,
    PositionEvaluationResponse,
)
from src.risk_service.spec_runtime import (
    SpecRuntimeRecord,
    build_spec_runtime_record,
    evaluate_exit_v2,
    evaluate_order_v2,
    no_overnight_rules,
)
from src.risk_service.state import compute_unrealized_pnl

__all__ = ["router"]

router = APIRouter(prefix="/risk", tags=["evaluation"])


def _get_service(request: Request):
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Risk service unavailable",
        )
    return service


def _get_spec_registry(request: Request):
    return getattr(request.app.state, "spec_runtime_registry", None)


async def _resolve_order_account_equity(
    payload: OrderEvaluationPayload,
    request: Request,
) -> float | None:
    if payload.account_equity is not None and payload.account_equity > 0:
        return float(payload.account_equity)
    runtime = getattr(request.app.state, "global_runtime", None)
    if runtime is not None:
        diagnostics = (
            await runtime.describe_halt_status(payload.adapter_id)
            if payload.adapter_id
            else await runtime.describe_halt_status()
        )
        metrics = diagnostics.get("metrics")
        if isinstance(metrics, dict):
            latest_equity = metrics.get("latest_equity")
            try:
                parsed_equity = float(latest_equity)
            except (TypeError, ValueError):
                parsed_equity = 0.0
            if parsed_equity > 0:
                return parsed_equity
    manager = getattr(request.app.state, "redis_manager", None)
    if manager is None:
        return None
    cache = GlobalRiskCache(manager)
    if payload.adapter_id:
        await cache.bind_adapter(payload.adapter_id)
    ledger = await cache.load_daily_equity_ledger()
    if not isinstance(ledger, dict):
        return None
    try:
        parsed_equity = float(ledger.get("latest_equity"))
    except (TypeError, ValueError):
        return None
    return parsed_equity if parsed_equity > 0 else None


def _parse_exit_payload_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _record_runtime_timeframe_seconds(record: SpecRuntimeRecord) -> int | None:
    ee_spec = record.exit_engine_spec
    strategy_ee = ee_spec.strategy_ee_spec if ee_spec is not None else None
    runtime = strategy_ee.runtime if strategy_ee is not None else None
    timeframe = str(runtime.timeframe or "").strip().lower() if runtime is not None else ""
    if len(timeframe) < 2:
        return None
    unit = timeframe[-1]
    try:
        amount = int(timeframe[:-1])
    except ValueError:
        return None
    if amount <= 0:
        return None
    if unit == "s":
        return amount
    if unit == "m":
        return amount * 60
    if unit == "h":
        return amount * 3600
    if unit == "d":
        return amount * 86400
    return None


def _exit_payload_holding_metrics(
    *,
    payload: dict[str, object],
    record: SpecRuntimeRecord,
) -> tuple[int | None, int | None]:
    raw_holding_seconds = payload.get("holdingSeconds") or payload.get("holding_seconds")
    raw_holding_bars = payload.get("holdingBars") or payload.get("holding_bars")
    holding_seconds: int | None = None
    holding_bars: int | None = None
    if raw_holding_seconds is not None:
        holding_seconds = max(0, int(float(raw_holding_seconds)))
    else:
        opened_at = _parse_exit_payload_datetime(payload.get("positionOpenedAt") or payload.get("position_opened_at"))
        if opened_at is not None:
            holding_seconds = max(0, int((datetime.now(timezone.utc) - opened_at).total_seconds()))
        else:
            holding_bars = 0
    if raw_holding_bars is not None:
        holding_bars = max(0, int(float(raw_holding_bars)))
    elif holding_seconds is not None:
        timeframe_seconds = _record_runtime_timeframe_seconds(record)
        if timeframe_seconds is not None and timeframe_seconds > 0:
            holding_bars = holding_seconds // timeframe_seconds
        else:
            holding_bars = 0
    return holding_bars, holding_seconds


def _runtime_record_from_payload(payload: OrderEvaluationPayload) -> SpecRuntimeRecord | None:
    if not payload.workflow_id or not payload.strategy_id or not payload.spec_hash:
        return None
    if payload.risk_management_spec is None and payload.exit_engine_spec is None:
        return None
    return build_spec_runtime_record(
        {
            "workflowId": payload.workflow_id,
            "strategyId": payload.strategy_id,
            "specHash": payload.spec_hash,
            "riskManagementSpec": payload.risk_management_spec,
            "exitEngineSpec": payload.exit_engine_spec,
            "sourcePackageKey": payload.source_package_key,
        }
    )


def _resolve_halt_until_active(halt_until: object) -> tuple[bool, str | None]:
    if not isinstance(halt_until, str):
        return False, None
    token = halt_until.strip()
    if not token:
        return False, None
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError:
        return False, token
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) < parsed.astimezone(timezone.utc), token


def _resolve_remaining_halt_seconds(halt_until: object) -> int | None:
    if not isinstance(halt_until, str):
        return None
    token = halt_until.strip()
    if not token:
        return None
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(
        max(
            0.0,
            (
                parsed.astimezone(timezone.utc) - datetime.now(timezone.utc)
            ).total_seconds(),
        )
    )


def _format_remaining_duration(total_seconds: int | None) -> str | None:
    if total_seconds is None:
        return None
    if total_seconds <= 0:
        return "0分钟"
    days, remainder = divmod(int(total_seconds), 86_400)
    hours, remainder = divmod(remainder, 3_600)
    minutes, seconds = divmod(remainder, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if minutes:
        parts.append(f"{minutes}分钟")
    if seconds and not parts:
        parts.append(f"{seconds}秒")
    return "".join(parts) if parts else "0分钟"


async def _build_global_halt_decision(
    payload: OrderEvaluationPayload,
    request: Request,
) -> RiskDecision | None:
    runtime = getattr(request.app.state, "global_runtime", None)
    daily_halt = False
    halt_until: str | None = None
    diagnostics: dict[str, object] = {}
    if runtime is not None:
        diagnostics = (
            await runtime.describe_halt_status(payload.adapter_id)
            if payload.adapter_id
            else await runtime.describe_halt_status()
        )
        daily_halt = bool(diagnostics.get("daily_halt"))
        raw_halt_until = diagnostics.get("halt_until")
        halt_until = str(raw_halt_until).strip() or None if raw_halt_until is not None else None
    else:
        manager = getattr(request.app.state, "redis_manager", None)
        if manager is None:
            return None
        cache = GlobalRiskCache(manager)
        if payload.adapter_id:
            await cache.bind_adapter(payload.adapter_id)
        daily_halt = await cache.is_daily_halt()
        halt_until = await cache.get_halt_until()
        diagnostics = {
            "daily_halt": daily_halt,
            "halt_until": halt_until,
        }

    halt_until_active, halt_until_text = _resolve_halt_until_active(halt_until)
    if not daily_halt and not halt_until_active:
        return None

    active_reasons_raw = diagnostics.get("active_reasons")
    if isinstance(active_reasons_raw, list):
        active_reasons = [
            str(item).strip() for item in active_reasons_raw if str(item).strip()
        ]
    else:
        active_reasons = []
    halt_reason_summary_raw = diagnostics.get("halt_reason_summary")
    halt_reason_summary = (
        str(halt_reason_summary_raw).strip()
        if halt_reason_summary_raw is not None and str(halt_reason_summary_raw).strip()
        else None
    )
    remaining_seconds_raw = diagnostics.get("remaining_seconds")
    try:
        remaining_seconds = (
            int(remaining_seconds_raw)
            if remaining_seconds_raw is not None
            else _resolve_remaining_halt_seconds(halt_until)
        )
    except (TypeError, ValueError):
        remaining_seconds = _resolve_remaining_halt_seconds(halt_until)
    remaining_duration_raw = diagnostics.get("remaining_duration")
    remaining_duration = (
        str(remaining_duration_raw).strip()
        if remaining_duration_raw is not None and str(remaining_duration_raw).strip()
        else None
    )
    if not remaining_duration and remaining_seconds is not None:
        remaining_duration = _format_remaining_duration(remaining_seconds)

    rule_id = "global_halt:daily" if daily_halt else "global_halt:until"
    message_parts = ["当前 Broker Adapter 的账户风控已暂停开仓/下单"]
    if active_reasons:
        message_parts.append(f"触发条件：{'；'.join(active_reasons)}")
    elif halt_reason_summary:
        message_parts.append(f"触发条件：{halt_reason_summary}")
    if remaining_duration:
        message_parts.append(f"剩余中断：{remaining_duration}")
    if halt_until_text:
        message_parts.append(f"恢复时间：{halt_until_text}")
    message = "；".join(message_parts)

    side = payload.side if isinstance(payload.side, OrderSide) else None
    event_metrics = {
        "event": "GLOBAL_TRADING_HALTED",
        "adapter_id": payload.adapter_id,
        "daily_halt": str(daily_halt).lower(),
        "halt_until": halt_until_text,
        "remaining_seconds": remaining_seconds,
        "remaining_duration": remaining_duration,
        "halt_reason_summary": halt_reason_summary,
    }
    if active_reasons:
        for index, reason in enumerate(active_reasons[:5], start=1):
            event_metrics[f"trigger_reason_{index}"] = reason
    thresholds = diagnostics.get("thresholds")
    if isinstance(thresholds, dict):
        event_metrics.update(
            {
                "max_drawdown_ratio": thresholds.get("max_drawdown_ratio"),
                "max_loss_streak_trades": thresholds.get("max_loss_streak_trades"),
                "consecutive_loss_days_threshold": thresholds.get(
                    "consecutive_loss_days_threshold"
                ),
                "daily_max_loss": thresholds.get("daily_max_loss"),
                "single_trade_max_loss": thresholds.get("single_trade_max_loss"),
            }
        )
    metrics = diagnostics.get("metrics")
    if isinstance(metrics, dict):
        event_metrics.update(
            {
                "drawdown_ratio": metrics.get("drawdown_ratio"),
                "daily_pnl": metrics.get("daily_pnl"),
                "loss_streak_trades": metrics.get("loss_streak_trades"),
                "loss_streak_days": metrics.get("loss_streak_days"),
            }
        )
    triggers = diagnostics.get("triggers")
    if isinstance(triggers, dict):
        event_metrics.update(
            {
                "trigger_drawdown": 1 if bool(triggers.get("drawdown")) else 0,
                "trigger_loss_streak_trades": 1
                if bool(triggers.get("loss_streak_trades"))
                else 0,
                "trigger_daily_max_loss": 1
                if bool(triggers.get("daily_max_loss"))
                else 0,
                "trigger_loss_streak_days": 1
                if bool(triggers.get("loss_streak_days"))
                else 0,
            }
        )
    event = RiskEvent(
        rule_id=rule_id,
        symbol=payload.symbol,
        message=message,
        level=RiskEventLevel.CRITICAL,
        created_at=datetime.now(timezone.utc),
        metrics=event_metrics,
        actions=(
            RiskAction(
                action=RiskActionType.BLOCK_ORDER,
                symbol=payload.symbol,
                side=side,
                quantity=payload.quantity,
                description="Block order while global halt is active",
            ),
        ),
    )
    return RiskDecision(
        permitted=False,
        reason="risk_global_halt",
        events=(event,),
    )


@router.post("/evaluate/order", summary="Evaluate an order submission")
async def evaluate_order(payload: OrderEvaluationPayload, request: Request) -> OrderEvaluationResponse:
    service = _get_service(request)
    fallback_position = None
    if payload.current_position is None:
        fallback_position = await service.resolve_current_position(
            payload.symbol,
            local_symbol=payload.local_symbol,
            contract_id=payload.contract_id,
        )
    global_halt_decision = await _build_global_halt_decision(payload, request)
    if global_halt_decision is not None:
        return OrderEvaluationResponse.from_decision(global_halt_decision)
    runtime_record = _runtime_record_from_payload(payload)
    registry = _get_spec_registry(request)
    registered = registry.resolve(
        workflow_id=payload.workflow_id, strategy_id=payload.strategy_id,
        spec_hash=payload.spec_hash,
    ) if registry is not None else None
    if registered is not None and no_overnight_rules(registered):
        runtime_record = registered
    if runtime_record is not None and no_overnight_rules(runtime_record):
        # Caller signal metadata cannot replace the deployment's session calendar.
        loader = getattr(service, "_spec_runtime_loader", None)
        if loader is not None:
            try:
                await service.reload_spec_runtime_for_symbols([payload.symbol])
                registered = registry.resolve(
                    workflow_id=payload.workflow_id, strategy_id=payload.strategy_id,
                    spec_hash=payload.spec_hash,
                ) if registry is not None else None
            except Exception:
                registered = None
        if registered is not None:
            runtime_record = replace(runtime_record, metadata=dict(registered.metadata))
        else:
            runtime_record = replace(runtime_record, metadata={})
    if runtime_record is not None and registry is not None:
        registry.register(runtime_record)
    elif registry is not None:
        runtime_record = registry.resolve(
            workflow_id=payload.workflow_id,
            strategy_id=payload.strategy_id,
            spec_hash=payload.spec_hash,
        )
    if runtime_record is not None:
        context = payload.to_context(fallback_position=fallback_position)
        legacy_events = await service.preview_order_events(context)
        positions_by_symbol = await service.resolve_open_positions_by_symbol()
        account_equity = await _resolve_order_account_equity(payload, request)
        if no_overnight_rules(runtime_record):
            await service.refresh_session_calendar(runtime_record, payload.symbol, datetime.now(timezone.utc))
            notify = getattr(service, 'request_session_review', None)
            if callable(notify):
                notify()
        decision = evaluate_order_v2(
            record=runtime_record,
            symbol=payload.symbol,
            side=payload.side,
            quantity=payload.quantity,
            decision_trace_id=payload.decision_trace_id,
            entry_price=payload.entry_price,
            stop_price=payload.stop_price,
            risk_distance=payload.risk_distance,
            reference_levels=payload.reference_levels,
            metadata=payload.metadata,
            atr=payload.atr,
            account_equity=account_equity,
            positions_by_symbol=positions_by_symbol,
            legacy_events=legacy_events,
            timestamp=payload.timestamp,
            last_realized_loss_at=payload.last_realized_loss_at,
            no_overnight_timestamp=datetime.now(timezone.utc),
        )
    else:
        decision = await service.evaluate_order(
            payload.to_context(fallback_position=fallback_position)
        )
    return OrderEvaluationResponse.from_decision(decision)


@router.post("/spec-runtime/register", summary="Register Strategy Spec Risk/EE runtime")
async def register_spec_runtime(payload: dict[str, object], request: Request) -> dict[str, object]:
    registry = _get_spec_registry(request)
    if registry is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Spec runtime registry unavailable")
    record = build_spec_runtime_record(payload)
    if not record.workflow_id or not record.strategy_id or not record.spec_hash:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="workflowId, strategyId and specHash are required")
    registry.register(record)
    notify = getattr(getattr(request.app.state, 'risk_service', None), 'request_session_review', None)
    if callable(notify):
        notify()
    return {
        "registered": True,
        "workflowId": record.workflow_id,
        "strategyId": record.strategy_id,
        "specHash": record.spec_hash,
        "status": record.status,
    }


@router.post("/spec-runtime/reload", summary="Reload effective Strategy Spec Risk/EE runtime")
async def reload_spec_runtime(payload: dict[str, object], request: Request) -> dict[str, object]:
    """Refresh Risk's in-memory projection after a running deployment changes."""

    service = _get_service(request)
    raw_symbols = payload.get("symbols")
    if isinstance(raw_symbols, str):
        raw_symbols = [raw_symbols]
    if not isinstance(raw_symbols, list) or not all(isinstance(item, str) for item in raw_symbols):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="symbols must be a non-empty string list")
    try:
        refreshed = await service.reload_spec_runtime_for_symbols(raw_symbols)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="strategy_spec_runtime_reload_failed",
        ) from exc
    return {"reloaded": True, "symbols": list(refreshed), "recordsPresent": refreshed}


@router.post("/spec-runtime/unregister", summary="Unregister Strategy Spec Risk/EE runtime")
async def unregister_spec_runtime(payload: dict[str, object], request: Request) -> dict[str, object]:
    registry = _get_spec_registry(request)
    if registry is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Spec runtime registry unavailable")
    workflow_id = str(payload.get("workflowId") or "").strip()
    strategy_id = str(payload.get("strategyId") or "").strip()
    spec_hash = str(payload.get("specHash") or "").strip()
    if 'deploymentId' in payload:
        deployment_id = payload['deploymentId']
        if not workflow_id or not strategy_id or type(deployment_id) is not int or deployment_id <= 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Positive deploymentId, workflowId and strategyId are required")
        removed_count = registry.unregister_deployment(
            deployment_id=str(deployment_id), workflow_id=workflow_id, strategy_id=strategy_id)
        if removed_count:
            notify = getattr(getattr(request.app.state, 'risk_service', None), 'request_session_review', None)
            if callable(notify):
                notify()
        return {"unregistered": bool(removed_count), "deploymentId": deployment_id,
            "workflowId": workflow_id, "strategyId": strategy_id}
    if not workflow_id or not strategy_id or not spec_hash:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="workflowId, strategyId and specHash are required")
    removed = registry.unregister(
        workflow_id=workflow_id,
        strategy_id=strategy_id,
        spec_hash=spec_hash,
    )
    if removed is not None:
        notify = getattr(getattr(request.app.state, 'risk_service', None), 'request_session_review', None)
        if callable(notify):
            notify()
    return {"unregistered": removed is not None, "workflowId": workflow_id, "strategyId": strategy_id, "specHash": spec_hash}


@router.post("/evaluate/exit-v2", summary="Evaluate a Strategy Spec Exit Engine decision")
async def evaluate_exit_engine_v2(payload: dict[str, object], request: Request) -> dict[str, object]:
    registry = _get_spec_registry(request)
    if registry is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Spec runtime registry unavailable")
    record = registry.resolve(
        workflow_id=str(payload.get("workflowId") or "").strip() or None,
        strategy_id=str(payload.get("strategyId") or "").strip() or None,
        spec_hash=str(payload.get("specHash") or "").strip() or None,
    )
    if record is None:
        if isinstance(payload.get("exitEngineSpec"), dict):
            record = build_spec_runtime_record(payload)
        else:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Spec runtime is not registered")
    holding_bars, holding_seconds = _exit_payload_holding_metrics(payload=payload, record=record)
    position_opened_at = _parse_exit_payload_datetime(
        payload.get("positionOpenedAt") or payload.get("position_opened_at")
    )
    try:
        return evaluate_exit_v2(
            record=record,
            symbol=str(payload["symbol"]),
            quantity=float(payload["quantity"]),
            avg_cost=float(payload["avgCost"]),
            market_price=float(payload["marketPrice"]),
            market_open=float(payload["marketOpen"]) if payload.get("marketOpen") is not None else None,
            market_high=float(payload["marketHigh"]) if payload.get("marketHigh") is not None else None,
            market_low=float(payload["marketLow"]) if payload.get("marketLow") is not None else None,
            market_volume=float(payload["marketVolume"]) if payload.get("marketVolume") is not None else None,
            market_average_volume=float(payload["marketAverageVolume"]) if payload.get("marketAverageVolume") is not None else None,
            market_timestamp=str(payload["marketTimestamp"]) if payload.get("marketTimestamp") is not None else None,
            market_timeframe=str(payload["marketTimeframe"]) if payload.get("marketTimeframe") is not None else None,
            is_bar_close=payload.get("isBarClose") is True,
            atr=float(payload["atr"]) if payload.get("atr") is not None else None,
            side=str(payload.get("side") or "") or None,
            decision_trace_id=str(payload.get("decisionTraceId") or "") or None,
            state_store=getattr(request.app.state, "spec_ee_state_store", None),
            holding_bars=holding_bars,
            holding_seconds=holding_seconds,
            position_opened_at=position_opened_at,
            signal_action=str(payload.get("signalAction") or payload.get("signal_action") or "") or None,
            signal_side=str(payload.get("signalSide") or payload.get("signal_side") or "") or None,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/pre-entry/evaluate",
    response_model=PreEntryEvaluationResponse,
    summary="Evaluate a signal against pre-entry trend guardrails",
)
async def evaluate_pre_entry(
    payload: PreEntryEvaluationPayload,
    request: Request,
) -> PreEntryEvaluationResponse:
    _get_service(request)
    signal = {
        "symbol": payload.symbol,
        "side": payload.side,
        "intendedQty": payload.intended_qty,
        "entryStyle": payload.entry_style,
        "timestamp": payload.timestamp,
    }
    if isinstance(payload.signal_context, dict):
        signal = {**signal, **payload.signal_context}
    result = evaluate_pre_entry_trend_risk(
        decision=payload.decision,
        signal=signal,
        features=payload.features,
        trend_features=payload.trend_features,
        market=payload.market,
        execution=payload.execution,
        context=payload.context or payload.account,
        config=payload.config,
    )
    return PreEntryEvaluationResponse(
        signalId=payload.signal_id,
        strategyId=payload.strategy_id,
        symbol=payload.symbol,
        decision=result.decision,
        direction=result.direction,
        score=result.score,
        confidence=result.confidence,
        effectiveQty=result.effective_qty,
        actions=result.actions,
        reasons=result.reasons,
        diagnostics=result.diagnostics,
        scores=result.scores,
        ruleResults=result.rule_results,
    )


@router.post(
    "/evaluate/position",
    summary="Evaluate an open position and return triggered events",
)
async def evaluate_position(
    payload: PositionEvaluationPayload, request: Request
) -> PositionEvaluationResponse:
    service = _get_service(request)
    fallback_price = None
    fallback_unrealized = None
    resolved_price = await service.resolve_market_price(payload.symbol)
    if payload.market_price is None:
        fallback_price = resolved_price
    if payload.unrealized_pnl is None and resolved_price is not None:
        fallback_unrealized = compute_unrealized_pnl(
            payload.quantity,
            payload.avg_cost,
            resolved_price,
            symbol=payload.symbol,
        )
    events = await service.evaluate_position(
        payload.to_context(
            fallback_price=fallback_price,
            fallback_unrealized=fallback_unrealized,
        )
    )
    return PositionEvaluationResponse.from_events(events)




@router.post("/evaluate/strategy-signals", summary="Evaluate non-ML workflow signals in the owning position EE")
async def evaluate_strategy_signals(payload: dict[str, object], request: Request) -> dict[str, object]:
    service = _get_service(request)
    try:
        return await service.evaluate_strategy_signals(payload)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
