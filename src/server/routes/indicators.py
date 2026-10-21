from __future__ import annotations

import logging

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status

from src.indicator_library.models import IndicatorWrite
from src.indicator_library.service import IndicatorLibraryService
from src.indicator_library.repository import IndicatorSourceDuplicate
from ati_shared_sdk.common.http_security import AuthenticatedUser


router = APIRouter(prefix="/indicators", tags=["indicators"])
compat_router = APIRouter(prefix="/api", tags=["indicators"], include_in_schema=False)
LOGGER = logging.getLogger(__name__)


def _audit(request: Request, event_name: str, *, indicator_id: str | None = None, revision: int | None = None, result: str = "ok") -> None:
    reporter = getattr(request.app.state, "audit_reporter", None)
    if reporter is None or not getattr(reporter, "enabled", False):
        return
    try:
        reporter.emit_nowait(
            event_name=event_name,
            stage="indicator_library",
            level="info" if result == "ok" else "warning",
            params={
                "indicator_id": indicator_id,
                "revision": revision,
                "actor": _owner(request),
                "result": result,
            },
        )
    except Exception:
        LOGGER.debug("Failed to emit indicator audit event '%s'", event_name, exc_info=True)


def _owner(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if not isinstance(user, AuthenticatedUser):
        raise HTTPException(status_code=401, detail={"code": "not_authenticated"})
    return user.username


def _service(request: Request) -> IndicatorLibraryService:
    existing = getattr(request.app.state, "indicator_library_service", None)
    if isinstance(existing, IndicatorLibraryService):
        return existing
    raise HTTPException(status_code=503, detail={"code": "indicator_database_unavailable"})


def _revision(value: str) -> int:
    try:
        revision = int(value.strip().strip('"'))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "indicator_if_match_invalid"}) from exc
    if revision < 1:
        raise HTTPException(status_code=422, detail={"code": "indicator_if_match_invalid"})
    return revision


def _raise(exc: Exception) -> None:
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, IndicatorSourceDuplicate):
        raise HTTPException(
            status_code=409,
            detail={"code": "indicator_source_duplicate", "existingId": exc.indicator_id},
        ) from exc
    code = str(exc.args[0] if isinstance(exc, KeyError) and exc.args else exc)
    statuses = {
        "indicator_not_found": 404,
        "indicator_source_duplicate": 409,
        "indicator_revision_conflict": 409,
    }
    raise HTTPException(status_code=statuses.get(code, 500), detail={"code": code}) from exc


@router.get("")
async def list_indicators(request: Request, q: str = "", validation_status: str | None = Query(default=None, alias="status"), cursor: int = 0, limit: int = Query(default=50, ge=1, le=100)) -> dict[str, object]:
    try:
        items, has_more = await _service(request).list(_owner(request), query=q.strip(), status=validation_status, offset=max(0, cursor), limit=limit)
        return {"items": [item.model_dump(mode="json", by_alias=True) for item in items], "nextCursor": cursor + limit if has_more else None}
    except Exception as exc:
        _raise(exc)


@router.post("", status_code=201)
async def create_indicator(value: IndicatorWrite, request: Request) -> dict[str, object]:
    try:
        result = await _service(request).create(_owner(request), value)
        _audit(request, "indicator.definition.created", indicator_id=result.id, revision=result.revision)
        return result.model_dump(mode="json", by_alias=True)
    except Exception as exc:
        _audit(request, "indicator.definition.created", result=str(exc.args[0] if exc.args else type(exc).__name__))
        _raise(exc)


@router.get("/{indicator_id}")
async def get_indicator(indicator_id: str, request: Request, mark_loaded: bool = Query(default=False, alias="markLoaded")) -> dict[str, object]:
    try:
        result = await _service(request).get(_owner(request), indicator_id, mark_loaded=mark_loaded)
        return result.model_dump(mode="json", by_alias=True)
    except Exception as exc:
        _raise(exc)


@router.put("/{indicator_id}")
async def update_indicator(indicator_id: str, value: IndicatorWrite, request: Request, if_match: str = Header(alias="If-Match")) -> dict[str, object]:
    try:
        result = await _service(request).update(_owner(request), indicator_id, value, _revision(if_match))
        _audit(request, "indicator.definition.updated", indicator_id=result.id, revision=result.revision)
        return result.model_dump(mode="json", by_alias=True)
    except Exception as exc:
        _audit(request, "indicator.definition.updated", indicator_id=indicator_id, result=str(exc.args[0] if exc.args else type(exc).__name__))
        _raise(exc)


@router.delete("/{indicator_id}", status_code=204)
async def delete_indicator(indicator_id: str, request: Request) -> Response:
    try:
        await _service(request).delete(_owner(request), indicator_id)
        _audit(request, "indicator.definition.deleted", indicator_id=indicator_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except Exception as exc:
        _audit(request, "indicator.definition.deleted", indicator_id=indicator_id, result=str(exc.args[0] if exc.args else type(exc).__name__))
        _raise(exc)


# The frontend proxy strips /api; direct backend clients retain the original URL.
compat_router.include_router(router)
