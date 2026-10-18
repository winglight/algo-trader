"""PnL calendar share source and authenticated Cloud publishing proxy."""

from __future__ import annotations

import base64
import binascii
import hashlib
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from src.server.license import require_runtime_entitlement
from ati_shared_sdk.common.orders_api import OrderServiceResponseError, OrderServiceUnavailable
from src.server.routes.cloud_gateway import cloud_gateway_service_url_from_request, cloud_session_headers_from_request
from src.server.routes.broker_accounts import _proxy as _broker_proxy
from src.server.routes.orders import _get_orders_client
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/orders/pnl-calendar/share", tags=["pnl-calendar-share"])
_MARKET_TZ = ZoneInfo("America/New_York")


class ShareImage(BaseModel):
    role: str = Field(..., pattern=r"^(month-[0-2]|trend-calendar)$")
    month: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    contentType: str = Field(default="image/png", pattern=r"^image/(png|jpeg|webp)$")
    dataBase64: str = Field(..., min_length=8)
    width: int = Field(..., ge=320, le=4096)
    height: int = Field(..., ge=320, le=4096)


class PublishShareRequest(BaseModel):
    brokerAccountId: str = Field(..., min_length=1, max_length=64)
    dataCutoff: str = Field(..., min_length=1, max_length=64)
    includedMonths: list[str] = Field(..., min_length=1, max_length=3)
    images: list[ShareImage] = Field(..., min_length=2, max_length=4)
    templateVersion: str = Field(default="pnl-share-v1", min_length=1, max_length=64)


def _previous_months(anchor: date, count: int = 3) -> list[date]:
    values: list[date] = []
    year, month = anchor.year, anchor.month
    for _ in range(count):
        values.append(date(year, month, 1))
        month -= 1
        if month == 0:
            year -= 1
            month = 12
    return values


def _cloud_headers(request: Request) -> dict[str, str]:
    headers = cloud_session_headers_from_request(request)
    auth_header_names = ("Authorization", "authorization", "cookie", "Cookie")
    if not any(
        str(headers.get(name) or "").strip()
        for name in auth_header_names
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="cloud_account_binding_required")
    return {**headers, "Accept": "application/json"}


async def _account_equity(
    request: Request,
    broker_account_id: str,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict[str, Any]:
    params: list[str] = []
    if start_date:
        params.append(f"start_date={start_date.isoformat()}")
    if end_date:
        params.append(f"end_date={end_date.isoformat()}")
    suffix = f"?{'&'.join(params)}" if params else ""
    _, payload, _ = await _broker_proxy(
        request,
        "GET",
        f"/broker/admin/accounts/{broker_account_id}/equity{suffix}",
    )
    return dict(payload or {})


def _monthly_pnl(payload: dict[str, Any], anchors: list[date]) -> list[dict[str, Any]]:
    """Split PnL Calendar day aggregates into non-empty recent months."""

    allowed = [anchor.strftime("%Y-%m") for anchor in anchors]
    grouped: dict[str, list[dict[str, Any]]] = {month: [] for month in allowed}
    for item in payload.get("days") or []:
        if not isinstance(item, dict):
            continue
        month = str(item.get("date") or "")[:7]
        if month in grouped:
            grouped[month].append(item)
    return [
        {
            "month": month,
            "overview": {
                "days": sorted(grouped[month], key=lambda item: str(item.get("date") or "")),
            },
        }
        for month in allowed
        if grouped[month]
    ]


async def _cloud(request: Request, method: str, path: str, **kwargs: Any) -> httpx.Response:
    try:
        async with httpx.AsyncClient(base_url=cloud_gateway_service_url_from_request(request), timeout=45.0) as client:
            response = await client.request(method, path, headers=_cloud_headers(request), **kwargs)
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail="cloud_platform_unavailable") from exc
    if response.status_code >= 400:
        content_type = str(response.headers.get("content-type") or "").lower()
        if "text/html" in content_type and (
            str(response.headers.get("server") or "").lower() == "cloudflare"
            or "just a moment" in response.text.lower()
        ):
            raise HTTPException(status_code=502, detail="cloud_gateway_edge_challenge")
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = response.text.strip()
        raise HTTPException(status_code=response.status_code, detail=detail or "cloud_share_failed")
    return response


@router.get("/source")
async def share_source(
    request: Request,
    broker_account_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    del user
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    # This authenticated Cloud call validates the binding, account state and current membership.
    cloud_state = (await _cloud(request, "GET", "/cloud/pnl-calendar/share")).json()
    anchor = datetime.now(_MARKET_TZ).date()
    recent_months = _previous_months(anchor)
    earliest = recent_months[-1]
    equity = await _account_equity(
        request, broker_account_id, start_date=earliest, end_date=anchor
    )
    try:
        period_overview = await _get_orders_client(request).get_pnl_calendar_overview(
            {
                "start": earliest.isoformat(),
                "end": anchor.isoformat(),
                "month_anchor": anchor.replace(day=1).isoformat(),
            }
        )
    except OrderServiceUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except OrderServiceResponseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    quality = period_overview.get("quality") or {}
    if (
        period_overview.get("reportingScope")
        or quality.get("status") != "COMPLETE"
        or quality.get("metricStatus") == "UNAVAILABLE"
    ):
        raise HTTPException(status_code=409, detail={
            "code": "PERFORMANCE_INCOMPLETE",
            "quality": quality,
            "ledgerRevision": period_overview.get("ledgerRevision"),
            "calculationVersion": period_overview.get("calculationVersion"),
        })
    months = _monthly_pnl(period_overview, recent_months)
    if not months:
        raise HTTPException(status_code=422, detail="pnl_share_has_no_pnl_data")
    return {
        "months": months,
        "equity": equity,
        "periodOverview": period_overview,
        "period": {
            "start": earliest.isoformat(),
            "end": anchor.isoformat(),
        },
        "accountScope": {
            "brokerAccountId": broker_account_id,
            "maskedAccount": equity.get("masked_account"),
            "currency": equity.get("currency"),
            "profileId": equity.get("profile_id"),
        },
        "dataCutoff": equity.get("data_cutoff"),
        "existingShare": cloud_state.get("share"),
        "generatedAt": datetime.now(_MARKET_TZ).isoformat(),
        "timezone": str(_MARKET_TZ),
        "branding": {"name": "Algo Trader Intelligence", "website": "ati.broyustudio.com"},
    }


@router.get("/equity")
async def account_equity(
    request: Request,
    broker_account_id: str,
    start: date | None = None,
    end: date | None = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, Any]:
    del user
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    return await _account_equity(
        request, broker_account_id, start_date=start, end_date=end
    )


@router.get("")
async def share_state(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, Any]:
    del user
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    return (await _cloud(request, "GET", "/cloud/pnl-calendar/share")).json()


@router.post("")
async def publish_share(payload: PublishShareRequest, request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, Any]:
    del user
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    equity = await _account_equity(request, payload.brokerAccountId)
    if str(equity.get("data_cutoff") or "") != payload.dataCutoff:
        raise HTTPException(status_code=409, detail="pnl_share_source_stale")
    decoded: list[tuple[ShareImage, bytes]] = []
    for image in payload.images:
        try:
            body = base64.b64decode(image.dataBase64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise HTTPException(status_code=422, detail="invalid_image_data") from exc
        if not body or len(body) > 6 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="invalid_asset_size")
        decoded.append((image, body))
    prepared = (await _cloud(request, "POST", "/cloud/pnl-calendar/share/assets/uploads", json={"files": [{"role": image.role, "contentType": image.contentType, "byteLength": len(body)} for image, body in decoded]})).json()
    items = prepared.get("items") or []
    by_role = {item.get("role"): item for item in items if isinstance(item, dict)}
    headers = _cloud_headers(request)
    async with httpx.AsyncClient(base_url=cloud_gateway_service_url_from_request(request), timeout=60.0) as uploader:
        for image, body in decoded:
            target = by_role.get(image.role)
            if not target:
                raise HTTPException(status_code=502, detail="cloud_upload_manifest_invalid")
            upload_url = str(target["uploadUrl"])
            upload_headers = {"Content-Type": image.contentType}
            if upload_url.startswith("/"):
                upload_headers.update(headers)
            response = await uploader.put(upload_url, content=body, headers=upload_headers)
            if response.status_code >= 400:
                raise HTTPException(status_code=502, detail="cloud_image_upload_failed")
    images = [{"role": image.role, "month": image.month, "url": by_role[image.role]["publicUrl"], "width": image.width, "height": image.height} for image, _ in decoded]
    included_rows = [
        item
        for item in equity.get("items") or []
        if str(item.get("trading_date_ny") or "")[:7] in payload.includedMonths
    ]
    scope_snapshot = {
        "accountScopeHash": hashlib.sha256(payload.brokerAccountId.encode("utf-8")).hexdigest(),
        "maskedAccount": equity.get("masked_account"),
        "currency": equity.get("currency"),
        "timezone": equity.get("timezone"),
        "rangeStart": (included_rows[0].get("trading_date_ny") if included_rows else None),
        "rangeEnd": (included_rows[-1].get("trading_date_ny") if included_rows else None),
        "dataCutoff": equity.get("data_cutoff"),
        "sourceRevision": equity.get("source_revision"),
        "quality": equity.get("quality"),
        "equitySource": equity.get("source"),
    }
    return (await _cloud(request, "PUT", "/cloud/pnl-calendar/share", json={"uploadId": prepared["uploadId"], "includedMonths": payload.includedMonths, "images": images, "templateVersion": payload.templateVersion, "scopeSnapshot": scope_snapshot})).json()


@router.delete("")
async def revoke_share(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, Any]:
    del user
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    return (await _cloud(request, "DELETE", "/cloud/pnl-calendar/share")).json()
