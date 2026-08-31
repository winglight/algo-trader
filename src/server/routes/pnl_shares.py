"""PnL calendar share source and authenticated Cloud publishing proxy."""

from __future__ import annotations

import base64
import binascii
from calendar import monthrange
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from src.server.license import require_runtime_entitlement
from src.server.orders import OrderServiceResponseError, OrderServiceUnavailable
from src.server.routes.cloud_gateway import cloud_gateway_service_url_from_request, cloud_session_headers_from_request
from src.server.routes.orders import _get_orders_client
from src.server.security import AuthenticatedUser, get_current_user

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
    if not headers:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="cloud_account_binding_required")
    return {**headers, "Accept": "application/json"}


async def _cloud(request: Request, method: str, path: str, **kwargs: Any) -> httpx.Response:
    try:
        async with httpx.AsyncClient(base_url=cloud_gateway_service_url_from_request(request), timeout=45.0) as client:
            response = await client.request(method, path, headers=_cloud_headers(request), **kwargs)
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail="cloud_platform_unavailable") from exc
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = response.text.strip()
        raise HTTPException(status_code=response.status_code, detail=detail or "cloud_share_failed")
    return response


@router.get("/source")
async def share_source(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, Any]:
    del user
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    # This authenticated Cloud call validates the binding, account state and current membership.
    cloud_state = (await _cloud(request, "GET", "/cloud/pnl-calendar/share")).json()
    client = _get_orders_client(request)
    months: list[dict[str, Any]] = []
    for anchor in _previous_months(datetime.now(_MARKET_TZ).date()):
        end = date(anchor.year, anchor.month, monthrange(anchor.year, anchor.month)[1])
        params = {"start": anchor.isoformat(), "end": end.isoformat(), "month_anchor": anchor.isoformat()}
        try:
            overview = await client.get_pnl_calendar_overview(params)
        except OrderServiceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except OrderServiceResponseError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        summary = overview.get("month_summary") if isinstance(overview, dict) else None
        days = overview.get("days") if isinstance(overview, dict) else None
        trade_count = int((summary or {}).get("tradeCount") or 0) if isinstance(summary, dict) else 0
        if trade_count <= 0 and isinstance(days, list):
            trade_count = sum(int(item.get("tradeCount") or 0) for item in days if isinstance(item, dict))
        if trade_count > 0:
            months.append({"month": anchor.strftime("%Y-%m"), "overview": overview})
    if not months:
        raise HTTPException(status_code=422, detail="pnl_share_has_no_recent_data")
    return {"months": months, "existingShare": cloud_state.get("share"), "generatedAt": datetime.now(_MARKET_TZ).isoformat(), "timezone": str(_MARKET_TZ), "branding": {"name": "Algo Trader Intelligence", "website": "ati.broyustudio.com"}}


@router.get("")
async def share_state(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, Any]:
    del user
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    return (await _cloud(request, "GET", "/cloud/pnl-calendar/share")).json()


@router.post("")
async def publish_share(payload: PublishShareRequest, request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, Any]:
    del user
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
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
    return (await _cloud(request, "PUT", "/cloud/pnl-calendar/share", json={"uploadId": prepared["uploadId"], "includedMonths": payload.includedMonths, "images": images, "templateVersion": payload.templateVersion})).json()


@router.delete("")
async def revoke_share(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, Any]:
    del user
    require_runtime_entitlement(request, "local_trading.pnl_calendar.enabled", label="pnl_calendar")
    return (await _cloud(request, "DELETE", "/cloud/pnl-calendar/share")).json()
