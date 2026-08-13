"""Unified Catalog status, search, and manual refresh routes."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ..service import ScreenersService
from ..catalog import CatalogError


router = APIRouter(prefix="/screeners/catalog", tags=["screeners-catalog"])


def _code(exc: Exception) -> str:
    explicit = getattr(exc, "code", None)
    if explicit:
        return str(explicit)
    if isinstance(exc, KeyError) and exc.args:
        return str(exc.args[0])
    value = str(exc)
    return value if value.startswith(("screener_", "screeners_")) else "screeners_request_failed"


class CatalogOverrideCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(default="ib", min_length=1, max_length=64)
    kind: str = Field(min_length=1, max_length=64)
    key: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=4096)
    compatibility: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=4096)


class CatalogOverrideUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=4096)
    compatibility: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=4096)
    enabled: bool = True


def _service(request: Request) -> ScreenersService:
    service = getattr(request.app.state, "screeners_service", None)
    if not isinstance(service, ScreenersService):
        raise HTTPException(
            status_code=503,
            detail={"code": "screeners_service_unavailable"},
        )
    return service


@router.get("/status")
async def catalog_status(request: Request) -> dict[str, object]:
    try:
        return await _service(request).catalog_status()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail={"code": _code(exc)}) from exc


@router.get("/items")
async def catalog_items(
    request: Request,
    q: str | None = Query(default=None, min_length=3, max_length=128),
    kind: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=20, ge=1, le=1000),
) -> dict[str, object]:
    try:
        if q is None:
            if not kind:
                raise ValueError("screener_catalog_kind_required")
            items = await _service(request).browse_catalog(kind=kind, limit=limit)
        else:
            items = await _service(request).search_catalog(
                query=q, kind=kind, limit=min(limit, 50)
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": _code(exc)}) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail={"code": _code(exc)}) from exc
    return {"items": items, "limit": limit}


@router.post("/refresh", status_code=202)
async def refresh_catalog(
    request: Request,
    idempotency_key: str = Header(
        min_length=1, max_length=128, alias="Idempotency-Key"
    ),
) -> dict[str, object]:
    try:
        result = await _service(request).sync_catalog(
            idempotency_key=idempotency_key
        )
    except CatalogError as exc:
        raise HTTPException(status_code=422, detail={"code": exc.code}) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail={"code": _code(exc)}) from exc
    return asdict(result)


@router.get("/overrides")
async def list_catalog_overrides(
    request: Request,
    provider: str = Query(default="ib", min_length=1, max_length=64),
) -> dict[str, object]:
    try:
        return {"items": await _service(request).catalog_overrides(provider=provider)}
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail={"code": _code(exc)}) from exc


@router.post("/overrides", status_code=201)
async def create_catalog_override(
    payload: CatalogOverrideCreate,
    request: Request,
    actor_id: str = Header(alias="X-Actor-ID", min_length=1, max_length=191),
) -> dict[str, object]:
    try:
        values = payload.model_dump()
        values["item_key"] = values.pop("key")
        return await _service(request).create_catalog_override(
            values, actor=actor_id.strip()
        )
    except RuntimeError as exc:
        code = _code(exc)
        status = 409 if code == "screener_catalog_override_exists" else 503
        raise HTTPException(status_code=status, detail={"code": code}) from exc


@router.patch("/overrides/{kind}/{item_key}")
async def update_catalog_override(
    kind: str,
    item_key: str,
    payload: CatalogOverrideUpdate,
    request: Request,
    provider: str = Query(default="ib", min_length=1, max_length=64),
    actor_id: str = Header(alias="X-Actor-ID", min_length=1, max_length=191),
) -> dict[str, object]:
    try:
        return await _service(request).update_catalog_override(
            provider=provider,
            kind=kind,
            item_key=item_key,
            payload=payload.model_dump(),
            actor=actor_id.strip(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": _code(exc)}) from exc


@router.delete("/overrides/{kind}/{item_key}")
async def disable_catalog_override(
    kind: str,
    item_key: str,
    request: Request,
    provider: str = Query(default="ib", min_length=1, max_length=64),
    actor_id: str = Header(alias="X-Actor-ID", min_length=1, max_length=191),
) -> dict[str, object]:
    try:
        return await _service(request).disable_catalog_override(
            provider=provider,
            kind=kind,
            item_key=item_key,
            actor=actor_id.strip(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": _code(exc)}) from exc
