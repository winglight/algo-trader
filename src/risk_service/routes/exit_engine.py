"""Exit Engine observability and settings endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
import logging
import json
from dataclasses import replace
from datetime import datetime, timezone
from math import isfinite
from typing import Mapping

from ati_shared_sdk.common.market_data.aggregation import normalize_interval_token
from ati_shared_sdk.common.pricing_defaults import resolve_min_price_increment
from ati_shared_sdk.common.risk.models import PositionLimit, RiskRule
from ati_shared_sdk.common.risk_api import CopilotTrailUpdate, PositionTrailUpdate
from src.position_exit_level_contract import PositionExitLevelUpdate
from src.risk_service.exit_templates import BUILTIN_EXIT_TEMPLATES
from src.risk_service.service import RiskRuleConflictError
from src.risk_service.schemas import (
    ExitEngineSummaryResponse,
    ExitIntentPayload,
    ExitIntentRecord,
    ExitTemplatePayload,
    ExitTemplateRecord,
    ExitSettingsPayload,
)

__all__ = ["router"]

router = APIRouter(prefix="/risk/exit", tags=["exit_engine"])
LOGGER = logging.getLogger(__name__)
_REVERSE_SIGNAL_POLICIES = {"ignore", "reduce_only", "close_only", "reduce_then_close"}


@router.put("/position-level")
async def update_position_exit_level(
    request: Request, payload: PositionExitLevelUpdate, broker_account_id: str,
) -> dict[str, object]:
    from src.risk_service.position_protection import editable_position, is_copilot_protection

    service = _get_service(request)
    try:
        manual_net = getattr(payload, "position_scope", None) == "manual_net"
        selector = {"expected_position_quantity": payload.expected_position_quantity} if manual_net else {}
        record, context, sec_type = await editable_position(
            service, symbol=payload.symbol.strip().upper(), contract_id=payload.contract_id,
            position_id=payload.position_id, broker_account_id=broker_account_id, **selector,
        )
        market = context.market_price
        direction = 1 if context.quantity > 0 else -1
        step = resolve_min_price_increment(context.symbol, sec_type)
        if (levels := getattr(payload, "levels", None)) is not None:
            edits = {field: round(round(value / step) * step, 10) if step else value
                     for field, value in levels.items()}
            if any(value <= 0 for value in edits.values()) or (
                "sl" in edits and (edits["sl"] - market) * direction >= 0
            ):
                raise ValueError("exit_level_on_wrong_side_of_market")
            if "sl" in edits and "tp" in edits and (edits["tp"] - edits["sl"]) * direction <= 0:
                raise ValueError("exit_levels_out_of_order")
            protection = service._position_protection
            if is_copilot_protection(record):
                saved = await protection.edit_trailing_level(record, context, None, None, levels=edits)
            else:
                saved = await protection.edit_manual_level(context, None, None, levels=edits)
            if "tp" in saved and (market - saved["tp"]) * direction >= 0:
                events = await service.evaluate_position(context, defer_order_io=True, _spec_prepared=True)
            else:
                events = ()
            if not events and "sl" in saved:
                protection.schedule(record, context, saved["sl"])
            await service.publish_exit_summary_snapshot(evaluate_positions=False, force=True)
            return {"position_id": context.position_lifecycle_id, "levels": saved}
        price = round(round(payload.price / step) * step, 10) if step else payload.price
        signed_gap = (price - market) * direction
        if price <= 0 or (payload.field == "sl" and signed_gap >= 0) or (payload.field == "tp" and signed_gap <= 0):
            raise ValueError("exit_level_on_wrong_side_of_market")
        if is_copilot_protection(record):
            price = await service._position_protection.edit_trailing_level(record, context, payload.field, price)
        else:
            await service._position_protection.edit_manual_level(context, payload.field, price)
        _, mode = await service._position_protection.routing(context)
        if payload.field == "sl":
            service._position_protection.schedule(record, context, price)
        await service.publish_exit_summary_snapshot(evaluate_positions=False, force=True)
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    return {"position_id": context.position_lifecycle_id if manual_net else payload.position_id,
            "field": payload.field, "desired_price": price, "stop_loss_execution": mode,
            "confirmed_stop_price": service._position_protection.confirmed(context),
            **({"position_scope": "manual_net"} if manual_net else {})}


@router.put("/copilot-trail")
async def update_copilot_trail(request: Request, payload: CopilotTrailUpdate,
                               broker_account_id: str) -> dict[str, object]:
    from src.risk_service.position_protection import editable_position

    service = _get_service(request)
    try:
        record, context, _ = await editable_position(
            service, symbol=payload.symbol.strip().upper(), contract_id=payload.contract_id,
            position_id=payload.position_id, broker_account_id=broker_account_id,
        )
        selected = await service._position_protection.change_copilot_trail(
            record, context, owner_id="copilot-plan:" + payload.operation_id,
            enabled=payload.enabled, expected_revision=payload.expected_revision,
        )
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    await service.publish_exit_summary_snapshot(evaluate_positions=False, force=True)
    return {"position_id": payload.position_id, "enabled": selected.enabled, "revision": selected.revision,
            "stop_loss_price": selected.levels.stop, "take_profit_price": selected.levels.target}


@router.put("/manual-trail")
async def update_manual_position_trail(request: Request, payload: PositionTrailUpdate,
                                       broker_account_id: str) -> dict[str, object]:
    from src.risk_service.position_protection import MANUAL_RECORD, editable_position

    service = _get_service(request)
    try:
        record, context, _ = await editable_position(
            service, symbol=payload.symbol.strip().upper(), contract_id=payload.contract_id,
            position_id=payload.position_id, broker_account_id=broker_account_id,
        )
        if record is not MANUAL_RECORD:
            raise ValueError("position_protection_edit_not_allowed")
        selected = await service._position_protection.change_manual_trail(
            context, enabled=payload.enabled, expected_revision=payload.expected_revision,
        )
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    await service.publish_exit_summary_snapshot(evaluate_positions=False, force=True)
    return {"position_id": payload.position_id, "enabled": selected.enabled, "revision": selected.revision,
            "stop_loss_price": selected.levels.stop, "take_profit_price": selected.levels.target}


def _extract_exit_settings_from_notes(notes: str | None) -> dict[str, object]:
    if not isinstance(notes, str) or not notes.strip():
        return {}
    text = notes.strip()
    if not text.startswith("exit_config:"):
        return {}
    raw = text.split(":", 1)[1].strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if isinstance(payload, dict):
        return payload
    return {}


def _build_notes_from_config(
    config: Mapping[str, object],
    *,
    user_notes: str | None,
) -> str | None:
    normalized = {key: value for key, value in config.items() if value is not None}
    note_text = user_notes.strip() if isinstance(user_notes, str) else ""
    if not normalized:
        return note_text or None
    normalized["user_notes"] = note_text or None
    return f"exit_config: {json.dumps(normalized, ensure_ascii=True)}"


def _resolve_exit_settings_payload(
    payload: ExitSettingsPayload,
    *,
    template_config: Mapping[str, object],
) -> dict[str, object]:
    raw_stop_loss_mode = payload.stop_loss_mode
    raw_take_profit_mode = payload.take_profit_mode
    effective_stop_loss_mode = (
        template_config.get("stop_loss_mode")
        if raw_stop_loss_mode in (None, "inherit")
        else raw_stop_loss_mode
    )
    effective_take_profit_mode = (
        template_config.get("take_profit_mode")
        if raw_take_profit_mode in (None, "inherit")
        else raw_take_profit_mode
    )
    stop_loss_price = (
        template_config.get("stop_loss_price")
        if raw_stop_loss_mode in (None, "inherit")
        else payload.stop_loss_price
    )
    take_profit_price = (
        template_config.get("take_profit_price")
        if raw_take_profit_mode in (None, "inherit")
        else payload.take_profit_price
    )
    stop_loss_offset = (
        template_config.get("stop_loss_offset")
        if raw_stop_loss_mode in (None, "inherit")
        else payload.stop_loss_offset
    )
    take_profit_offset = (
        template_config.get("take_profit_offset")
        if raw_take_profit_mode in (None, "inherit")
        else payload.take_profit_offset
    )
    resolved: dict[str, object] = {
        "template_id": payload.template_id,
        "exit_mode": payload.exit_mode if payload.exit_mode is not None else template_config.get("exit_mode"),
        "atr_timeframe": payload.atr_timeframe if payload.atr_timeframe is not None else template_config.get("atr_timeframe"),
        "stop_loss_mode": effective_stop_loss_mode,
        "take_profit_mode": effective_take_profit_mode,
        "stop_loss_price": stop_loss_price,
        "take_profit_price": take_profit_price,
        "stop_loss_offset": stop_loss_offset,
        "take_profit_offset": take_profit_offset,
        "trailing_enabled": payload.trailing_enabled if payload.trailing_enabled is not None else template_config.get("trailing_enabled"),
        "trailing_offset": payload.trailing_offset if payload.trailing_offset is not None else template_config.get("trailing_offset"),
        "break_even_enabled": payload.break_even_enabled if payload.break_even_enabled is not None else template_config.get("break_even_enabled"),
        "break_even_trigger_r": payload.break_even_trigger_r if payload.break_even_trigger_r is not None else template_config.get("break_even_trigger_r"),
        "partial_take_profits": payload.partial_take_profits if payload.partial_take_profits is not None else template_config.get("partial_take_profits"),
        "exit_cooldown_seconds": payload.exit_cooldown_seconds
        if payload.exit_cooldown_seconds is not None
        else template_config.get("exit_cooldown_seconds"),
        "strategy_signal_exit_enabled": payload.strategy_signal_exit_enabled
        if payload.strategy_signal_exit_enabled is not None
        else template_config.get("strategy_signal_exit_enabled"),
        "dom_signal_exit_enabled": payload.dom_signal_exit_enabled
        if payload.dom_signal_exit_enabled is not None
        else template_config.get("dom_signal_exit_enabled"),
        "candle_signal_exit_enabled": payload.candle_signal_exit_enabled
        if payload.candle_signal_exit_enabled is not None
        else template_config.get("candle_signal_exit_enabled"),
        "reverse_signal_policy": payload.reverse_signal_policy
        if payload.reverse_signal_policy is not None
        else template_config.get("reverse_signal_policy"),
        "reverse_signal_min_hold_seconds": payload.reverse_signal_min_hold_seconds
        if payload.reverse_signal_min_hold_seconds is not None
        else template_config.get("reverse_signal_min_hold_seconds"),
        "reverse_signal_cooldown_seconds": payload.reverse_signal_cooldown_seconds
        if payload.reverse_signal_cooldown_seconds is not None
        else template_config.get("reverse_signal_cooldown_seconds"),
        "reverse_signal_confirm_ticks": payload.reverse_signal_confirm_ticks
        if payload.reverse_signal_confirm_ticks is not None
        else template_config.get("reverse_signal_confirm_ticks"),
        "reverse_signal_max_triggers_per_window": payload.reverse_signal_max_triggers_per_window
        if payload.reverse_signal_max_triggers_per_window is not None
        else template_config.get("reverse_signal_max_triggers_per_window"),
        "reverse_signal_window_seconds": payload.reverse_signal_window_seconds
        if payload.reverse_signal_window_seconds is not None
        else template_config.get("reverse_signal_window_seconds"),
        "reverse_signal_min_favorable_pnl": payload.reverse_signal_min_favorable_pnl
        if payload.reverse_signal_min_favorable_pnl is not None
        else template_config.get("reverse_signal_min_favorable_pnl"),
    }
    return resolved


def _require_numeric(value: object | None, label: str) -> None:
    if value is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{label} 不能为空",
        )


def _validate_partial_take_profits(value: object | None) -> None:
    if not isinstance(value, list) or not value:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="分批止盈配置不能为空",
        )
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"分批止盈第 {index + 1} 项格式错误",
            )
        if item.get("r") is None or item.get("fraction") is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"分批止盈第 {index + 1} 项缺少 r 或 fraction",
            )


def _validate_exit_rule_payload(
    payload: ExitSettingsPayload,
    *,
    template_config: dict[str, object],
) -> dict[str, object]:
    template_id = (payload.template_id or "").strip()
    if not template_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="请先选择退出模板后再保存资产应用",
        )
    resolved = _resolve_exit_settings_payload(payload, template_config=template_config)
    stop_loss_mode = resolved.get("stop_loss_mode")
    take_profit_mode = resolved.get("take_profit_mode")
    stop_loss_price = resolved.get("stop_loss_price")
    stop_loss_offset = resolved.get("stop_loss_offset")
    take_profit_price = resolved.get("take_profit_price")
    take_profit_offset = resolved.get("take_profit_offset")
    atr_timeframe = resolved.get("atr_timeframe")
    partial_take_profits = resolved.get("partial_take_profits")
    trailing_enabled = resolved.get("trailing_enabled")
    trailing_offset = resolved.get("trailing_offset")
    break_even_enabled = resolved.get("break_even_enabled")
    break_even_trigger_r = resolved.get("break_even_trigger_r")

    if stop_loss_mode == "fixed_price":
        _require_numeric(stop_loss_price, "SL 固定价格")
    elif stop_loss_mode in {"offset", "atr"}:
        _require_numeric(stop_loss_offset, "SL 偏移/ATR倍数")
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="SL 模式未配置或不合法",
        )

    if take_profit_mode == "fixed_price":
        _require_numeric(take_profit_price, "TP 固定价格")
    elif take_profit_mode in {"offset", "atr", "rr"}:
        _require_numeric(take_profit_offset, "TP 偏移/RR/ATR倍数")
    elif take_profit_mode == "partial":
        _validate_partial_take_profits(partial_take_profits)
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="TP 模式未配置或不合法",
        )

    exit_mode = str(resolved.get("exit_mode") or "").strip().lower()
    if trailing_enabled and exit_mode not in {"trail_atr", "trailing_atr"}:
        _require_numeric(trailing_offset, "Trailing Offset")
    if break_even_enabled:
        _require_numeric(break_even_trigger_r, "保本触发 R")
    uses_atr = any(
        str(value).strip().lower() in {"atr", "trail_atr", "trailing_atr"}
        for value in (resolved.get("exit_mode"), stop_loss_mode, take_profit_mode)
        if value is not None
    )
    if uses_atr:
        normalized_atr_timeframe = normalize_interval_token(str(atr_timeframe or "5m"))
        if not normalized_atr_timeframe:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="ATR 周期不合法",
            )
        resolved["atr_timeframe"] = normalized_atr_timeframe
    else:
        resolved["atr_timeframe"] = None
    exit_cooldown = resolved.get("exit_cooldown_seconds")
    if exit_cooldown is not None:
        try:
            numeric = float(exit_cooldown)
        except (TypeError, ValueError):
            numeric = -1.0
        if numeric < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="退出冷却秒数必须 >= 0",
            )

    strategy_signal_exit_enabled = resolved.get("strategy_signal_exit_enabled")
    if strategy_signal_exit_enabled is not None and not isinstance(strategy_signal_exit_enabled, bool):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="策略信号退出开关必须是布尔值",
        )
    dom_signal_exit_enabled = resolved.get("dom_signal_exit_enabled")
    if dom_signal_exit_enabled is not None and not isinstance(dom_signal_exit_enabled, bool):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="DOM 策略信号退出开关必须是布尔值",
        )
    candle_signal_exit_enabled = resolved.get("candle_signal_exit_enabled")
    if candle_signal_exit_enabled is not None and not isinstance(candle_signal_exit_enabled, bool):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Candle 策略信号退出开关必须是布尔值",
        )
    policy = resolved.get("reverse_signal_policy")
    if policy is not None:
        policy_token = str(policy).strip().lower()
        if policy_token and policy_token not in _REVERSE_SIGNAL_POLICIES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"反向信号策略不合法，支持值：{', '.join(sorted(_REVERSE_SIGNAL_POLICIES))}",
            )
    min_hold = resolved.get("reverse_signal_min_hold_seconds")
    if min_hold is not None:
        try:
            numeric = float(min_hold)
        except (TypeError, ValueError):
            numeric = -1.0
        if numeric < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="反向信号最小持仓秒数必须 >= 0",
            )
    cooldown = resolved.get("reverse_signal_cooldown_seconds")
    if cooldown is not None:
        try:
            numeric = float(cooldown)
        except (TypeError, ValueError):
            numeric = -1.0
        if numeric < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="反向信号冷却秒数必须 >= 0",
            )
    confirm_ticks = resolved.get("reverse_signal_confirm_ticks")
    if confirm_ticks is not None:
        try:
            numeric = int(confirm_ticks)
        except (TypeError, ValueError):
            numeric = -1
        if numeric < 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="反向信号确认次数必须 >= 1",
            )
    max_triggers = resolved.get("reverse_signal_max_triggers_per_window")
    if max_triggers is not None:
        try:
            numeric = int(max_triggers)
        except (TypeError, ValueError):
            numeric = -1
        if numeric < 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="反向信号窗口触发上限必须 >= 1",
            )
    window_seconds = resolved.get("reverse_signal_window_seconds")
    if window_seconds is not None:
        try:
            numeric = float(window_seconds)
        except (TypeError, ValueError):
            numeric = -1.0
        if numeric <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="反向信号窗口秒数必须 > 0",
            )
    min_favorable_pnl = resolved.get("reverse_signal_min_favorable_pnl")
    if min_favorable_pnl is not None:
        try:
            numeric = float(min_favorable_pnl)
        except (TypeError, ValueError):
            numeric = -1.0
        if numeric < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="反向信号最小正收益阈值必须 >= 0",
            )
    if payload.max_time_span is not None:
        if int(payload.max_time_span) < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="最大浮亏保持时间(分钟)必须 >= 0",
            )
    if payload.loss_limit is not None and payload.loss_limit.max_unrealized is not None:
        if float(payload.loss_limit.max_unrealized) < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="最大浮亏金额必须 >= 0",
            )
    if stop_loss_mode == "fixed_price":
        resolved["stop_loss_offset"] = None
    else:
        resolved["stop_loss_price"] = None
    if take_profit_mode == "fixed_price":
        resolved["take_profit_offset"] = None
        resolved["partial_take_profits"] = None
    elif take_profit_mode == "partial":
        resolved["take_profit_price"] = None
        resolved["take_profit_offset"] = None
    else:
        resolved["take_profit_price"] = None
    return resolved


def _normalize_position_limit_payload(
    payload: object | None,
) -> PositionLimit | None:
    if payload is None:
        return None
    if isinstance(payload, PositionLimit):
        return payload
    if hasattr(payload, "to_domain") and callable(getattr(payload, "to_domain")):
        try:
            candidate = payload.to_domain()
        except Exception:
            candidate = None
        if isinstance(candidate, PositionLimit):
            return candidate
    if isinstance(payload, Mapping):
        try:
            max_net = payload.get("max_net")
            max_long = payload.get("max_long")
            max_short = payload.get("max_short")
        except Exception:
            return None

        def _to_float(value: object | None) -> float | None:
            if value is None or value == "":
                return None
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                return None
            if numeric < 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="仓位限制必须 >= 0",
                )
            return numeric

        return PositionLimit(
            max_net=_to_float(max_net),
            max_long=_to_float(max_long),
            max_short=_to_float(max_short),
        )
    return None


def _position_limit_to_payload(limit: PositionLimit | None) -> dict[str, float | None] | None:
    if limit is None:
        return None
    return {
        "max_net": limit.max_net,
        "max_long": limit.max_long,
        "max_short": limit.max_short,
    }


def _template_notes(payload: ExitTemplatePayload) -> str:
    record = {
        "template_name": payload.name,
        "template_description": payload.description,
        "exit_mode": payload.exit_mode,
        "atr_timeframe": normalize_interval_token(str(payload.atr_timeframe or "5m")) or "5m",
        "stop_loss_mode": payload.stop_loss_mode,
        "take_profit_mode": payload.take_profit_mode,
        "stop_loss_offset": payload.stop_loss_offset,
        "take_profit_offset": payload.take_profit_offset,
        "stop_loss_price": payload.stop_loss_price,
        "take_profit_price": payload.take_profit_price,
        "trailing_enabled": payload.trailing_enabled,
        "trailing_offset": payload.trailing_offset,
        "break_even_enabled": payload.break_even_enabled,
        "break_even_trigger_r": payload.break_even_trigger_r,
        "partial_take_profits": payload.partial_take_profits,
    }
    return f"exit_config: {json.dumps(record, ensure_ascii=True)}"


def _extract_template_from_rule(rule: RiskRule) -> ExitTemplateRecord | None:
    if (rule.rule_type or "").strip().lower() != "exit_template":
        return None
    parsed = _extract_exit_settings_from_notes(rule.notes)
    return ExitTemplateRecord(
        id=str(rule.id),
        name=str(parsed.get("template_name") or rule.id),
        description=parsed.get("template_description") if isinstance(parsed.get("template_description"), str) else None,
        enabled=bool(rule.enabled),
        settings=parsed,
    )


def _get_service(request: Request):
    service = getattr(request.app.state, "risk_service", None)
    if service is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Risk service unavailable",
        )
    return service


@router.get(
    "/summary",
    response_model=ExitEngineSummaryResponse,
    summary="Get per-symbol Exit Engine status and metrics",
)
async def summary(
    request: Request,
    symbol: str | None = Query(None, description="Optional symbol filter"),
    limit: int = Query(100, ge=1, le=500),
    include_details: bool = Query(False, alias="include_details"),
) -> ExitEngineSummaryResponse | JSONResponse:
    service = _get_service(request)
    payload = await service.exit_engine_summary(
        symbol=symbol,
        limit=limit,
        include_details=include_details,
    )
    if not include_details:
        return JSONResponse(content=dict(payload))
    return ExitEngineSummaryResponse.model_validate(payload)


@router.get("/page-overview", summary="Get the compact Exit Engine page overview")
async def page_overview(
    request: Request,
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
) -> dict[str, object]:
    service = _get_service(request)
    return dict(await service.exit_page_overview(start=start, end=end))


@router.get("/logs", summary="List Exit Engine logs with server-side pagination")
async def list_logs(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
) -> dict[str, object]:
    service = _get_service(request)
    return dict(
        await service.list_exit_logs_page(
            page=page,
            page_size=page_size,
            start=start,
            end=end,
        )
    )


@router.get("/templates", summary="List exit templates")
async def list_templates(request: Request) -> dict[str, object]:
    service = _get_service(request)
    rules = await service.list_rules()
    items = [
        template
        for template in (
            _extract_template_from_rule(rule)
            for rule in rules
        )
        if template is not None
    ]
    presets = [ExitTemplateRecord(id=key, name=settings["template_name"], settings=settings)
               for key, settings in BUILTIN_EXIT_TEMPLATES.items()]
    return {"items": [*presets, *items]}


@router.post("/templates", summary="Create or update exit template")
async def upsert_template(payload: ExitTemplatePayload, request: Request) -> dict[str, object]:
    service = _get_service(request)
    template_id = (payload.id or "").strip() or f"template:{payload.name.strip().lower().replace(' ', '_')}"
    if template_id in BUILTIN_EXIT_TEMPLATES:
        raise HTTPException(status_code=409, detail="Save a copy to customize a built-in exit template")
    rule = RiskRule(
        id=template_id,
        symbol=None,
        enabled=bool(payload.enabled),
        rule_type="exit_template",
        notes=_template_notes(payload),
        stop_loss_offset=payload.stop_loss_offset,
        take_profit_offset=payload.take_profit_offset,
        stop_loss_price=payload.stop_loss_price,
        take_profit_price=payload.take_profit_price,
    )
    stored = await service.upsert_rule(rule)
    template = _extract_template_from_rule(stored)
    return {"item": template}


@router.delete("/templates/{template_id}", summary="Delete exit template")
async def delete_template(template_id: str, request: Request) -> dict[str, object]:
    service = _get_service(request)
    if template_id in BUILTIN_EXIT_TEMPLATES:
        raise HTTPException(status_code=409, detail="Built-in exit templates cannot be deleted")
    await service.remove_rule(template_id)
    return {"deleted": True, "id": template_id}


@router.get("/intents", summary="List recently received strategy exit intents")
async def list_intents(
    request: Request,
    symbol: str | None = Query(None, description="Optional symbol filter"),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, object]:
    service = _get_service(request)
    items = await service.list_strategy_intents(symbol=symbol, limit=limit)
    return {"items": [ExitIntentRecord.model_validate(item) for item in items]}


@router.post("/intents", summary="Record a strategy exit intent")
async def create_intent(payload: ExitIntentPayload, request: Request) -> ExitIntentRecord:
    service = _get_service(request)
    item = await service.record_strategy_intent(payload.model_dump(mode="json", exclude_none=True))
    return ExitIntentRecord.model_validate(item)


@router.post("/settings", summary="Upsert per-asset Exit Engine settings")
async def upsert_settings(payload: ExitSettingsPayload, request: Request) -> dict[str, object]:
    service = _get_service(request)
    symbol = payload.symbol.strip().upper()
    if (payload.rule_type or "strategy_exit").strip().lower() != "strategy_exit":
        raise HTTPException(status_code=422, detail="Asset application settings require a strategy exit rule")
    template_id = (payload.template_id or "").strip()
    rules = await service.list_rules()
    template_rule = next(
        (
            rule
            for rule in rules
            if rule.id == template_id
            and (rule.rule_type or "").strip().lower() == "exit_template"
        ),
        None,
    )
    template_config = (BUILTIN_EXIT_TEMPLATES.get(template_id) if template_rule is None
                       else _extract_exit_settings_from_notes(template_rule.notes))
    if template_config is None and (template_id or payload.enabled):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"模板 {template_id or '-'} 不存在，请先选择有效模板",
        )
    resolved = (_validate_exit_rule_payload(payload, template_config=template_config)
                if template_config is not None else {})

    existing = None
    if payload.rule_id:
        target_id = payload.rule_id.strip()
        existing = next((rule for rule in rules if rule.id == target_id), None)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Rule {target_id} not found",
            )
        if ((existing.rule_type or "").strip().lower() != "strategy_exit"
                or (existing.symbol or "").strip().upper() != symbol):
            raise HTTPException(status_code=409, detail=f"Rule {target_id} is not an EE application for {symbol}")
    rule_id = (
        existing.id
        if existing is not None
        else f"{symbol}:strategy_exit:{int(datetime.now(timezone.utc).timestamp() * 1000)}"
    )
    notes_config = dict(resolved)
    position_limit = _normalize_position_limit_payload(payload.position_limit)
    if position_limit is not None:
        values = (position_limit.max_net, position_limit.max_long, position_limit.max_short)
        if any(value is not None and (not isfinite(value) or value < 0) for value in values):
            raise HTTPException(status_code=422, detail="Position limits must be finite and nonnegative")
        if all(value is None for value in values):
            position_limit = None
    if not payload.enabled and position_limit is not None:
        notes_config["asset_position_limits_only"] = True
    if payload.stop_loss_mode in (None, "inherit"):
        notes_config["stop_loss_mode"] = "inherit"
    if payload.take_profit_mode in (None, "inherit"):
        notes_config["take_profit_mode"] = "inherit"
    rule = RiskRule(
        id=rule_id,
        db_id=existing.db_id if existing is not None else None,
        symbol=symbol,
        enabled=payload.enabled,
        position_limit=position_limit,
        loss_limit=payload.loss_limit.to_domain() if payload.loss_limit is not None else None,
        max_time_span=payload.max_time_span,
        stop_loss_price=resolved.get("stop_loss_price"),
        take_profit_price=resolved.get("take_profit_price"),
        stop_loss_offset=resolved.get("stop_loss_offset"),
        take_profit_offset=resolved.get("take_profit_offset"),
        rule_type="strategy_exit",
        notes=_build_notes_from_config(notes_config, user_notes=payload.notes),
    )
    try:
        stored = await service.upsert_rule(rule)
    except RiskRuleConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    disabled_rules: list[str] = []
    if stored.enabled:
        for candidate in await service.list_rules():
            if candidate.id == stored.id:
                continue
            if (candidate.rule_type or "").strip().lower() != "strategy_exit":
                continue
            if (candidate.symbol or "").strip().upper() != symbol:
                continue
            if not candidate.enabled:
                continue
            await service.upsert_rule(replace(candidate, enabled=False))
            disabled_rules.append(candidate.id)
    exit_settings = _extract_exit_settings_from_notes(stored.notes)
    if not exit_settings and payload.notes:
        fallback_notes = _build_notes_from_config(resolved, user_notes=payload.notes)
        exit_settings = _extract_exit_settings_from_notes(fallback_notes)
    return {
        "rule": {
            "id": stored.id,
            "symbol": stored.symbol,
            "enabled": stored.enabled,
            "position_limit": _position_limit_to_payload(stored.position_limit),
            "loss_limit": (
                {
                    "max_unrealized": stored.loss_limit.max_unrealized,
                    "max_unrealized_pct": stored.loss_limit.max_unrealized_pct,
                }
                if stored.loss_limit is not None
                else None
            ),
            "max_time_span": stored.max_time_span,
            "stop_loss_price": stored.stop_loss_price,
            "take_profit_price": stored.take_profit_price,
            "stop_loss_offset": stored.stop_loss_offset,
            "take_profit_offset": stored.take_profit_offset,
            "rule_type": stored.rule_type,
            "notes": stored.notes,
            "exit_mode": exit_settings.get("exit_mode"),
            "template_id": exit_settings.get("template_id"),
            "trailing_enabled": exit_settings.get("trailing_enabled"),
            "trailing_offset": exit_settings.get("trailing_offset"),
            "break_even_enabled": exit_settings.get("break_even_enabled"),
            "break_even_trigger_r": exit_settings.get("break_even_trigger_r"),
            "partial_take_profits": exit_settings.get("partial_take_profits"),
            "exit_cooldown_seconds": exit_settings.get("exit_cooldown_seconds"),
            "stop_loss_mode": exit_settings.get("stop_loss_mode"),
            "take_profit_mode": exit_settings.get("take_profit_mode"),
            "strategy_signal_exit_enabled": exit_settings.get("strategy_signal_exit_enabled"),
            "dom_signal_exit_enabled": exit_settings.get("dom_signal_exit_enabled"),
            "candle_signal_exit_enabled": exit_settings.get("candle_signal_exit_enabled"),
            "reverse_signal_policy": exit_settings.get("reverse_signal_policy"),
            "reverse_signal_min_hold_seconds": exit_settings.get("reverse_signal_min_hold_seconds"),
            "reverse_signal_cooldown_seconds": exit_settings.get("reverse_signal_cooldown_seconds"),
            "reverse_signal_confirm_ticks": exit_settings.get("reverse_signal_confirm_ticks"),
            "reverse_signal_max_triggers_per_window": exit_settings.get("reverse_signal_max_triggers_per_window"),
            "reverse_signal_window_seconds": exit_settings.get("reverse_signal_window_seconds"),
            "reverse_signal_min_favorable_pnl": exit_settings.get("reverse_signal_min_favorable_pnl"),
        },
        "disabled_rules": disabled_rules,
    }


@router.post("/rules/{rule_id}/activate", summary="Activate one exit rule for its symbol and disable others")
async def activate_rule(rule_id: str, request: Request) -> dict[str, object]:
    service = _get_service(request)
    target = await service.get_rule(rule_id)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Rule {rule_id} not found",
        )
    if (target.rule_type or "").strip().lower() != "strategy_exit":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Rule {rule_id} is not a strategy_exit rule",
        )
    if _extract_exit_settings_from_notes(target.notes).get("asset_position_limits_only") is True:
        raise HTTPException(status_code=422, detail="Edit the asset application and select a template to enable exits")
    symbol = (target.symbol or "").strip().upper()
    if not symbol:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Rule {rule_id} has no symbol",
        )
    disabled_rules: list[str] = []
    if not target.enabled:
        target = await service.upsert_rule(replace(target, enabled=True))
    for candidate in await service.list_rules():
        if candidate.id == target.id:
            continue
        if (candidate.rule_type or "").strip().lower() != "strategy_exit":
            continue
        if (candidate.symbol or "").strip().upper() != symbol:
            continue
        if not candidate.enabled:
            continue
        await service.upsert_rule(replace(candidate, enabled=False))
        disabled_rules.append(candidate.id)
    return {
        "activated_rule_id": target.id,
        "symbol": symbol,
        "disabled_rules": disabled_rules,
    }
