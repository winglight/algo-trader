"""API routes for the Strategy Studio service."""

from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import ValidationError

from src.common.schemas import StrategySpecDocument
from src.common.discovery import ServiceDiscoveryError, build_service_url
from .schemas import (
    StrategyStudioBindingUpdateRequest,
    StrategyStudioBlueprintResponse,
    StrategyStudioNodeRegistryResponse,
    StrategyStudioNodeDebugRunRequest,
    StrategyStudioStageJobRequest,
    StrategyStudioStageJobStatusResponse,
    StrategyStudioWorkflowCreateRequest,
    StrategyStudioWorkflowDetailResponse,
    StrategyStudioWorkflowListResponse,
    StrategyStudioWorkflowVersionListResponse,
    StrategyStudioWorkflowBindingResolutionResponse,
    StrategyStudioWorkspaceCreateRequest,
    StrategyStudioWorkspaceListResponse,
    StrategyStudioOptionsCapabilityResponse,
    StrategyStudioSignalPublishRequest,
    StrategyStudioSignalPublishResponse,
    StrategyStudioStageRunRequest,
    StrategyStudioStageRunResponse,
    StrategyStudioStrategyDraftRequest,
    StrategyStudioStrategyDraftResponse,
    StrategyStudioStrategySpecDeployRequest,
    StrategyStudioStrategySpecDeployResponse,
    StrategyStudioSpecDeploymentListResponse,
    StrategyStudioReleasePackageListResponse,
    StrategyStudioReleasePackageDetailResponse,
    StrategyStudioReleaseCompareResponse,
    StrategyStudioReleaseVersionListResponse,
    StrategyStudioReleaseVersionSummary,
    StrategyStudioSpecSummaryResponse,
    StrategyStudioStrategySpecValidateRequest,
    StrategyStudioStrategySpecValidateResponse,
    StrategyStudioWorkflowRunRequest,
    StrategyStudioWorkflowRunResponse,
    StrategyStudioWorkflowRunState,
    StrategyStudioWorkflowRunListResponse,
    StrategyStudioWorkflowNodeRun,
    StrategyStudioWorkflowNodeRunListResponse,
    StrategyStudioArtifactPreviewResponse,
    StrategyStudioArtifactPageResponse,
    StrategyStudioArtifactChartResponse,
    StrategyStudioCompatibilityCheckRequest,
    StrategyStudioCompatibilityCheckResponse,
    StrategyStudioRuntimeSummaryResponse,
    StrategyStudioRuntimeProfileListResponse,
    StrategyStudioWorkflowMetadataUpdateRequest,
    StrategyStudioWorkflowUpdateRequest,
    StrategyStudioWorkflowValidateRequest,
    StrategyStudioWorkflowValidateResponse,
    StrategyStudioPresetDetailResponse,
    StrategyStudioPresetImportRequest,
    StrategyStudioPresetImportResponse,
    StrategyStudioPresetInstallRequest,
    StrategyStudioPresetListResponse,
    StrategyStudioPresetVersionListResponse,
    StrategyStudioPresetValidateRequest,
    StrategyStudioPresetValidateResponse,
    StrategyStudioWorkflowFromPresetRequest,
    StrategyStudioWorkflowFromPresetResponse,
    StrategyStudioWorkflowSyncPresetRequest,
    StrategyStudioWorkflowSyncPresetResponse,
    StrategyStudioEffectiveRuntimePreviewRequest,
    StrategyStudioEffectiveRuntimePreviewResponse,
    StrategyStudioRiskEEValidateRequest,
    StrategyStudioRiskEEValidateResponse,
    StrategyStudioSpecMigrationRequest,
    StrategyStudioSpecMigrationResponse,
    StrategyStudioSpecTemplateListResponse,
    StrategyStudioWorkspaceResponse,
    StrategyStudioWorkspaceUpdateRequest,
)
from .service import StrategyStudioService

router = APIRouter(tags=["strategy-studio"])


def _get_service(request: Request) -> StrategyStudioService:
    service = getattr(request.app.state, "strategy_studio_service", None)
    if not isinstance(service, StrategyStudioService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Studio service unavailable",
        )
    return service


def _absolute_url(request: Request, path: str) -> str:
    return str(request.base_url).rstrip("/") + path


async def _resolve_upstream_base_url(request: Request, service_names: tuple[str, ...]) -> str:
    discovery = getattr(request.app.state, "service_discovery", None)
    if discovery is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service discovery is unavailable",
        )
    last_error: str | None = None
    for name in service_names:
        try:
            instance = await discovery.get_service(name)
        except ServiceDiscoveryError as exc:
            last_error = str(exc)
            continue
        if instance is not None:
            resolved = build_service_url(instance)
            if resolved:
                return resolved.rstrip("/")
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=last_error or f"Unable to resolve upstream service: {service_names}",
    )


async def _proxy_upstream_request(
    request: Request,
    *,
    service_names: tuple[str, ...],
    upstream_path: str,
) -> Response:
    base_url = await _resolve_upstream_base_url(request, service_names)
    payload = await request.body()
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() in {"content-type", "accept", "x-request-id"}
    }
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
            response = await client.request(
                request.method,
                upstream_path,
                params=request.query_params,
                content=payload,
                headers=headers or None,
            )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc).strip() or f"Upstream request failed: {base_url}{upstream_path}",
        ) from exc
    content_type = response.headers.get("content-type")
    response_headers = {"content-type": content_type} if content_type else None
    return Response(content=response.content, status_code=response.status_code, headers=response_headers)


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.api_route("/agents/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_agents(path: str, request: Request) -> Response:
    normalized = path.strip("/")
    upstream_path = f"/agents/{normalized}" if normalized else "/agents"
    return await _proxy_upstream_request(
        request,
        service_names=("agents", "agents-service"),
        upstream_path=upstream_path,
    )


@router.api_route("/agents", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_agents_root(request: Request) -> Response:
    return await _proxy_upstream_request(
        request,
        service_names=("agents", "agents-service"),
        upstream_path="/agents",
    )


@router.get("/risk/spec-summary")
async def proxy_risk_spec_summary(request: Request) -> Response:
    return await _proxy_upstream_request(
        request,
        service_names=("risk", "risk-service"),
        upstream_path="/risk/spec-summary",
    )


@router.get("/sim/templates")
async def proxy_sim_templates(request: Request) -> Response:
    return await _proxy_upstream_request(
        request,
        service_names=("simulation", "sim", "simulation-service"),
        upstream_path="/sim/templates",
    )


@router.get(
    "/strategy-studio/workflows",
    response_model=StrategyStudioWorkflowListResponse,
)
async def list_workflows(request: Request) -> StrategyStudioWorkflowListResponse:
    return _get_service(request).list_workflows()


@router.post(
    "/strategy-studio/workflows",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def create_workflow(
    request: Request,
    payload: Any = None,
) -> StrategyStudioWorkflowDetailResponse:
    candidate_payload = payload
    if candidate_payload is None:
        try:
            candidate_payload = await request.json()
        except Exception:
            candidate_payload = {}
    if isinstance(candidate_payload, str):
        text = candidate_payload.strip()
        if not text:
            candidate_payload = {}
        else:
            try:
                candidate_payload = json.loads(text)
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Invalid JSON payload for workflow creation",
                ) from exc
    try:
        normalized = StrategyStudioWorkflowCreateRequest.model_validate(candidate_payload or {})
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(include_url=False),
        ) from exc
    return await _get_service(request).create_workflow(
        name=normalized.name,
        description=normalized.description,
        category=normalized.category,
        clone_from_workflow_id=normalized.clone_from_workflow_id,
    )


@router.get(
    "/strategy-studio/workflows/{workflow_id}",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def get_workflow(
    workflow_id: str,
    request: Request,
    include_runs: bool = False,
) -> StrategyStudioWorkflowDetailResponse:
    try:
        return await _get_service(request).get_workflow_detail(workflow_id, include_runs=include_runs)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.get(
    "/strategy-studio/workflows/{workflow_id}/versions",
    response_model=StrategyStudioWorkflowVersionListResponse,
)
async def list_workflow_versions(
    workflow_id: str,
    request: Request,
    page: int = 1,
    page_size: int = 10,
    exclude_synced: bool = True,
) -> StrategyStudioWorkflowVersionListResponse:
    try:
        return await _get_service(request).list_workflow_versions(
            workflow_id,
            page=page,
            page_size=page_size,
            exclude_synced=exclude_synced,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.get(
    "/strategy-studio/workflows/{workflow_id}/versions/{version}",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def get_workflow_version(
    workflow_id: str,
    version: int,
    request: Request,
) -> StrategyStudioWorkflowDetailResponse:
    try:
        return await _get_service(request).get_workflow_version_detail(workflow_id, version)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow version not found") from exc


@router.post(
    "/strategy-studio/workflows/{workflow_id}/versions/{version}/activate",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def activate_workflow_version(
    workflow_id: str,
    version: int,
    request: Request,
) -> StrategyStudioWorkflowDetailResponse:
    try:
        return await _get_service(request).activate_workflow_version(workflow_id, version)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow version not found") from exc


@router.get(
    "/strategy-studio/workflows/{workflow_id}/binding",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def get_workflow_binding(
    workflow_id: str,
    request: Request,
) -> StrategyStudioWorkflowDetailResponse:
    try:
        return _get_service(request).get_workflow_binding(workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.put(
    "/strategy-studio/workflows/{workflow_id}/metadata",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def update_workflow_metadata(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowMetadataUpdateRequest,
) -> StrategyStudioWorkflowDetailResponse:
    workflow = payload.workflow.model_copy(deep=True)
    workflow.workflow_id = workflow_id
    try:
        return await _get_service(request).update_workflow_metadata(
            workflow,
            source_workspace_id=payload.source_workspace_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.put(
    "/strategy-studio/workflows/{workflow_id}",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def save_workflow(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowUpdateRequest,
) -> StrategyStudioWorkflowDetailResponse:
    workflow = payload.workflow.model_copy(deep=True)
    workflow.workflow_id = workflow_id
    try:
        return await _get_service(request).save_workflow(
            workflow,
            source_workspace_id=payload.source_workspace_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.post(
    "/strategy-studio/workflows/{workflow_id}/binding",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def update_workflow_binding(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioBindingUpdateRequest,
) -> StrategyStudioWorkflowDetailResponse:
    try:
        return await _get_service(request).update_workflow_binding(workflow_id, payload.binding)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/workflows/{workflow_id}/validate",
    response_model=StrategyStudioWorkflowValidateResponse,
)
async def validate_workflow_by_id(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowValidateRequest,
) -> StrategyStudioWorkflowValidateResponse:
    scoped_payload = payload.model_copy(deep=True)
    scoped_payload.workflow_id = workflow_id
    return _get_service(request).validate_workflow(scoped_payload)


@router.post(
    "/strategy-studio/spec/validate",
    response_model=StrategyStudioStrategySpecValidateResponse,
)
async def validate_strategy_spec(
    request: Request,
    payload: StrategyStudioStrategySpecValidateRequest,
) -> StrategyStudioStrategySpecValidateResponse:
    return _get_service(request).validate_strategy_spec(payload)


@router.get(
    "/strategy-studio/spec-templates/risk",
    response_model=StrategyStudioSpecTemplateListResponse,
)
async def list_risk_spec_templates(request: Request) -> StrategyStudioSpecTemplateListResponse:
    return _get_service(request).list_spec_templates("risk")


@router.get(
    "/strategy-studio/spec-templates/ee",
    response_model=StrategyStudioSpecTemplateListResponse,
)
async def list_ee_spec_templates(request: Request) -> StrategyStudioSpecTemplateListResponse:
    return _get_service(request).list_spec_templates("ee")


@router.post(
    "/strategy-studio/specs/validate-risk-ee",
    response_model=StrategyStudioRiskEEValidateResponse,
)
async def validate_risk_ee_spec(
    request: Request,
    payload: StrategyStudioRiskEEValidateRequest,
) -> StrategyStudioRiskEEValidateResponse:
    try:
        return _get_service(request).validate_risk_ee_spec(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace or workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/specs/preview-effective-runtime",
    response_model=StrategyStudioEffectiveRuntimePreviewResponse,
)
async def preview_effective_runtime(
    request: Request,
    payload: StrategyStudioEffectiveRuntimePreviewRequest,
) -> StrategyStudioEffectiveRuntimePreviewResponse:
    try:
        return _get_service(request).preview_effective_runtime(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace or workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/spec",
    response_model=StrategySpecDocument,
)
async def get_strategy_spec_document(
    request: Request,
    workspace_id: str | None = None,
    workflow_id: str | None = None,
) -> StrategySpecDocument:
    try:
        return _get_service(request).get_strategy_spec_document(
            workspace_id=workspace_id,
            workflow_id=workflow_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace or workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/spec/summary",
    response_model=StrategyStudioSpecSummaryResponse,
)
async def get_strategy_spec_summary(
    request: Request,
    workspace_id: str | None = None,
    workflow_id: str | None = None,
) -> StrategyStudioSpecSummaryResponse:
    try:
        return _get_service(request).get_strategy_spec_summary(
            workspace_id=workspace_id,
            workflow_id=workflow_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace or workflow not found") from exc


@router.get(
    "/strategy-studio/spec/deployments",
    response_model=StrategyStudioSpecDeploymentListResponse,
)
async def list_strategy_spec_deployments(
    request: Request,
    workspace_id: str | None = None,
    workflow_id: str | None = None,
) -> StrategyStudioSpecDeploymentListResponse:
    try:
        return _get_service(request).list_spec_deployments(
            workspace_id=workspace_id,
            workflow_id=workflow_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found") from exc


@router.post(
    "/strategy-studio/spec/deploy",
    response_model=StrategyStudioStrategySpecDeployResponse,
)
async def deploy_strategy_spec(
    request: Request,
    payload: StrategyStudioStrategySpecDeployRequest,
) -> StrategyStudioStrategySpecDeployResponse:
    try:
        return await _get_service(request).deploy_strategy_spec(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace or workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/runtime/profiles",
    response_model=StrategyStudioRuntimeProfileListResponse,
)
async def list_runtime_profiles(request: Request) -> StrategyStudioRuntimeProfileListResponse:
    return _get_service(request).list_runtime_profiles()


@router.post(
    "/strategy-studio/spec/compatibility-check",
    response_model=StrategyStudioCompatibilityCheckResponse,
)
async def check_runtime_compatibility(
    request: Request,
    payload: StrategyStudioCompatibilityCheckRequest,
) -> StrategyStudioCompatibilityCheckResponse:
    try:
        return _get_service(request).check_runtime_compatibility(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Runtime profile or workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/studio/releases/packages",
    response_model=StrategyStudioReleasePackageListResponse,
)
async def list_release_packages(request: Request) -> StrategyStudioReleasePackageListResponse:
    return _get_service(request).list_release_packages()


@router.get(
    "/studio/releases/packages/{package_key}",
    response_model=StrategyStudioReleasePackageDetailResponse,
)
async def get_release_package(
    package_key: str,
    request: Request,
) -> StrategyStudioReleasePackageDetailResponse:
    try:
        item = _get_service(request).get_release_package(package_key)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Release package not found") from exc
    path = f"/studio/releases/packages/{package_key}/versions/{item.latest_version.version_label}/bundle"
    item.latest_version.download_url = _absolute_url(request, path)
    item.latest_version.bundle_download_url = item.latest_version.download_url
    return item


@router.get(
    "/studio/releases/packages/{package_key}/versions",
    response_model=StrategyStudioReleaseVersionListResponse,
)
async def list_release_versions(
    package_key: str,
    request: Request,
) -> StrategyStudioReleaseVersionListResponse:
    try:
        response = _get_service(request).list_release_versions(package_key)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Release package not found") from exc
    for item in response.items:
        path = f"/studio/releases/packages/{package_key}/versions/{item.version_label}/bundle"
        item.download_url = _absolute_url(request, path)
        item.bundle_download_url = item.download_url
    return response


@router.get(
    "/studio/releases/packages/{package_key}/versions/latest",
    response_model=StrategyStudioReleaseVersionSummary,
)
async def get_latest_release_version(
    package_key: str,
    request: Request,
) -> StrategyStudioReleaseVersionSummary:
    try:
        item = _get_service(request).get_release_version(package_key)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Release package not found") from exc
    path = f"/studio/releases/packages/{package_key}/versions/{item.version_label}/bundle"
    item.download_url = _absolute_url(request, path)
    item.bundle_download_url = item.download_url
    return item


@router.get(
    "/studio/releases/packages/{package_key}/versions/{version_label}",
    response_model=StrategyStudioReleaseVersionSummary,
)
async def get_release_version(
    package_key: str,
    version_label: str,
    request: Request,
) -> StrategyStudioReleaseVersionSummary:
    try:
        item = _get_service(request).get_release_version(package_key, version_label=version_label)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Release version not found") from exc
    path = f"/studio/releases/packages/{package_key}/versions/{item.version_label}/bundle"
    item.download_url = _absolute_url(request, path)
    item.bundle_download_url = item.download_url
    return item


@router.get("/studio/releases/packages/{package_key}/versions/{version_label}/bundle")
async def download_release_bundle(
    package_key: str,
    version_label: str,
    request: Request,
    download: bool = False,
) -> dict[str, Any]:
    try:
        bundle = _get_service(request).get_release_bundle(package_key, version_label)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Release version not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if download:
        filename = f"{package_key}-{version_label}.bundle.json"
        return Response(
            content=bundle.model_dump_json(by_alias=True, indent=2),
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )
    return {"bundle": bundle.model_dump(by_alias=True, mode="json")}


@router.get(
    "/studio/releases/packages/{package_key}/compare",
    response_model=StrategyStudioReleaseCompareResponse,
)
async def compare_release_versions(
    package_key: str,
    left_version_label: str,
    right_version_label: str,
    request: Request,
) -> StrategyStudioReleaseCompareResponse:
    try:
        return _get_service(request).compare_release_versions(
            package_key,
            left_version_label,
            right_version_label,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Release version not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/runtime/summary",
    response_model=StrategyStudioRuntimeSummaryResponse,
)
async def get_runtime_summary(
    request: Request,
    workspace_id: str | None = None,
    workflow_id: str | None = None,
) -> StrategyStudioRuntimeSummaryResponse:
    try:
        return _get_service(request).get_runtime_summary(
            workspace_id=workspace_id,
            workflow_id=workflow_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace or workflow not found") from exc


@router.post(
    "/strategy-studio/workflows/{workflow_id}/run",
    response_model=StrategyStudioWorkflowRunResponse,
)
async def run_workflow_by_id(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowRunRequest,
) -> StrategyStudioWorkflowRunResponse:
    scoped_payload = payload.model_copy(deep=True)
    scoped_payload.workflow_id = workflow_id
    return await _get_service(request).run_workflow(scoped_payload)


@router.post(
    "/strategy-studio/workflows/{workflow_id}/run-async",
    response_model=StrategyStudioWorkflowRunResponse,
)
async def run_workflow_by_id_async(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowRunRequest,
) -> StrategyStudioWorkflowRunResponse:
    scoped_payload = payload.model_copy(deep=True)
    scoped_payload.workflow_id = workflow_id
    scoped_payload.async_mode = True
    return await _get_service(request).run_workflow(scoped_payload)


@router.delete("/strategy-studio/workflows/{workflow_id}")
async def delete_workflow(
    workflow_id: str,
    request: Request,
) -> dict[str, bool]:
    deleted = await _get_service(request).delete_workflow(workflow_id)
    return {"deleted": deleted}


@router.get(
    "/strategy-studio/workspaces",
    response_model=StrategyStudioWorkspaceListResponse,
)
async def list_workspaces(request: Request) -> StrategyStudioWorkspaceListResponse:
    return _get_service(request).list_workspaces()


@router.post(
    "/strategy-studio/workspaces",
    response_model=StrategyStudioWorkspaceResponse,
)
async def create_workspace(
    request: Request,
    payload: StrategyStudioWorkspaceCreateRequest,
) -> StrategyStudioWorkspaceResponse:
    return await _get_service(request).create_workspace(
        name=payload.name,
        strategy_name=payload.strategy_name,
    )


@router.get(
    "/strategy-studio/workspace",
    response_model=StrategyStudioWorkspaceResponse,
)
async def get_workspace(request: Request) -> StrategyStudioWorkspaceResponse:
    return _get_service(request).get_workspace()


@router.put(
    "/strategy-studio/workspace",
    response_model=StrategyStudioWorkspaceResponse,
)
async def save_workspace(
    request: Request,
    payload: StrategyStudioWorkspaceUpdateRequest,
) -> StrategyStudioWorkspaceResponse:
    return await _get_service(request).save_workspace(payload.workspace)


@router.get(
    "/strategy-studio/workspaces/{workspace_id}",
    response_model=StrategyStudioWorkspaceResponse,
)
async def get_workspace_by_id(
    workspace_id: str,
    request: Request,
) -> StrategyStudioWorkspaceResponse:
    return _get_service(request).get_workspace(workspace_id)


@router.put(
    "/strategy-studio/workspaces/{workspace_id}",
    response_model=StrategyStudioWorkspaceResponse,
)
async def save_workspace_by_id(
    workspace_id: str,
    request: Request,
    payload: StrategyStudioWorkspaceUpdateRequest,
) -> StrategyStudioWorkspaceResponse:
    workspace = payload.workspace.model_copy(deep=True)
    workspace.workspace_id = workspace_id
    return await _get_service(request).save_workspace(workspace)


@router.post(
    "/strategy-studio/workspaces/{workspace_id}/select",
    response_model=StrategyStudioWorkspaceResponse,
)
async def select_workspace(
    workspace_id: str,
    request: Request,
) -> StrategyStudioWorkspaceResponse:
    return await _get_service(request).select_workspace(workspace_id)


@router.delete("/strategy-studio/workspaces/{workspace_id}")
async def delete_workspace(
    workspace_id: str,
    request: Request,
) -> dict[str, bool]:
    deleted = await _get_service(request).delete_workspace(workspace_id)
    return {"deleted": deleted}


@router.post(
    "/strategy-studio/workspaces/{workspace_id}/binding",
    response_model=StrategyStudioWorkspaceResponse,
)
async def update_binding(
    workspace_id: str,
    request: Request,
    payload: StrategyStudioBindingUpdateRequest,
) -> StrategyStudioWorkspaceResponse:
    try:
        return await _get_service(request).update_binding(workspace_id, payload.binding)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/blueprints/default",
    response_model=StrategyStudioBlueprintResponse,
)
async def get_default_blueprint(request: Request) -> StrategyStudioBlueprintResponse:
    return _get_service(request).get_blueprint()


@router.get(
    "/strategy-studio/node-registry",
    response_model=StrategyStudioNodeRegistryResponse,
)
async def get_node_registry(request: Request) -> StrategyStudioNodeRegistryResponse:
    return _get_service(request).get_node_registry()


@router.get(
    "/strategy-studio/options/capability",
    response_model=StrategyStudioOptionsCapabilityResponse,
)
async def get_options_capability(request: Request) -> StrategyStudioOptionsCapabilityResponse:
    return await _get_service(request).check_options_capability()


@router.post(
    "/strategy-studio/strategies/draft",
    response_model=StrategyStudioStrategyDraftResponse,
)
async def build_strategy_draft(
    request: Request,
    payload: StrategyStudioStrategyDraftRequest,
) -> StrategyStudioStrategyDraftResponse:
    return _get_service(request).build_strategy_draft(payload.symbol)


@router.post(
    "/strategy-studio/signals/publish",
    response_model=StrategyStudioSignalPublishResponse,
)
async def publish_signal(
    request: Request,
    payload: StrategyStudioSignalPublishRequest,
) -> StrategyStudioSignalPublishResponse:
    try:
        return await _get_service(request).publish_signal(payload)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/stages/run",
    response_model=StrategyStudioStageRunResponse,
)
async def run_stage(
    request: Request,
    payload: StrategyStudioStageRunRequest,
) -> StrategyStudioStageRunResponse:
    return await _get_service(request).run_stage(payload)


@router.post(
    "/strategy-studio/stages/jobs",
    response_model=StrategyStudioStageJobStatusResponse,
)
async def create_stage_job(
    request: Request,
    payload: StrategyStudioStageJobRequest,
) -> StrategyStudioStageJobStatusResponse:
    return await _get_service(request).start_stage_job(payload)


@router.get(
    "/strategy-studio/stages/jobs/{job_id}",
    response_model=StrategyStudioStageJobStatusResponse,
)
async def get_stage_job(
    job_id: str,
    request: Request,
) -> StrategyStudioStageJobStatusResponse:
    try:
        return _get_service(request).get_stage_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stage job not found") from exc


@router.post(
    "/strategy-studio/workflows/validate",
    response_model=StrategyStudioWorkflowValidateResponse,
)
async def validate_workflow(
    request: Request,
    payload: StrategyStudioWorkflowValidateRequest,
) -> StrategyStudioWorkflowValidateResponse:
    return _get_service(request).validate_workflow(payload)


@router.post(
    "/strategy-studio/workflows/run",
    response_model=StrategyStudioWorkflowRunResponse,
)
async def run_workflow(
    request: Request,
    payload: StrategyStudioWorkflowRunRequest,
) -> StrategyStudioWorkflowRunResponse:
    return await _get_service(request).run_workflow(payload)


@router.post(
    "/strategy-studio/workflows/run-async",
    response_model=StrategyStudioWorkflowRunResponse,
)
async def run_workflow_async(
    request: Request,
    payload: StrategyStudioWorkflowRunRequest,
) -> StrategyStudioWorkflowRunResponse:
    scoped_payload = payload.model_copy(deep=True)
    scoped_payload.async_mode = True
    return await _get_service(request).run_workflow(scoped_payload)


@router.post(
    "/strategy-studio/nodes/{node_type}/debug-run",
    response_model=StrategyStudioWorkflowNodeRun,
)
async def debug_run_node(
    node_type: str,
    payload: StrategyStudioNodeDebugRunRequest,
    request: Request,
) -> StrategyStudioWorkflowNodeRun:
    try:
        return await _get_service(request).debug_run_node(node_type, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Node type not found") from exc


@router.post(
    "/strategy-studio/workflows/{workflow_id}/resolve-bindings",
    response_model=StrategyStudioWorkflowBindingResolutionResponse,
)
async def resolve_workflow_bindings(
    workflow_id: str,
    payload: StrategyStudioWorkflowUpdateRequest,
    request: Request,
) -> StrategyStudioWorkflowBindingResolutionResponse:
    try:
        return _get_service(request).resolve_workflow_bindings(workflow_id, inline_workflow=payload.workflow)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.get(
    "/strategy-studio/runs",
    response_model=StrategyStudioWorkflowRunListResponse,
)
async def list_workflow_runs(
    request: Request,
    workflow_id: str | None = None,
) -> StrategyStudioWorkflowRunListResponse:
    return _get_service(request).list_workflow_runs(workflow_id=workflow_id)


@router.get(
    "/strategy-studio/runs/{run_id}",
    response_model=StrategyStudioWorkflowRunState,
)
async def get_workflow_run(
    run_id: str,
    request: Request,
) -> StrategyStudioWorkflowRunState:
    try:
        return _get_service(request).get_workflow_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow run not found") from exc


@router.get(
    "/strategy-studio/runs/{run_id}/nodes",
    response_model=StrategyStudioWorkflowNodeRunListResponse,
)
async def list_workflow_run_nodes(
    run_id: str,
    request: Request,
) -> StrategyStudioWorkflowNodeRunListResponse:
    try:
        return _get_service(request).list_workflow_run_nodes(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow run not found") from exc


@router.get(
    "/strategy-studio/runs/{run_id}/nodes/{node_id}",
    response_model=StrategyStudioWorkflowNodeRun,
)
async def get_workflow_run_node(
    run_id: str,
    node_id: str,
    request: Request,
) -> StrategyStudioWorkflowNodeRun:
    try:
        return _get_service(request).get_workflow_run_node(run_id, node_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow run node not found") from exc


@router.get("/strategy-studio/runs/{run_id}/events")
async def list_workflow_run_events(
    run_id: str,
    request: Request,
) -> dict[str, Any]:
    return _get_service(request).list_workflow_run_events(run_id)


@router.get(
    "/strategy-studio/presets",
    response_model=StrategyStudioPresetListResponse,
)
async def list_presets(request: Request) -> StrategyStudioPresetListResponse:
    return _get_service(request).list_presets()


@router.get(
    "/strategy-studio/presets/{preset_id}",
    response_model=StrategyStudioPresetDetailResponse,
)
async def get_preset(
    preset_id: str,
    request: Request,
) -> StrategyStudioPresetDetailResponse:
    try:
        return _get_service(request).get_preset(preset_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found") from exc


@router.get(
    "/strategy-studio/presets/{preset_id}/versions",
    response_model=StrategyStudioPresetVersionListResponse,
)
async def list_preset_versions(
    preset_id: str,
    request: Request,
    page: int = 1,
    page_size: int = 10,
) -> StrategyStudioPresetVersionListResponse:
    try:
        return _get_service(request).list_preset_versions(preset_id, page=page, page_size=page_size)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found") from exc


@router.get(
    "/strategy-studio/presets/{preset_id}/versions/{revision_number}",
    response_model=StrategyStudioPresetDetailResponse,
)
async def get_preset_version(
    preset_id: str,
    revision_number: int,
    request: Request,
) -> StrategyStudioPresetDetailResponse:
    try:
        return _get_service(request).get_preset_version(preset_id, revision_number)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset version not found") from exc


@router.post(
    "/strategy-studio/presets/validate",
    response_model=StrategyStudioPresetValidateResponse,
)
async def validate_preset(
    request: Request,
    payload: StrategyStudioPresetValidateRequest,
) -> StrategyStudioPresetValidateResponse:
    return _get_service(request).validate_preset(payload)


@router.post(
    "/strategy-studio/presets/import",
    response_model=StrategyStudioPresetImportResponse,
)
async def import_preset(
    request: Request,
    payload: StrategyStudioPresetImportRequest,
) -> StrategyStudioPresetImportResponse:
    try:
        return await _get_service(request).import_preset(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/strategy-studio/presets/{preset_id}")
async def delete_preset(
    preset_id: str,
    request: Request,
) -> dict[str, bool]:
    deleted = await _get_service(request).delete_preset(preset_id)
    return {"deleted": deleted}


@router.put(
    "/strategy-studio/presets/{preset_id}",
    response_model=StrategyStudioPresetImportResponse,
)
async def update_preset(
    preset_id: str,
    request: Request,
    payload: StrategyStudioPresetImportRequest,
) -> StrategyStudioPresetImportResponse:
    try:
        return await _get_service(request).update_preset(preset_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/presets/{preset_id}/install",
    response_model=StrategyStudioWorkflowFromPresetResponse,
)
async def install_preset(
    preset_id: str,
    request: Request,
    payload: StrategyStudioPresetInstallRequest,
) -> StrategyStudioWorkflowFromPresetResponse:
    try:
        return await _get_service(request).install_preset(preset_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found") from exc


@router.post(
    "/strategy-studio/workflows/from-preset",
    response_model=StrategyStudioWorkflowFromPresetResponse,
)
async def create_workflow_from_preset(
    request: Request,
    payload: StrategyStudioWorkflowFromPresetRequest,
) -> StrategyStudioWorkflowFromPresetResponse:
    try:
        return await _get_service(request).create_workflow_from_preset(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found") from exc


@router.post(
    "/strategy-studio/workflows/{workflow_id}/sync-to-preset",
    response_model=StrategyStudioWorkflowSyncPresetResponse,
)
async def sync_workflow_to_preset(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowSyncPresetRequest,
) -> StrategyStudioWorkflowSyncPresetResponse:
    try:
        return await _get_service(request).sync_workflow_to_preset(workflow_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset or workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/workflows/{workflow_id}/migrate-spec-v2",
    response_model=StrategyStudioSpecMigrationResponse,
)
async def migrate_workflow_spec_v2(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioSpecMigrationRequest,
) -> StrategyStudioSpecMigrationResponse:
    try:
        return await _get_service(request).migrate_workflow_spec_v2(workflow_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/presets/{preset_id}/migrate-spec-v2",
    response_model=StrategyStudioSpecMigrationResponse,
)
async def migrate_preset_spec_v2(
    preset_id: str,
    request: Request,
    payload: StrategyStudioSpecMigrationRequest,
) -> StrategyStudioSpecMigrationResponse:
    try:
        return await _get_service(request).migrate_preset_spec_v2(preset_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/artifacts/{artifact_id}/preview",
    response_model=StrategyStudioArtifactPreviewResponse,
)
async def get_artifact_preview(
    artifact_id: str,
    request: Request,
) -> StrategyStudioArtifactPreviewResponse:
    try:
        return _get_service(request).get_artifact_preview(artifact_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Artifact not found") from exc


@router.get(
    "/strategy-studio/artifacts/{artifact_id}/page",
    response_model=StrategyStudioArtifactPageResponse,
)
async def get_artifact_page(
    artifact_id: str,
    request: Request,
    page: int = 1,
    page_size: int = 20,
) -> StrategyStudioArtifactPageResponse:
    try:
        return _get_service(request).get_artifact_page(artifact_id, page=page, page_size=page_size)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Artifact not found") from exc


@router.get(
    "/strategy-studio/artifacts/{artifact_id}/chart",
    response_model=StrategyStudioArtifactChartResponse,
)
async def get_artifact_chart(
    artifact_id: str,
    request: Request,
) -> StrategyStudioArtifactChartResponse:
    try:
        return _get_service(request).get_artifact_chart(artifact_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Artifact not found") from exc


@router.get("/strategy-studio/artifacts/{artifact_id}/download")
async def download_artifact(
    artifact_id: str,
    request: Request,
) -> dict[str, object]:
    try:
        return _get_service(request).download_artifact(artifact_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Artifact not found") from exc
