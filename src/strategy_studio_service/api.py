"""API routes for the Strategy Studio service."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status

from .schemas import (
    StrategyStudioBindingUpdateRequest,
    StrategyStudioBlueprintResponse,
    StrategyStudioNodeRegistryResponse,
    StrategyStudioStageJobRequest,
    StrategyStudioStageJobStatusResponse,
    StrategyStudioWorkspaceCreateRequest,
    StrategyStudioWorkspaceListResponse,
    StrategyStudioOptionsCapabilityResponse,
    StrategyStudioSignalPublishRequest,
    StrategyStudioSignalPublishResponse,
    StrategyStudioStageRunRequest,
    StrategyStudioStageRunResponse,
    StrategyStudioStrategyDraftRequest,
    StrategyStudioStrategyDraftResponse,
    StrategyStudioWorkflowRunRequest,
    StrategyStudioWorkflowRunResponse,
    StrategyStudioWorkflowRunState,
    StrategyStudioWorkflowValidateRequest,
    StrategyStudioWorkflowValidateResponse,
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


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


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
    return await _get_service(request).update_binding(workspace_id, payload.binding)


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
