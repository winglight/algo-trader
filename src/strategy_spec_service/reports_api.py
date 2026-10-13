"""Desktop reports: read the canonical ledger, never legacy report artifacts."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ati_shared_sdk.common.accounting.performance import MARKET_TZ, period_bounds
from src.orders.performance_service import (
    PerformanceScopeError,
    PerformanceService,
    public_snapshot,
)

router = APIRouter(prefix="/spec/reports/v2", tags=["reports"])


def repository(request: Request):
    result = getattr(request.app.state, "strategy_spec_repository", None)
    if result is None:
        raise HTTPException(503, detail="Report repository unavailable")
    return result


def combinations(request: Request):
    from .combination_reports import CombinationReports

    return CombinationReports(repository(request), request.app.state.strategy_spec_service)


class PairRequest(BaseModel):
    screenerId: str = Field(min_length=1, max_length=191)
    packageId: int = Field(gt=0)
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
            payload.screenerId, payload.packageId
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
            payload.screenerId, payload.packageId, payload.snapshotToken, payload.autoUpdate
        )
        return {"combination": result, "created": created}
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.get("/combinations/{combo_id}")
async def combination_detail(combo_id: str, request: Request):
    try:
        return await combinations(request).get(combo_id)
    except KeyError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


class AutoUpdateRequest(BaseModel):
    autoUpdate: bool
    expectedRevision: int = Field(gt=0)


@router.patch("/combinations/{combo_id}")
async def combination_auto_update(combo_id: str, payload: AutoUpdateRequest, request: Request):
    try:
        return await combinations(request).set_auto_update(
            combo_id, payload.autoUpdate, payload.expectedRevision
        )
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
    try:
        ledger = await PerformanceService(repo).ledger()
    except PerformanceScopeError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    snapshot = ledger.snapshot(start=start, end=end)
    result = public_snapshot(snapshot)
    result["scope"] = {
        "grain": grain,
        "anchorDate": anchor.isoformat(),
        "from": start.astimezone(MARKET_TZ).date().isoformat(),
        "toExclusive": end.astimezone(MARKET_TZ).date().isoformat(),
        "asOf": datetime.now(MARKET_TZ).isoformat(),
    }
    names = {int(p["id"]): p["name"] for p in await repo.list_packages()}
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
                **scoped["metrics"],
            }
        )
    # Strategy orders outside SPEC still participate in account reconciliation.
    for owner in sorted(
        {
            e["owner"]
            for e in snapshot["events"]
            if e["packageId"] is None and e["owner"] not in {"MANUAL", "UNATTRIBUTED"}
        }
    ):
        scoped = ledger.snapshot(start=start, end=end, owners={owner})
        first = next(e for e in snapshot["events"] if e["owner"] == owner)
        strategies.append(
            {
                "strategyId": f"owner:{owner}",
                "packageId": None,
                "name": first["name"],
                "versions": scoped["contributions"],
                "quality": scoped["quality"],
                **scoped["metrics"],
            }
        )
    result["strategies"] = strategies
    other = ledger.snapshot(start=start, end=end, owners={"MANUAL", "UNATTRIBUTED"})
    result["reconciliation"] = {
        "manualAndUnattributed": other["metrics"]["netRealizedPnl"],
        "status": snapshot["quality"]["status"],
        "brokerDelta": None,
    }
    return result
