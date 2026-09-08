"""Local single-provider LLM configuration endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status

from .local_llm import (
    LocalLlmProviderStatus,
    LocalLlmProviderTestResult,
    LocalLlmProviderWrite,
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


@router.get("", response_model=LocalLlmProviderStatus)
async def get_provider(request: Request) -> LocalLlmProviderStatus:
    return LocalLlmProviderStatus.model_validate(await _service(request).provider())


@router.put("", response_model=LocalLlmProviderStatus)
async def save_provider(
    payload: LocalLlmProviderWrite,
    request: Request,
) -> LocalLlmProviderStatus:
    return LocalLlmProviderStatus.model_validate(
        await _service(request).save_provider(payload)
    )


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def clear_provider(request: Request) -> Response:
    await _service(request).clear_provider()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/test", response_model=LocalLlmProviderTestResult)
async def test_provider(
    request: Request,
    payload: LocalLlmProviderWrite | None = None,
) -> LocalLlmProviderTestResult:
    return LocalLlmProviderTestResult.model_validate(
        await _service(request).test_provider(payload)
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
