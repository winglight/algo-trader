"""V1 unified Definition preset routes."""

from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Request

from ..presets import SmallCapHodPresetRequest
from ..service import ScreenersService


router = APIRouter(prefix="/screeners/presets", tags=["screeners-presets"])


@router.post("/small-cap-hod", status_code=201)
async def create_small_cap_hod_preset(
    payload: SmallCapHodPresetRequest,
    request: Request,
    actor_id: str = Header(alias="X-Actor-ID", min_length=1, max_length=191),
) -> dict[str, object]:
    service = getattr(request.app.state, "screeners_service", None)
    if not isinstance(service, ScreenersService):
        raise HTTPException(
            status_code=503, detail={"code": "screeners_service_unavailable"}
        )
    try:
        return await service.create_small_cap_hod_preset(
            payload, actor=actor_id.strip()
        )
    except Exception as exc:  # noqa: BLE001 - stable domain error envelope
        explicit = getattr(exc, "code", None)
        code = str(explicit or str(exc))
        if not code.startswith(("screener_", "screeners_", "derived_feature_")):
            code = "screeners_request_failed"
        status = (
            500
            if code == "screeners_request_failed"
            else 409
            if code == "screener_definition_exists"
            else 503
            if code.endswith(("unavailable", "stale"))
            else 422
        )
        raise HTTPException(status_code=status, detail={"code": code}) from exc


__all__ = ["router"]
