"""Routes providing backwards-compatible optimiser API endpoints."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
from typing import Iterable, Mapping

from fastapi import APIRouter, HTTPException, Query, Request, status

from ..metadata import describe_dom_storage, list_dom_symbols
from ..models import OptimizerJobRequest, OptimizerParameterSpace
from ..plan_store import (
    DEFAULT_STRATEGY_IDENTIFIER,
    OptimizerPlan,
    OptimizerPlanStore,
)
from ..schemas import (
    OptimizerMetadataResponse,
    OptimizerParameterGroupsResponse,
    OptimizerPlanListResponse,
    OptimizerPlanModel,
    OptimizerPlanPayload,
    OptimizerPlanDataRangeResponse,
    OptimizerPlanReportListResponse,
    OptimizerPlanReportModel,
    OptimizerPlanResponse,
    OptimizerPlanRunResponse,
    OptimizerStrategyCreation,
    OptimizerTaskStopResponse,
    StrategyGenerationResponse,
)
from ..generation import StrategyGenerationError
from .tasks import _get_service

__all__ = ["router", "compat_router"]

router = APIRouter(prefix="/optimize", tags=["optimizer"])
compat_router = APIRouter(prefix="/api", tags=["optimizer"], include_in_schema=False)

_DEFAULT_METADATA = OptimizerMetadataResponse(
    base_metrics=[
        "obi5",
        "ofi",
        "trend_score",
        "cvd",
        "mid_price",
        "bid_volume",
        "ask_volume",
        "delta_volume",
    ],
    feature_metrics=[
        "stacking",
        "pulling",
        "wall",
        "cancel_rate",
        "absorption",
        "sweep",
        "fake_breakout",
        "wall_pull_no_follow",
        "obi_ofi_reversal",
        "spread",
        "pressure_ratio",
        "order_imbalance",
        "sweep_rate",
        "depth_score",
    ],
    algorithms=["grid", "bayesian", "random"],
    defaults={"algorithm": "grid", "iterations": 250, "frequency_minutes": 1440},
)


def _get_plan_store(request: Request) -> OptimizerPlanStore:
    store = getattr(request.app.state, "optimizer_plan_store", None)
    if store is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Optimizer plan store unavailable",
        )
    return store


def _resolve_dom_root(request: Request) -> Path:
    settings = getattr(request.app.state, "settings", None)
    if settings is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service settings unavailable")
    root_base = os.getenv("OPTIMIZER_MARKET_DATA_ROOT", settings.market_data_root)
    dom_subdir = os.getenv("OPTIMIZER_MARKET_DATA_DOM_SUBDIR", settings.market_data_dom_subdirectory)
    root = Path(root_base)
    if not root.is_absolute():
        root = Path.cwd() / root
    dom_root = root / dom_subdir
    return dom_root


_ISO_DATE_PATTERN = re.compile(r"20\d{2}-[01]\d-[0-3]\d")
_COMPACT_DATE_PATTERN = re.compile(r"20\d{6}")


def _parse_date_token(token: str) -> datetime | None:
    text = token.strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text[: len(fmt)], fmt)
        except ValueError:
            continue
    digits = re.sub(r"[^0-9]", "", text)
    if len(digits) >= 8:
        try:
            return datetime.strptime(digits[:8], "%Y%m%d")
        except ValueError:
            return None
    return None


def _extract_dates_from_name(name: str) -> set[datetime]:
    results: set[datetime] = set()
    text = name.strip()
    if not text:
        return results
    if "=" in text:
        _, value = text.split("=", 1)
        parsed = _parse_date_token(value)
        if parsed is not None:
            results.add(parsed)
        text = value
    for token in _ISO_DATE_PATTERN.findall(text):
        parsed = _parse_date_token(token)
        if parsed is not None:
            results.add(parsed)
    digits_only = re.sub(r"[^0-9]", "", text)
    for token in _COMPACT_DATE_PATTERN.findall(digits_only):
        parsed = _parse_date_token(token)
        if parsed is not None:
            results.add(parsed)
    return results


def _iter_symbol_directories(dom_root: Path) -> Iterable[Path]:
    if not dom_root.exists():
        return []
    return [entry for entry in dom_root.iterdir() if entry.is_dir()]


def _match_symbol_directory(symbol: str, entry: Path) -> bool:
    name = entry.name.strip()
    if not name:
        return False
    candidate = name
    if "=" in name:
        prefix, value = name.split("=", 1)
        if prefix.strip().lower() != "symbol":
            return False
        candidate = value
    return candidate.strip().upper() == symbol


def _find_symbol_directory(dom_root: Path, symbol: str) -> Path | None:
    normalised = symbol.strip().upper()
    if not normalised:
        return None
    direct_candidates = [
        dom_root / normalised,
        dom_root / f"symbol={normalised}",
    ]
    for candidate in direct_candidates:
        if candidate.exists() and candidate.is_dir():
            return candidate
    for entry in _iter_symbol_directories(dom_root):
        if _match_symbol_directory(normalised, entry):
            return entry
    return None


def _collect_date_bounds(symbol_dir: Path) -> tuple[datetime | None, datetime | None]:
    dates: set[datetime] = set()
    for path in symbol_dir.rglob("*"):
        if path.is_dir():
            dates.update(_extract_dates_from_name(path.name))
        elif path.is_file():
            dates.update(_extract_dates_from_name(path.stem))
    if not dates:
        return None, None
    ordered = sorted(dates)
    return ordered[0], ordered[-1]


@router.get("/metadata", response_model=OptimizerMetadataResponse)
async def get_optimizer_metadata() -> OptimizerMetadataResponse:
    """Return available metrics and optimisation defaults for the UI."""

    return _DEFAULT_METADATA


@router.get("/dom/coverage")
async def get_dom_coverage(symbol: str = Query(...), limit: int = Query(5, ge=0, le=100)) -> dict[str, object]:
    """Summarise DOM snapshot coverage for ``symbol``."""

    if not symbol:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="symbol is required")
    try:
        effective_limit = None if limit == 0 else limit
        summary = describe_dom_storage(symbol, limit=effective_limit)
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return summary


@router.get("/dom/coverage/batch")
async def get_dom_coverage_batch(
    symbols: list[str] | None = Query(None),
    limit: int = Query(5, ge=0, le=100),
) -> dict[str, object]:
    """Return coverage summaries for multiple DOM symbols."""

    normalised: list[str] = []
    if symbols:
        seen: set[str] = set()
        for candidate in symbols:
            text = candidate.strip().upper()
            if not text or text in seen:
                continue
            seen.add(text)
            normalised.append(text)
    else:
        normalised = [symbol.strip().upper() for symbol in list_dom_symbols() if symbol.strip()]

    effective_limit = None if limit == 0 else limit
    summaries: list[dict[str, object]] = []
    errors: dict[str, str] = {}

    for symbol in normalised:
        try:
            summary = describe_dom_storage(symbol, limit=effective_limit)
        except RuntimeError as exc:
            errors[symbol] = str(exc)
            continue
        payload = dict(summary)
        payload["symbol"] = symbol
        summaries.append(payload)

    return {"items": summaries, "symbols": normalised, "errors": errors}


@router.get("/dom/symbols")
async def list_dom_symbol_directory() -> dict[str, object]:
    """Expose the list of symbols that have DOM snapshots on disk."""

    return {"symbols": list_dom_symbols()}


@router.get("/parameter-groups", response_model=OptimizerParameterGroupsResponse)
async def list_parameter_groups() -> OptimizerParameterGroupsResponse:
    """Return optimisation comparison groups."""

    return OptimizerParameterGroupsResponse(groups=[])


@router.get("/plans/data-range", response_model=OptimizerPlanDataRangeResponse)
async def get_plan_data_range(request: Request, symbol: str = Query(...)) -> OptimizerPlanDataRangeResponse:
    """Return available DOM data range for ``symbol``."""

    if not symbol or not symbol.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="symbol is required")
    dom_root = _resolve_dom_root(request)
    if not dom_root.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="DOM dataset not found")

    symbol_dir = _find_symbol_directory(dom_root, symbol)
    if symbol_dir is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="symbol not found")

    has_files = any(path.is_file() for path in symbol_dir.rglob("*"))
    if not has_files:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="symbol not found")

    start_dt, end_dt = _collect_date_bounds(symbol_dir)
    if start_dt is None or end_dt is None:
        try:
            summary = describe_dom_storage(symbol)
        except RuntimeError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        start_iso = summary.get("earliest_iso") if isinstance(summary, dict) else None
        end_iso = summary.get("latest_iso") if isinstance(summary, dict) else None
        if isinstance(start_iso, str):
            try:
                start_dt = datetime.fromisoformat(start_iso)
            except ValueError:
                start_dt = None
        if isinstance(end_iso, str):
            try:
                end_dt = datetime.fromisoformat(end_iso)
            except ValueError:
                end_dt = None

    return OptimizerPlanDataRangeResponse(
        start_date=start_dt.date().isoformat() if start_dt is not None else None,
        end_date=end_dt.date().isoformat() if end_dt is not None else None,
    )


@router.get("/plans", response_model=OptimizerPlanListResponse)
async def list_plans(request: Request) -> OptimizerPlanListResponse:
    store = _get_plan_store(request)
    plans = [OptimizerPlanModel.from_domain(plan) for plan in await store.list_plans()]
    return OptimizerPlanListResponse(plans=plans)


@router.post("/plans", response_model=OptimizerPlanResponse, status_code=status.HTTP_201_CREATED)
async def create_plan(payload: OptimizerPlanPayload, request: Request) -> OptimizerPlanResponse:
    store = _get_plan_store(request)
    plan = await store.create_plan(payload.as_dict())
    return OptimizerPlanResponse(plan=OptimizerPlanModel.from_domain(plan))


@router.patch("/plans/{plan_id}", response_model=OptimizerPlanResponse)
async def update_plan(plan_id: str, payload: OptimizerPlanPayload, request: Request) -> OptimizerPlanResponse:
    store = _get_plan_store(request)
    try:
        plan = await store.update_plan(plan_id, payload.as_dict())
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return OptimizerPlanResponse(plan=OptimizerPlanModel.from_domain(plan))


@router.delete("/plans/{plan_id}")
async def delete_plan(plan_id: str, request: Request) -> dict[str, bool]:
    store = _get_plan_store(request)
    if not await store.delete_plan(plan_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="plan not found")
    return {"deleted": True}


@router.post("/plans/{plan_id}/start", response_model=OptimizerPlanResponse)
async def start_plan(plan_id: str, request: Request) -> OptimizerPlanResponse:
    store = _get_plan_store(request)
    try:
        plan = await store.set_active(plan_id, active=True)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return OptimizerPlanResponse(plan=OptimizerPlanModel.from_domain(plan))


@router.post("/plans/{plan_id}/stop", response_model=OptimizerPlanResponse)
async def stop_plan(plan_id: str, request: Request) -> OptimizerPlanResponse:
    store = _get_plan_store(request)
    try:
        plan = await store.set_active(plan_id, active=False)
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return OptimizerPlanResponse(plan=OptimizerPlanModel.from_domain(plan))


@router.post("/plans/{plan_id}/run", response_model=OptimizerPlanRunResponse)
async def run_plan(plan_id: str, request: Request) -> OptimizerPlanRunResponse:
    store = _get_plan_store(request)
    service = _get_service(request)
    try:
        plan = await store.get_plan(plan_id)
        job_request = _build_job_request_from_plan(plan)
        snapshot = await service.submit_job(job_request)
        report = await store.run_plan(
            plan_id,
            job_id=snapshot.job_id,
            parameter_space=job_request.parameter_space,
        )
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return OptimizerPlanRunResponse(
        plan=OptimizerPlanModel.from_domain(plan),
        report=OptimizerPlanReportModel.from_domain(report),
    )


def _build_job_request_from_plan(plan: OptimizerPlan) -> OptimizerJobRequest:
    """Construct an :class:`OptimizerJobRequest` from ``plan`` settings."""

    strategy_id = str(plan.strategy or "").strip() or DEFAULT_STRATEGY_IDENTIFIER

    parameters = dict(plan.parameters or {})
    parameter_space_raw = parameters.get("parameter_space")
    if parameter_space_raw is None:
        if "base" in parameters or "features" in parameters:
            parameter_space_raw = parameters
        else:
            parameter_space_raw = {"base": parameters, "features": {}}
    parameter_space = OptimizerParameterSpace.from_raw(parameter_space_raw)

    objective_value = parameters.get("objective")
    objective = str(objective_value).strip() if objective_value else "sharpe"

    metadata: dict[str, object] = {}
    raw_metadata = parameters.get("metadata")
    if isinstance(raw_metadata, Mapping):
        metadata.update(raw_metadata)
    metadata.setdefault("plan_id", plan.id)
    metadata.setdefault("plan", {"id": plan.id, "name": plan.name})
    metadata.setdefault("strategy", strategy_id)
    metadata.setdefault("symbol", plan.symbol)
    if plan.start_date and "start" not in metadata:
        metadata["start"] = plan.start_date
    if plan.end_date and "end" not in metadata:
        metadata["end"] = plan.end_date
    if plan.frequency_minutes is not None and "frequency" not in metadata:
        metadata["frequency"] = plan.frequency_minutes
    if plan.iterations is not None and "limit" not in metadata:
        metadata["limit"] = plan.iterations
    if plan.base_metrics and "base_metrics" not in metadata:
        metadata["base_metrics"] = list(plan.base_metrics)
    if plan.feature_metrics and "feature_metrics" not in metadata:
        metadata["feature_metrics"] = list(plan.feature_metrics)

    return OptimizerJobRequest(
        strategy_id=strategy_id,
        parameter_space=parameter_space,
        objective=objective,
        metadata=metadata,
        plan_id=plan.id,
    )


@router.get("/plans/{plan_id}/reports", response_model=OptimizerPlanReportListResponse)
async def list_plan_reports(plan_id: str, request: Request) -> OptimizerPlanReportListResponse:
    store = _get_plan_store(request)
    reports = [
        OptimizerPlanReportModel.from_domain(report) for report in await store.list_reports(plan_id)
    ]
    return OptimizerPlanReportListResponse(reports=reports)


@router.post("/tasks/{task_id}/stop", response_model=OptimizerTaskStopResponse)
async def stop_optimizer_task(task_id: str, request: Request) -> OptimizerTaskStopResponse:
    store = _get_plan_store(request)
    accepted = await store.complete_task(task_id, state="stopped")
    return OptimizerTaskStopResponse(accepted=accepted)


@router.post("/strategies", response_model=StrategyGenerationResponse, status_code=status.HTTP_201_CREATED)
async def generate_strategy_from_report(
    payload: OptimizerStrategyCreation, request: Request
) -> StrategyGenerationResponse:
    service = _get_service(request)
    try:
        result = await service.generate_strategy(payload.to_generation_request())
    except FileExistsError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except StrategyGenerationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StrategyGenerationResponse.from_domain(result)


compat_router.include_router(router)
