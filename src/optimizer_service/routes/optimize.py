"""Routes providing backwards-compatible optimiser API endpoints."""

from __future__ import annotations

import json
import math
from datetime import datetime
import os
from pathlib import Path
import re
from typing import Any, Iterable, Literal, Mapping, Sequence

from fastapi import APIRouter, HTTPException, Query, Request, status

try:  # pragma: no cover - optional dependency guard
    import pyarrow as pa
    import pyarrow.dataset as ds
except ImportError:  # pragma: no cover - pyarrow not installed
    pa = None  # type: ignore[assignment]
    ds = None  # type: ignore[assignment]

from src.optimizer_service import combinations_store
from src.optimizer_service.chunk_utils import extract_chunk_combinations, normalise_chunk_payload
from src.optimizer_service.metadata import describe_dom_storage, list_dom_symbols
from src.optimizer_service.models import OptimizerJobRequest, OptimizerParameterSpace
from src.optimizer_service.config import OptimizerServiceSettings
from src.optimizer_service.plan_store import (
    OptimizerPlan,
    OptimizerPlanStore,
)
from src.optimizer_service.streaming_sink import load_streamed_combinations
from src.optimizer_service.schemas import (
    OptimizerMetadataResponse,
    PlanCombinationEntry,
    PlanCombinationListResponse,
    OptimizerParameterGroupEntry,
    OptimizerParameterGroupCombination,
    OptimizerParameterGroupMetrics,
    OptimizerParameterGroupRankings,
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
from src.optimizer_service.generation import StrategyGenerationError
from .tasks import _get_service

_SIMULATOR_STRATEGY_ID = "VECTOR_SIGNAL_ENGINE"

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


def _get_settings(request: Request) -> OptimizerServiceSettings | None:
    settings = getattr(request.app.state, "settings", None)
    if isinstance(settings, OptimizerServiceSettings):
        return settings
    return None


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

_METRIC_COLUMN_ALIASES = {
    "metric_sharpe_ratio": "sharpeRatio",
    "metric_total_return": "totalReturn",
    "metric_max_drawdown": "maxDrawdown",
    "metric_hit_rate": "hitRate",
    "metric_objective": "objective",
    "metric_score": "score",
}

_SUMMARY_COLUMN_ALIASES = {
    "summary_best_sharpe": "bestSharpe",
    "summary_best_max_drawdown": "bestMaxDrawdown",
    "summary_successful_combinations": "successfulCombinations",
    "summary_tested_combinations": "testedCombinations",
    "summary_best_score": "bestScore",
    "task_best_score": "taskBestScore",
}

_SORT_ALIASES = {
    "score": "metric_score",
    "sharpe": "metric_sharpe_ratio",
    "totalReturn": "metric_total_return",
    "maxDrawdown": "metric_max_drawdown",
    "hitRate": "metric_hit_rate",
    "objective": "metric_objective",
    "completedAt": "completed_at",
    "bestScore": "summary_best_score",
    "taskBestScore": "task_best_score",
}

_DEFAULT_LIMIT = 200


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


def _normalise_directory_symbol(symbol: str) -> tuple[str, str]:
    upper = symbol.strip().upper()
    sanitised = upper.replace("/", "_")
    return upper, sanitised


def _match_symbol_directory(symbol: str, sanitised_symbol: str, entry: Path) -> bool:
    name = entry.name.strip()
    if not name:
        return False
    candidate = name
    if "=" in name:
        prefix, value = name.split("=", 1)
        if prefix.strip().lower() != "symbol":
            return False
        candidate = value
    candidate_token = candidate.strip().upper()
    return candidate_token == symbol or candidate_token == sanitised_symbol


def _find_symbol_directory(dom_root: Path, symbol: str) -> Path | None:
    normalised, sanitised = _normalise_directory_symbol(symbol)
    if not normalised:
        return None
    direct_candidates = [
        dom_root / sanitised,
        dom_root / normalised,
        dom_root / f"symbol={sanitised}",
        dom_root / f"symbol={normalised}",
    ]
    seen: set[Path] = set()
    for candidate in direct_candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if candidate.exists() and candidate.is_dir():
            return candidate
    for entry in _iter_symbol_directories(dom_root):
        if _match_symbol_directory(normalised, sanitised, entry):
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


def _ensure_pyarrow_available() -> None:
    if not combinations_store.is_pyarrow_available() or pa is None or ds is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="PyArrow is required to read optimizer plan combinations.",
        )


def _resolve_plan_directory(plan_id: str) -> Path:
    base_path = combinations_store.OPTIMIZER_DATA_ROOT
    if not base_path.is_absolute():
        base_path = Path.cwd() / base_path
    return base_path / plan_id


def _load_plan_table(plan_directory: Path):
    try:
        dataset = ds.dataset(plan_directory, format="parquet")
    except FileNotFoundError:
        return None
    except Exception as exc:  # pragma: no cover - defensive fallback
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to initialise dataset for plan combinations: {exc}",
        ) from exc

    fragments = list(dataset.get_fragments())
    if not fragments:
        return None

    try:
        schema = pa.unify_schemas([fragment.physical_schema for fragment in fragments])
        dataset = ds.dataset(plan_directory, format="parquet", schema=schema)
        return dataset.to_table()
    except Exception as exc:  # pragma: no cover - dataset read failure
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to read plan combinations: {exc}",
        ) from exc


def _resolve_sort_column(sort_by: str, available: set[str]) -> str | None:
    candidate = _SORT_ALIASES.get(sort_by, sort_by)
    return candidate if candidate in available else None


def _parse_parameters_blob(blob: Any) -> Mapping[str, Any]:
    if isinstance(blob, str) and blob:
        try:
            parsed = json.loads(blob)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, Mapping):
            return parsed
    return {}


def _build_combination_entry(row: Mapping[str, Any]) -> PlanCombinationEntry:
    task_id_raw = row.get("task_id")
    task_id = str(task_id_raw) if task_id_raw is not None else ""
    if not task_id:
        task_id = "unknown"

    job_id_raw = row.get("job_id")
    job_id = str(job_id_raw) if job_id_raw not in (None, "") else None

    combination_index = row.get("combination_index")
    if combination_index is not None:
        try:
            combination_index = int(combination_index)
        except (TypeError, ValueError):
            combination_index = None

    metrics: dict[str, Any] = {}
    for column, alias in _METRIC_COLUMN_ALIASES.items():
        value = row.get(column)
        if value not in (None, ""):
            metrics[alias] = value

    summary: dict[str, Any] = {}
    for column, alias in _SUMMARY_COLUMN_ALIASES.items():
        value = row.get(column)
        if value not in (None, ""):
            summary[alias] = value

    parameters_json = row.get("parameters_json")
    parameters_text = parameters_json if isinstance(parameters_json, str) else "{}"
    parameters = _parse_parameters_blob(parameters_text)

    horizons: dict[str, dict[str, Any]] = {}
    horizon_columns: dict[str, Any] = {}
    for key, value in row.items():
        if not isinstance(key, str) or "-" not in key:
            continue
        horizon, metric = key.split("-", 1)
        if not horizon or not metric:
            continue
        horizon_columns[key] = value
        horizons.setdefault(horizon, {})[metric] = value

    score = metrics.get("score")
    if score is None:
        fallback = row.get("task_best_score")
        if fallback not in (None, ""):
            score = fallback

    completed_at = row.get("completed_at")

    return PlanCombinationEntry(
        task_id=task_id,
        job_id=job_id,
        combination_index=combination_index,
        feature=row.get("feature"),
        completed_at=completed_at,
        score=score,
        metrics=metrics,
        summary=summary,
        horizons=horizons,
        horizon_columns=horizon_columns,
        parameters_json=parameters_text,
        parameters=parameters,
    )


def _empty_plan_combination_response(
    plan_id: str,
    offset: int,
    limit: int,
    sort_by: str,
    order: Literal["asc", "desc"],
) -> PlanCombinationListResponse:
    return PlanCombinationListResponse(
        plan_id=plan_id,
        total=0,
        offset=offset,
        limit=limit,
        sort_by=sort_by,
        sort_order=order,
        metrics=[],
        summary_fields=[],
        horizon_fields={},
        entries=[],
    )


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
async def list_parameter_groups(request: Request) -> OptimizerParameterGroupsResponse:
    """Return optimisation comparison groups grouped by evaluation horizon."""

    store = _get_plan_store(request)
    plans = await store.list_plans()
    horizon_groups: dict[str, list[dict[str, Any]]] = {}

    for plan in plans:
        reports = await store.list_reports(plan.id)
        combinations: list[Mapping[str, Any]] = []
        for report in reports:
            if not isinstance(report.report, Mapping):
                continue
            combinations = _extract_combinations(report.report)
            if combinations:
                break
        if not combinations:
            continue

        horizons = _collect_horizons(combinations)
        if not horizons:
            continue

        for horizon in sorted(horizons):
            top_by_sharpe = _select_combination(combinations, "sharpe_ratio", horizon, reverse=True)
            top_by_return = _select_combination(combinations, "total_return", horizon, reverse=True)
            top_by_drawdown = _select_combination(
                combinations, "max_drawdown", horizon, reverse=False, use_absolute=True
            )

            metrics = _derive_group_metrics(top_by_sharpe, top_by_return, top_by_drawdown)
            entry_payload = {
                "plan_id": plan.id,
                "plan_name": plan.name,
                "symbol": plan.symbol or "",
                "horizon": horizon,
                "top_by_sharpe": top_by_sharpe,
                "top_by_return": top_by_return,
                "top_by_drawdown": top_by_drawdown,
                "metrics": metrics,
                "rankings": _initial_group_rankings(),
            }
            horizon_groups.setdefault(horizon, []).append(entry_payload)

    serialised_groups: dict[str, list[OptimizerParameterGroupEntry]] = {}
    for horizon, entries in horizon_groups.items():
        _assign_group_rankings(entries, "sharpe_ratio", reverse=True)
        _assign_group_rankings(entries, "total_return", reverse=True)
        _assign_group_rankings(entries, "max_drawdown", reverse=False, use_absolute=True)

        entries.sort(key=lambda item: ((item["plan_name"] or ""), item["plan_id"]))

        serialised_groups[horizon] = [
            OptimizerParameterGroupEntry(
                plan_id=entry["plan_id"],
                plan_name=entry["plan_name"],
                symbol=entry["symbol"],
                horizon=entry["horizon"],
                top_by_sharpe=entry["top_by_sharpe"],
                top_by_return=entry["top_by_return"],
                top_by_drawdown=entry["top_by_drawdown"],
                metrics=OptimizerParameterGroupMetrics(
                    sharpe_ratio=entry["metrics"].get("sharpe_ratio"),
                    total_return=entry["metrics"].get("total_return"),
                    max_drawdown=entry["metrics"].get("max_drawdown"),
                    score=entry["metrics"].get("score"),
                ),
                rankings=OptimizerParameterGroupRankings(
                    sharpe_ratio=entry["rankings"].get("sharpe_ratio"),
                    total_return=entry["rankings"].get("total_return"),
                    max_drawdown=entry["rankings"].get("max_drawdown"),
                ),
            )
            for entry in entries
        ]

    return OptimizerParameterGroupsResponse(groups=serialised_groups)


def _extract_combinations(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    combinations: list[Mapping[str, Any]] = []
    chunk_payload = normalise_chunk_payload(report.get("chunks"))
    if chunk_payload:
        chunk_combos = extract_chunk_combinations(chunk_payload)
        if chunk_combos:
            return chunk_combos
    direct = report.get("combinations")
    if isinstance(direct, Sequence):
        combinations = [combo for combo in direct if isinstance(combo, Mapping)]
    if combinations:
        return combinations
    summary = report.get("summary")
    if isinstance(summary, Mapping):
        summary_combos = summary.get("combinations")
        if isinstance(summary_combos, Sequence):
            combinations = [combo for combo in summary_combos if isinstance(combo, Mapping)]
    if combinations:
        return combinations
    combinations_uri = report.get("combinations_uri")
    if not combinations_uri and isinstance(summary, Mapping):
        combinations_uri = summary.get("combinations_uri")
    if not combinations and isinstance(combinations_uri, str) and combinations_uri:
        combinations = load_streamed_combinations(combinations_uri)
    if combinations:
        return combinations
    metrics = report.get("metrics")
    if isinstance(metrics, Mapping):
        uri = metrics.get("combinations_uri")
        if isinstance(uri, str) and uri:
            combinations = load_streamed_combinations(uri)
    return combinations


def _collect_horizons(combinations: Sequence[Mapping[str, Any]]) -> set[str]:
    horizons: set[str] = set()
    for combo in combinations:
        metrics = combo.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        horizon_metrics = metrics.get("horizon_statistics")
        if not isinstance(horizon_metrics, Mapping):
            continue
        for horizon, _ in horizon_metrics.items():
            if isinstance(horizon, str) and horizon:
                horizons.add(horizon)
    return horizons


def _select_combination(
    combinations: Sequence[Mapping[str, Any]],
    metric_key: str,
    horizon: str,
    *,
    reverse: bool,
    use_absolute: bool = False,
) -> OptimizerParameterGroupCombination | None:
    best_combo: Mapping[str, Any] | None = None
    best_score: float | None = None

    for combo in combinations:
        metrics = combo.get("metrics")
        if not isinstance(metrics, Mapping):
            continue
        score = _resolve_combination_metric(metrics, horizon, metric_key)
        if score is None:
            continue
        comparable = abs(score) if use_absolute else score
        if best_score is None:
            best_combo = combo
            best_score = comparable
            continue
        if reverse and comparable > best_score:
            best_combo = combo
            best_score = comparable
            continue
        if not reverse and comparable < best_score:
            best_combo = combo
            best_score = comparable

    if best_combo is None:
        return None
    return _build_group_combination(best_combo, horizon)


def _resolve_combination_metric(
    metrics: Mapping[str, Any],
    horizon: str,
    metric_key: str,
) -> float | None:
    """Prefer horizon-specific metrics while falling back to global values."""

    horizon_metrics = metrics.get("horizon_statistics")
    horizon_entry = None
    if isinstance(horizon_metrics, Mapping):
        candidate = horizon_metrics.get(horizon)
        if isinstance(candidate, Mapping):
            horizon_entry = candidate

    candidates: list[Any] = []
    if horizon_entry is not None:
        if metric_key == "total_return":
            candidates.append(horizon_entry.get("total_return"))
            candidates.append(horizon_entry.get("average_return"))
        elif metric_key == "sharpe_ratio":
            candidates.append(horizon_entry.get("sharpe_ratio"))
        elif metric_key == "max_drawdown":
            candidates.append(horizon_entry.get("max_drawdown"))
        else:
            candidates.append(horizon_entry.get(metric_key))

    candidates.append(metrics.get(metric_key))

    for candidate in candidates:
        numeric = _as_float(candidate)
        if numeric is not None:
            return numeric
    return None


def _build_group_combination(
    combo: Mapping[str, Any], horizon: str
) -> OptimizerParameterGroupCombination:
    metrics = combo.get("metrics")
    metrics_map = dict(metrics) if isinstance(metrics, Mapping) else {}
    horizon_metrics = metrics_map.get("horizon_statistics")
    horizon_map = horizon_metrics.get(horizon) if isinstance(horizon_metrics, Mapping) else {}

    sharpe_value = _first_non_null(
        _get_mapping_value(horizon_map, "sharpe_ratio"),
        metrics_map.get("sharpe_ratio"),
    )
    total_return_value = _first_non_null(
        _get_mapping_value(horizon_map, "total_return"),
        _get_mapping_value(horizon_map, "average_return"),
        metrics_map.get("total_return"),
    )
    max_drawdown_value = _first_non_null(
        _get_mapping_value(horizon_map, "max_drawdown"),
        metrics_map.get("max_drawdown"),
    )

    return OptimizerParameterGroupCombination(
        combination_index=_as_int(combo.get("index")),
        feature=_as_str(combo.get("feature")),
        parameters=_as_mapping(combo.get("parameters")),
        sharpe=_as_float(sharpe_value),
        total_return=_as_float(total_return_value),
        max_drawdown=_as_float(max_drawdown_value),
        horizon_average_return=_as_float(_get_mapping_value(horizon_map, "average_return")),
        horizon_total_return=_as_float(_get_mapping_value(horizon_map, "total_return")),
        horizon_hit_rate=_as_float(_get_mapping_value(horizon_map, "hit_rate")),
        horizon_sharpe_ratio=_as_float(_get_mapping_value(horizon_map, "sharpe_ratio")),
        horizon_max_drawdown=_as_float(_get_mapping_value(horizon_map, "max_drawdown")),
        score=_as_float(metrics_map.get("score")),
    )


def _first_non_null(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def _derive_group_metrics(
    top_by_sharpe: OptimizerParameterGroupCombination | None,
    top_by_return: OptimizerParameterGroupCombination | None,
    top_by_drawdown: OptimizerParameterGroupCombination | None,
) -> dict[str, float | None]:
    def _normalise(value: float | int | None) -> float | None:
        if value is None:
            return None
        numeric = float(value)
        if math.isnan(numeric) or math.isinf(numeric):
            return None
        return numeric

    def _resolve_total_return(
        combo: OptimizerParameterGroupCombination | None,
    ) -> float | None:
        if combo is None:
            return None
        return _normalise(
            combo.horizon_total_return if combo.horizon_total_return is not None else combo.total_return
        )

    def _resolve_score(
        *combos: OptimizerParameterGroupCombination | None,
    ) -> float | None:
        for candidate in combos:
            if candidate is None:
                continue
            if candidate.score is not None:
                resolved = _normalise(candidate.score)
                if resolved is not None:
                    return resolved
        return None

    metrics = {
        "sharpe_ratio": _normalise(top_by_sharpe.sharpe) if top_by_sharpe else None,
        "total_return": _resolve_total_return(top_by_return),
        "max_drawdown": _normalise(top_by_drawdown.max_drawdown) if top_by_drawdown else None,
        "score": _resolve_score(top_by_sharpe, top_by_return, top_by_drawdown),
    }
    return metrics


def _initial_group_rankings() -> dict[str, int | None]:
    return {"sharpe_ratio": None, "total_return": None, "max_drawdown": None}


def _assign_group_rankings(
    entries: list[dict[str, Any]],
    metric_key: str,
    *,
    reverse: bool,
    use_absolute: bool = False,
) -> None:
    ranked: list[tuple[int, float]] = []
    for index, entry in enumerate(entries):
        metrics = entry.get("metrics", {})
        value = metrics.get(metric_key)
        if value is None:
            continue
        numeric = float(value)
        if math.isnan(numeric) or math.isinf(numeric):
            continue
        comparable = abs(numeric) if use_absolute else numeric
        ranked.append((index, comparable))

    ranked.sort(key=lambda item: item[1], reverse=reverse)

    last_value: float | None = None
    current_rank = 0
    for position, (index, value) in enumerate(ranked):
        if last_value is None or not math.isclose(value, last_value, rel_tol=1e-9, abs_tol=1e-12):
            current_rank = position + 1
            last_value = value
        entry_rankings = entries[index].setdefault("rankings", _initial_group_rankings())
        entry_rankings[metric_key] = current_rank
def _get_mapping_value(mapping: Any, key: str) -> Any:
    if isinstance(mapping, Mapping):
        return mapping.get(key)
    return None


def _as_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(numeric) or math.isinf(numeric):
        return None
    return numeric


def _as_int(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return {str(k): v for k, v in value.items()}
    return {}


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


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
    settings_obj = _get_settings(request)
    service_version = getattr(settings_obj, "version", None) if settings_obj else None
    top_limit = getattr(settings_obj, "topk_summary_limit", None) if settings_obj else None
    try:
        plan = await store.get_plan(plan_id)
        job_request = _build_job_request_from_plan(plan)
        snapshot = await service.submit_job(job_request)
        report = await store.run_plan(
            plan_id,
            job_id=snapshot.id,
            parameter_space=job_request.parameter_space,
        )
    except KeyError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return OptimizerPlanRunResponse(
        plan=OptimizerPlanModel.from_domain(plan),
        report=OptimizerPlanReportModel.from_domain(
            report,
            service_version=service_version,
            top_limit=top_limit,
        ),
    )


def _build_job_request_from_plan(plan: OptimizerPlan) -> OptimizerJobRequest:
    """Construct an :class:`OptimizerJobRequest` from ``plan`` settings."""

    strategy_id = _SIMULATOR_STRATEGY_ID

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
    settings_obj = _get_settings(request)
    service_version = getattr(settings_obj, "version", None) if settings_obj else None
    top_limit = getattr(settings_obj, "topk_summary_limit", None) if settings_obj else None
    reports = [
        OptimizerPlanReportModel.from_domain(
            report,
            service_version=service_version,
            top_limit=top_limit,
        )
        for report in await store.list_reports(plan_id)
    ]
    return OptimizerPlanReportListResponse(reports=reports)


@router.get(
    "/plans/{plan_id}/combinations",
    response_model=PlanCombinationListResponse,
)
async def list_plan_combinations(
    plan_id: str,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(_DEFAULT_LIMIT, ge=1, le=1000),
    sort_by: str = Query("score", alias="sort"),
    order: Literal["asc", "desc"] = Query("desc"),
) -> PlanCombinationListResponse:
    sort_override = request.query_params.get("sortBy")
    if sort_override:
        sort_by = sort_override
    order_override = request.query_params.get("sortOrder")
    if order_override in {"asc", "desc"}:
        order = order_override  # type: ignore[assignment]

    _ensure_pyarrow_available()

    plan_directory = _resolve_plan_directory(plan_id)
    if not plan_directory.exists():
        return _empty_plan_combination_response(plan_id, offset, limit, sort_by, order)

    table = _load_plan_table(plan_directory)
    if table is None or table.num_rows == 0:
        return _empty_plan_combination_response(plan_id, offset, limit, sort_by, order)

    available_columns = set(table.column_names)
    sort_column = _resolve_sort_column(sort_by, available_columns)
    if sort_column is None:
        for candidate in ("metric_score", "summary_best_score", "metric_sharpe_ratio", "completed_at"):
            if candidate in available_columns:
                sort_column = candidate
                break

    if sort_column is not None:
        sort_order = "descending" if order == "desc" else "ascending"
        try:
            table = table.sort_by([(sort_column, sort_order)])
        except Exception:  # pragma: no cover - defensive sort failure
            pass

    total_rows = table.num_rows
    if offset >= total_rows:
        sliced = table.slice(total_rows, 0)
    else:
        sliced = table.slice(offset, limit)

    rows = sliced.to_pylist()

    entries: list[PlanCombinationEntry] = []
    metric_keys: set[str] = set()
    summary_keys: set[str] = set()
    horizon_fields: dict[str, set[str]] = {}

    for row in rows:
        entry = _build_combination_entry(row)
        entries.append(entry)
        metric_keys.update(entry.metrics.keys())
        summary_keys.update(entry.summary.keys())
        for horizon, metrics in entry.horizons.items():
            if not metrics:
                continue
            horizon_fields.setdefault(horizon, set()).update(metrics.keys())

    return PlanCombinationListResponse(
        plan_id=plan_id,
        total=total_rows,
        offset=offset,
        limit=limit,
        sort_by=sort_by,
        sort_order=order,
        metrics=sorted(metric_keys),
        summary_fields=sorted(summary_keys),
        horizon_fields={horizon: sorted(values) for horizon, values in horizon_fields.items()},
        entries=entries,
    )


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
