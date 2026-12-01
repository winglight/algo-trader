"""Core AI settings; optional business services do not own this configuration."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError,Field
from ati_shared_sdk.common.copilot_assessments import AssessmentRepository,AssessmentPolicy,AssessmentError

from ati_shared_sdk.common.http_security import get_current_user
from src.ai_provider.provider import LocalLlmProviderWrite, LocalLlmService, ProviderRevisionConflict

router = APIRouter(tags=["ai-provider"])


class AssessmentPolicyWrite(AssessmentPolicy):
    expected_revision:int=Field(alias='expectedRevision',ge=0)


@router.api_route('/ai/assessment-policy',methods=['GET','PUT'])
@router.api_route('/api/ai/assessment-policy',methods=['GET','PUT'],include_in_schema=False)
async def assessment_policy(request:Request,user=Depends(get_current_user)):
    if 'admin' not in user.roles:raise HTTPException(403,'admin role required')
    instance=service(request)
    factory=getattr(getattr(instance,'_store',None),'session_factory',None)
    if factory is None:raise HTTPException(503,detail={'code':'AI_STORAGE_UNAVAILABLE'})
    repository=AssessmentRepository(factory)
    try:
        if request.method=='GET':return JSONResponse((await repository.policy()).model_dump(by_alias=True),headers={'Cache-Control':'no-store'})
        raw=await request.body()
        if len(raw)>4096:raise HTTPException(413,detail={'code':'COPILOT_ASSESSMENT_POLICY_INVALID'})
        try:value=AssessmentPolicyWrite.model_validate_json(raw)
        except ValidationError:raise HTTPException(422,detail={'code':'COPILOT_ASSESSMENT_POLICY_INVALID'}) from None
        if value.mode!='OFF':
            from .copilot import enabled
            from src.server.optional_products import require_product
            if not enabled():raise HTTPException(409,detail={'code':'COPILOT_DISABLED'})
            await require_product(request,'copilot')
            if (await instance.provider()).get('configState')!='configured':raise HTTPException(409,detail={'code':'AI_PROVIDER_SETUP_REQUIRED'})
        # Disabling remains available after product revocation or uninstall.
        saved=await repository.save_policy(AssessmentPolicy.model_validate(value.model_dump(exclude={'expected_revision','revision'})),value.expected_revision)
        result=saved.model_dump(by_alias=True)
        hub=getattr(request.app.state,'websocket_hub',None)
        if hub is not None:await hub.broadcast('ai.assessment-policy.changed',result)
        return JSONResponse(result,headers={'Cache-Control':'no-store'})
    except AssessmentError as error:raise HTTPException(409,detail={'code':error.code}) from None


def service(request: Request) -> LocalLlmService:
    instance = getattr(request.app.state, "ai_provider_service", None)
    if instance is None:
        raise HTTPException(503, detail={"code": "AI_STORAGE_UNAVAILABLE"})
    return instance


async def provider_request(request: Request, user, suffix: str = ""):
    if "admin" not in user.roles:
        raise HTTPException(403, "admin role required")
    instance = service(request)
    headers = {"Cache-Control": "no-store"}
    if request.method == "GET" and not suffix:
        return JSONResponse(await instance.provider(), headers=headers)
    if request.method == "DELETE" and not suffix:
        raise HTTPException(409, detail={"code": "AI_PROVIDER_REQUIRED", "message": "Replace the provider instead of deleting it."})
    if (request.method == "PUT" and not suffix) or (request.method == "POST" and suffix == "test"):
        body = await request.body()
        try:
            value = LocalLlmProviderWrite.model_validate_json(body) if body else None
        except ValidationError:
            # Validation details can contain the supplied API credential.
            raise HTTPException(422, "Invalid AI provider configuration") from None
        if request.method == "PUT":
            if value is None or not value.enabled or not value.base_url or not value.model:
                raise HTTPException(422, "An enabled provider with endpoint and model is required")
            try:
                result = await instance.save_provider(value)
            except ProviderRevisionConflict:
                raise HTTPException(409, detail={"code": "AI_PROVIDER_REVISION_CONFLICT"}) from None
            hub = getattr(request.app.state, "websocket_hub", None)
            if hub is not None:
                await hub.broadcast("ai.provider.changed", result)
        else:
            result = await instance.test_provider(value)
        return JSONResponse(result, headers=headers)
    raise HTTPException(404, "Not found")


@router.api_route("/ai/provider", methods=["GET", "PUT", "DELETE"])
@router.api_route("/api/ai/provider", methods=["GET", "PUT", "DELETE"], include_in_schema=False)
async def provider(request: Request, user=Depends(get_current_user)):
    return await provider_request(request, user)


@router.post("/ai/provider/test")
@router.post("/api/ai/provider/test", include_in_schema=False)
async def test_provider(request: Request, user=Depends(get_current_user)):
    return await provider_request(request, user, "test")


@router.post("/internal/ai/inference")
async def inference(request: Request):
    """Service credentials only: browser JWTs never authorize inference here."""
    import os
    from ati_shared_sdk.common.options.service_auth import OptionServiceAuth
    from ati_shared_sdk.common.options.errors import OptionDomainError
    from src.ai_provider.provider import LocalLlmRunRequest

    try:
        principal = OptionServiceAuth.from_json(os.environ.get("ATI_OPTIONS_SERVICE_TOKENS")).authenticate(
            request.headers.get("authorization"), allowed=frozenset({"options", "copilot"})
        )
    except OptionDomainError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code}) from None
    claims = None
    from src.server.optional_products import require_product
    product_claims = await require_product(request, principal)
    if principal == "copilot":
        claims = product_claims
    try:
        payload = LocalLlmRunRequest.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(422, "Invalid inference request") from None
    if claims is not None:
        fields = ('installationId','environmentId','tenantId','userId','leaseId','bindingGeneration')
        if payload.product_binding != {field:claims.get(field) for field in fields}:
            raise HTTPException(403,detail={'code':'PRODUCT_GRANT_BINDING_CHANGED'})
    instance=service(request)
    snapshot=await instance._store.get() if isinstance(instance,LocalLlmService) else None
    result = await instance.run(
        module=payload.module, variables=payload.variables,
        template_id=payload.template_id, request_id=payload.request_id,
        _provider=snapshot,
        **({'_binding':payload.product_binding} if isinstance(instance,LocalLlmService) else {}),
    )
    return JSONResponse({
        "ok": result.ok, "text": result.text, "json": result.json_payload,
        "error": result.error, "duration_ms": result.duration_ms, "usage": getattr(result, "token_usage", None),
        "model": result.model, "log_id": None,
        "providerVersion": snapshot.config_digest if snapshot else None,
        "providerRevision": snapshot.revision if snapshot else None,
    }, headers={"Cache-Control": "no-store"})
