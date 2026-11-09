"""Immutable-revision Screener Definition and compiler routes."""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request

from ..compiler import (
    CompiledScreenerPlan,
    ScreenerCompileError,
    ScreenerDefinition,
)
from ..service import ScreenersService


router = APIRouter(prefix="/screeners/definitions", tags=["screeners-definitions"])
LOGGER = logging.getLogger(__name__)


def _service(request: Request) -> ScreenersService:
    service = getattr(request.app.state, "screeners_service", None)
    if not isinstance(service, ScreenersService):
        raise HTTPException(
            status_code=503, detail={"code": "screeners_service_unavailable"}
        )
    return service


def _actor(value: str) -> str:
    actor = value.strip()
    if not actor:
        raise HTTPException(status_code=422, detail={"code": "screener_actor_required"})
    return actor


def _expected_revision(value: str) -> int:
    normalized = value.strip().strip('"')
    try:
        revision = int(normalized)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail={"code": "screener_if_match_invalid"}
        ) from exc
    if revision < 1:
        raise HTTPException(
            status_code=422, detail={"code": "screener_if_match_invalid"}
        )
    return revision


def _raise_domain_error(exc: Exception) -> None:
    code = _error_code(exc)
    if code == "screener_definition_not_found":
        status = 404
    elif code in {
        "screener_revision_conflict",
        "screener_adapter_binding_immutable",
        "screener_definition_exists",
    }:
        status = 409
    elif code == "screeners_database_unavailable":
        status = 503
    elif code == "screener_definition_invalid":
        status = 422
    else:
        status = 422 if _is_domain_code(code) else 500
        if status == 500:
            LOGGER.exception(
                "Unexpected Screener definition request failure",
                extra={"original_error_type": type(exc).__name__},
            )
            code = "screeners_request_failed"
    raise HTTPException(
        status_code=status,
        detail={"code": code, "path": getattr(exc, "path", None)},
    ) from exc


def _error_code(exc: Exception) -> str:
    explicit = getattr(exc, "code", None)
    if explicit:
        return str(explicit)
    if isinstance(exc, KeyError) and exc.args:
        return str(exc.args[0])
    return str(exc)


def _is_domain_code(code: str) -> bool:
    return code.startswith(("screener_", "screeners_", "derived_feature_"))


@router.get("")
async def list_definitions(request: Request) -> dict[str, object]:
    try:
        return {"items": await _service(request).definitions()}
    except Exception as exc:  # noqa: BLE001 - centralized stable domain mapping
        _raise_domain_error(exc)


@router.get("/{screener_id}")
async def get_definition(
    screener_id: str, request: Request,
    view: Literal["full", "conditions"] = Query(default="full"),
) -> dict[str, object]:
    try:
        record = await _service(request).definition(screener_id)
        if view == "conditions":
            definition = record.get("definition", record)
            return {"filters": [
                {key: value for key, value in item.items()
                 if key in {"fieldKey", "operator", "op", "value"}}
                for item in definition.get("filters", [])
            ]}
        return record
    except Exception as exc:  # noqa: BLE001 - centralized stable domain mapping
        _raise_domain_error(exc)


@router.post("", status_code=201)
async def create_definition(
    definition: ScreenerDefinition,
    request: Request,
    actor_id: str = Header(alias="X-Actor-ID", min_length=1, max_length=191),
) -> dict[str, object]:
    try:
        return await _service(request).create_definition(
            definition, actor=_actor(actor_id)
        )
    except Exception as exc:  # noqa: BLE001 - centralized stable domain mapping
        _raise_domain_error(exc)


@router.patch("/{screener_id}")
async def update_definition(
    screener_id: str,
    definition: ScreenerDefinition,
    request: Request,
    if_match: str = Header(alias="If-Match"),
    actor_id: str = Header(alias="X-Actor-ID", min_length=1, max_length=191),
) -> dict[str, object]:
    if screener_id != definition.id:
        raise HTTPException(
            status_code=422, detail={"code": "screener_definition_id_mismatch"}
        )
    try:
        return await _service(request).update_definition(
            definition,
            expected_revision=_expected_revision(if_match),
            actor=_actor(actor_id),
        )
    except Exception as exc:  # noqa: BLE001 - centralized stable domain mapping
        _raise_domain_error(exc)


@router.post("/{screener_id}/compile", response_model=CompiledScreenerPlan)
async def compile_definition(
    screener_id: str,
    request: Request,
    for_start: bool = Query(default=False, alias="forStart"),
) -> CompiledScreenerPlan:
    try:
        return await _service(request).compile_definition(
            screener_id, for_start=for_start
        )
    except (ScreenerCompileError, KeyError, RuntimeError, ValueError) as exc:
        _raise_domain_error(exc)
