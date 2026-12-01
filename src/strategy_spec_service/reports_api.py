"""Desktop reports: read the canonical ledger, never legacy report artifacts."""

from __future__ import annotations

import asyncio

from datetime import date, datetime
from typing import Any
from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field

from ati_shared_sdk.common.accounting.performance import MARKET_TZ, period_bounds
from ati_shared_sdk.common.screeners_api import ScreenersServiceClient
from ati_shared_sdk.shared.service_config import ServiceConfigResolver

from .performance import load_performance_ledger

router = APIRouter(prefix="/spec/reports/v2", tags=["reports"])


def repository(request: Request):
    result = getattr(request.app.state, "strategy_spec_repository", None)
    if result is None:
        raise HTTPException(503, detail="Report repository unavailable")
    return result


def combinations(request: Request):
    from .combination_reports import CombinationReports

    state = request.app.state
    client = getattr(state, "screeners_client", None)
    if client is None:
        async def resolve():
            discovery = getattr(state, "service_discovery", None)
            if discovery is None:
                return None
            return (await ServiceConfigResolver("screeners", discovery=discovery).resolve()).base_url

        client = ScreenersServiceClient(
            base_url_resolver=resolve,
        )
        state.screeners_client = client
    return CombinationReports(
        repository(request), state.strategy_spec_service, screeners_client=client,
        refresh_service=getattr(state, "combination_refresh_service", None),
        request_headers={key: value for key, value in request.headers.items()
                         if key.lower() in {"authorization", "x-request-id"}},
    )


class PairRequest(BaseModel):
    screenerId: str = Field(min_length=1, max_length=191)
    packageId: int = Field(gt=0)
    versionId: int | None = Field(default=None, gt=0)
    snapshotToken: str | None = None
    autoUpdate: bool = False


@router.get("/options")
async def report_options(request: Request):
    return await combinations(request).options()


@router.get("/combinations")
async def combination_list(request: Request):
    return {"items": await combinations(request).list()}


@router.post("/combinations/preview")
async def combination_preview(payload: PairRequest, request: Request):
    try:
        snapshot, token, _ = await combinations(request).preview(
            payload.screenerId, payload.packageId, payload.versionId
        )
        return {"snapshot": snapshot, "snapshotToken": token}
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc


@router.post("/combinations")
async def combination_create(payload: PairRequest, request: Request):
    try:
        result, created = await combinations(request).create(
            payload.screenerId, payload.packageId, payload.snapshotToken, payload.autoUpdate, payload.versionId
        )
        return {"combination": result, "created": created}
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


class ComparisonRequest(BaseModel):
    comboIds: list[str] = Field(min_length=2)


@router.post("/combinations/compare")
async def combination_compare(payload: ComparisonRequest, request: Request):
    try:
        return await combinations(request).compare(payload.comboIds)
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc


@router.get("/combinations/{combo_id}")
async def combination_detail(combo_id: str, request: Request):
    try:
        return await combinations(request).get(combo_id)
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.get("/combinations/{combo_id}/days")
async def combination_days(
    combo_id: str, request: Request,
    page: int = Query(1, ge=1, le=2147483647),
    page_size: int = Query(10, ge=10, le=10),
):
    try:
        return await combinations(request).list_days(combo_id, page=page, page_size=page_size)
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


class AutoUpdateRequest(BaseModel):
    autoUpdate: bool
    expectedRevision: int = Field(gt=0)


class InstrumentPolicyRequest(BaseModel):
    instrumentSpecPolicy: Literal["historical-only", "verified-current-fallback"]
    expectedRevision: int = Field(gt=0)


@router.patch("/combinations/{combo_id}/instrument-policy")
async def combination_instrument_policy(combo_id: str, payload: InstrumentPolicyRequest, request: Request):
    try:
        return await combinations(request).set_instrument_policy(
            combo_id, payload.instrumentSpecPolicy, payload.expectedRevision)
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


class ReplanDayRequest(BaseModel):
    expectedRevision: int = Field(gt=0)
    requestId: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9-]+$")


class InitialHistoryRequest(ReplanDayRequest):
    startDate: date
    endDate: date


@router.post("/combinations/{combo_id}/calculate", status_code=202)
async def combination_calculate(combo_id: str, payload: ReplanDayRequest, request: Request):
    refresh = getattr(request.app.state, "combination_refresh_service", None)
    if refresh is None:
        raise HTTPException(409, detail="REPORT_HISTORICAL_ENGINE_UNAVAILABLE")
    try:
        from .combination_updates import calculate_with_snapshot
        return await calculate_with_snapshot(refresh, combinations(request), combo_id,
            expected_revision=payload.expectedRevision, request_id=payload.requestId)
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.get("/combinations/{combo_id}/calculations/{request_id}")
async def combination_calculation_receipt(combo_id: str, request: Request,
    request_id: str = Path(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9-]+$")):
    refresh = getattr(request.app.state, "combination_refresh_service", None)
    if refresh is None:
        raise HTTPException(503, detail="REPORT_HISTORICAL_ENGINE_UNAVAILABLE")
    row = await repository(request).fetch_one(
        "SELECT combo_id FROM report_combinations WHERE combo_id=? AND local_scope='local'", (combo_id,))
    if row is None:
        raise HTTPException(404, detail="Combination not found")
    receipt = await refresh.jobs.calculation_result(combo_id, request_id)
    # No receipt is not proof of failure: preparation may still be in flight.
    return {"requestId": request_id, "state": "COMMITTED" if receipt else "UNKNOWN",
            "result": receipt}


@router.post("/combinations/{combo_id}/backfill", status_code=202)
async def combination_backfill(combo_id: str, payload: InitialHistoryRequest, request: Request):
    refresh = getattr(request.app.state, "combination_refresh_service", None)
    if refresh is None:
        raise HTTPException(409, detail="REPORT_HISTORICAL_ENGINE_UNAVAILABLE")
    try:
        return await refresh.request_initial_history(combo_id, payload.startDate, payload.endDate,
            expected_revision=payload.expectedRevision, request_id=payload.requestId)
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        from .combination_refresh import ReportInputsUnavailable
        if isinstance(exc, ReportInputsUnavailable) and exc.session_date is not None:
            # Structured identity only: no upstream URL, database details or
            # frozen membership is exposed. The failed request changes no range.
            raise HTTPException(409, detail={
                "code": exc.code, "sessionDate": exc.session_date.isoformat(),
                "message": f"{exc.session_date.isoformat()} 历史扫描证据不可用（{exc.code}）；"
                           "未创建回填任务或冻结历史起点。缺失的历史扫描不能用当前名单重建。",
            }) from exc
        raise HTTPException(409, detail=str(exc)) from exc


@router.post("/combinations/{combo_id}/days/{session_date}/replan")
async def combination_replan(combo_id: str, session_date: date, payload: ReplanDayRequest, request: Request):
    refresh = getattr(request.app.state, "combination_refresh_service", None)
    if refresh is None:
        raise HTTPException(409, detail="REPORT_HISTORICAL_ENGINE_UNAVAILABLE")
    try:
        return await refresh.request_replan(combo_id, session_date,
            expected_revision=payload.expectedRevision, request_id=payload.requestId)
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.patch("/combinations/{combo_id}")
async def combination_auto_update(combo_id: str, payload: AutoUpdateRequest, request: Request):
    try:
        return await combinations(request).set_auto_update(
            combo_id, payload.autoUpdate, payload.expectedRevision
        )
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.get("/account")
async def account_report(
    request: Request,
    grain: str = Query("month", pattern="^(day|week|month|year)$"),
    anchor_date: date | None = Query(None, alias="anchorDate"),
) -> dict[str, Any]:
    repo = repository(request)
    anchor = anchor_date or datetime.now(MARKET_TZ).date()
    start, end = period_bounds(grain, anchor)
    orders_client = getattr(request.app.state, "orders_client", None)
    if orders_client is None:
        await load_performance_ledger(None)
    # Independent reads should not add their latencies. The ledger remains
    # request-scoped; never cache financial results across fills/profile switches.
    ledger, packages = await asyncio.gather(
        load_performance_ledger(orders_client,
                                matched_reporting=True),
        repo.list_packages(),
    )
    snapshot = ledger.snapshot(start=start, end=end)
    result = {key: value for key, value in snapshot.items() if key not in {"events", "rounds"}}
    result["scope"] = {
        "grain": grain,
        "anchorDate": anchor.isoformat(),
        "from": start.astimezone(MARKET_TZ).date().isoformat(),
        "toExclusive": end.astimezone(MARKET_TZ).date().isoformat(),
        "asOf": datetime.now(MARKET_TZ).isoformat(),
    }
    names = {int(p["id"]): p["name"] for p in packages}
    strategies = []
    ids = sorted({e["packageId"] for e in snapshot["events"] if e["packageId"] is not None})
    for identifier in ids:
        scoped = ledger.snapshot(start=start, end=end, package_id=identifier)
        first = next(e for e in snapshot["events"] if e["packageId"] == identifier)
        strategies.append(
            {
                "strategyId": f"package:{identifier}",
                "packageId": identifier,
                "name": names.get(identifier, first["name"]),
                "versions": [c for c in scoped["contributions"]],
                "quality": scoped["quality"],
                **({"reportingScope": scoped["reportingScope"]} if "reportingScope" in scoped else {}),
                **scoped["metrics"],
            }
        )
    owner_names = {
        e["owner"]: e["name"]
        for e in reversed(snapshot["events"])
        if e["packageId"] is None and e["owner"] not in {"MANUAL", "UNATTRIBUTED"}
    }
    # Keep Copilot visible when a PAPER interval contains only excluded fills.
    for exclusion in snapshot.get("reportingScope", {}).get("exclusions", []):
        owner = exclusion["owner"]
        if owner == "copilot" or owner.startswith("copilot-plan:"):
            owner_names.setdefault(owner, "Copilot")
    owner_groups: dict[str, set[str]] = {}
    for owner in owner_names:
        group = "copilot" if owner.startswith("copilot-plan:") else owner
        owner_groups.setdefault(group, set()).add(owner)
    for owner, owners in sorted(owner_groups.items()):
        scoped = ledger.snapshot(start=start, end=end, owners=owners)
        strategies.append(
            {
                "strategyId": f"owner:{owner}",
                "packageId": None,
                "name": "Copilot" if owner == "copilot" else owner_names[owner],
                "versions": [] if owner == "copilot" else scoped["contributions"],
                "quality": scoped["quality"],
                **({"reportingScope": scoped["reportingScope"]} if "reportingScope" in scoped else {}),
                **scoped["metrics"],
            }
        )
    result["strategies"] = strategies
    other = ledger.snapshot(start=start, end=end, owners={"MANUAL", "UNATTRIBUTED"})
    result["reconciliation"] = {
        "manualAndUnattributed": other["metrics"]["netRealizedPnl"],
        "status": snapshot["quality"]["status"],
        "brokerDelta": None,
        **({"reportingScope": snapshot["reportingScope"]} if "reportingScope" in snapshot else {}),
    }
    return result


