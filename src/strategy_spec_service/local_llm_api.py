"""Local single-provider LLM configuration endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from .local_llm import (
    LocalLlmRunRequest,
    LocalLlmService,
)

router = APIRouter(prefix="/spec/llm/provider", tags=["strategy-spec-llm"])


def _service(request: Request) -> LocalLlmService:
    service = getattr(request.app.state, "local_llm_service", None)
    if not isinstance(service, LocalLlmService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Local LLM provider storage is unavailable",
        )
    return service


@router.api_route("", methods=["GET", "PUT", "DELETE"])
@router.post("/test")
async def settings_moved(request: Request):
    # Browser compatibility is provided by backend's existing /spec proxy.
    # The optional SPEC process must not be a second settings writer.
    raise HTTPException(
        409 if request.method == "DELETE" else 410,
        detail={"code": "AI_PROVIDER_REQUIRED" if request.method == "DELETE" else "AI_SETTINGS_MOVED_TO_BACKEND",
                "settingsPath": "/api/ai/provider"},
    )


@router.post("/run")
async def run_once(payload: LocalLlmRunRequest, request: Request) -> dict[str, object]:
    result = await _service(request).run(
        module=payload.module,
        variables=payload.variables,
        template_id=payload.template_id,
        request_id=payload.request_id,
    )
    return {
        "ok": result.ok,
        "text": result.text,
        "json": result.json_payload,
        "error": result.error,
        "duration_ms": result.duration_ms,
        "model": result.model,
        "log_id": None,
    }


__all__ = ["router"]
