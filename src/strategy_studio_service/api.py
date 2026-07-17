"""API routes for the Strategy Studio service."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from typing import Any
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, ValidationError

from src.common.schemas import StrategySpecDocument
from src.common.discovery import ServiceDiscoveryError, build_service_url
from .backtest_runner import _RunState
from .schemas import (
    StrategyStudioBindingUpdateRequest,
    StrategyStudioBlueprintResponse,
    StrategyStudioNodeRegistryResponse,
    StrategyStudioNodeDebugRunRequest,
    StrategyStudioSignalRuleEngineOperatorListResponse,
    StrategyStudioSignalRuleEngineSchemaResponse,
    StrategyStudioSignalRuleEngineValidateRequest,
    StrategyStudioSignalRuleEngineValidateResponse,
    StrategyStudioStageJobRequest,
    StrategyStudioStageJobStatusResponse,
    StrategyStudioWorkflowCreateRequest,
    StrategyStudioDataSubscriptionSpec,
    StrategyStudioRuntimeSpecs,
    StrategyStudioWorkflowConfigSpec,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowDetailResponse,
    StrategyStudioWorkflowListResponse,
    StrategyStudioWorkflowNodeConfigProjectionResponse,
    StrategyStudioWorkflowVersionListResponse,
    StrategyStudioWorkflowBindingResolutionResponse,
    StrategyStudioOptionsCapabilityResponse,
    StrategyStudioSignalPublishRequest,
    StrategyStudioSignalPublishResponse,
    StrategyStudioStageRunRequest,
    StrategyStudioStageRunResponse,
    StrategyStudioStrategyDraftRequest,
    StrategyStudioStrategyDraftResponse,
    StrategyStudioSpecSummaryResponse,
    StrategyStudioRuntimeBaselineResponse,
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
    StrategyStudioNodeConfigPatchRequest,
    StrategyStudioWorkflowDesignerPatchRequest,
    StrategyStudioWorkflowMetadataUpdateRequest,
    StrategyStudioWorkflowSourceRequest,
    StrategyStudioWorkflowSpecEditorApplyRequest,
    StrategyStudioWorkflowSpecEditorResponse,
    StrategyStudioWorkflowUpdateRequest,
    StrategyStudioWorkflowValidateRequest,
    StrategyStudioWorkflowValidateResponse,
    StrategyStudioEffectiveRuntimePreviewRequest,
    StrategyStudioEffectiveRuntimePreviewResponse,
    StrategyStudioEECalculationPreviewResponse,
    StrategyStudioEECalculationPreviewRequest,
    StrategyStudioRuntimeDefaultsApplyRequest,
    StrategyStudioRuntimeDefaultsApplyResponse,
    StrategyStudioRiskEEValidateRequest,
    StrategyStudioRiskEEValidateResponse,
    StrategyStudioSpecDeploymentListResponse,
    StrategyStudioSpecMigrationRequest,
    StrategyStudioSpecMigrationResponse,
    StrategyStudioSpecTemplateApplyRequest,
    StrategyStudioSpecTemplateApplyResponse,
    StrategyStudioSpecTemplateListResponse,
)
from .research_schemas import StudioResearchActionRequest
from .research_service import StudioResearchService
from .service import StrategyStudioService

router = APIRouter(tags=["strategy-studio"])


class StrategyStudioWorkerConfigUpdateRequest(BaseModel):
    enabled: bool | None = None
    poolEnabled: bool | None = None
    containerCount: int | None = None
    containerConcurrency: int | None = None
    baseUrlTemplate: str | None = None
    userConcurrency: int | None = None
    adminUserConcurrency: int | None = None


class StrategyStudioGuestMigrationRequest(BaseModel):
    targetUserId: str
    targetTenantId: str


class StrategyStudioDefaultWorkflowProvisionRequest(BaseModel):
    userId: str
    tenantId: str


class StrategyStudioWorkflowEncryptionEncryptRequest(BaseModel):
    policyId: str = "wfenc-default-v1"
    requestedBy: str = "platform-admin"


class StrategyStudioWorkflowEncryptionDecryptRequest(BaseModel):
    confirm: str
    requestedBy: str = "platform-admin"


def _extract_image_tag(image_ref: str) -> str | None:
    ref = str(image_ref or "").strip()
    if not ref:
        return None
    if "@" in ref:
        ref = ref.split("@", 1)[0].strip()
    if ":" not in ref:
        return None
    if "/" in ref and ref.rsplit("/", 1)[-1].count(":") == 0:
        return None
    tag = ref.rsplit(":", 1)[-1].strip()
    return tag or None


async def _fetch_container_image_tag() -> str | None:
    for key in (
        "STRATEGY_STUDIO_IMAGE_TAG",
        "STRATEGY_STUDIO_IMAGE_VERSION",
        "APP_IMAGE_TAG",
        "IMAGE_TAG",
        "DOCKER_IMAGE_TAG",
    ):
        value = os.environ.get(key)
        if value and value.strip():
            return value.strip()
    socket_path = Path("/var/run/docker.sock")
    if not socket_path.exists():
        return None
    container_id = os.environ.get("HOSTNAME")
    if not container_id:
        return None
    transport = httpx.AsyncHTTPTransport(uds=str(socket_path))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=2.0) as client:
            response = await client.get(f"/containers/{container_id}/json")
    except Exception:
        return None
    if response.status_code >= 400:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    image_ref = None
    config = payload.get("Config")
    if isinstance(config, dict):
        image_ref = config.get("Image")
    if not image_ref:
        image_ref = payload.get("Image")
    return _extract_image_tag(image_ref) if isinstance(image_ref, str) else None


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _format_update_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _env_last_update_display() -> str | None:
    for key in (
        "STRATEGY_STUDIO_GIT_UPDATED_AT",
        "GIT_COMMIT_DATE",
        "SOURCE_DATE_EPOCH",
        "BUILD_DATE",
    ):
        value = os.environ.get(key)
        if not value or not value.strip():
            continue
        text = value.strip()
        if key == "SOURCE_DATE_EPOCH":
            try:
                return _format_update_time(datetime.fromtimestamp(int(text), tz=timezone.utc))
            except ValueError:
                continue
        try:
            return _format_update_time(datetime.fromisoformat(text.replace("Z", "+00:00")))
        except ValueError:
            return text
    return None


def _git_last_update_display() -> str | None:
    env_value = _env_last_update_display()
    if env_value:
        return env_value
    root = _project_root()
    if not (root / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "log", "-1", "--format=%cI"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except Exception:
        return None
    committed_at = result.stdout.strip()
    if not committed_at:
        return None
    try:
        parsed = datetime.fromisoformat(committed_at.replace("Z", "+00:00"))
    except ValueError:
        return committed_at
    return _format_update_time(parsed)


def _source_tree_last_update_display() -> str | None:
    root = _project_root()
    search_roots = [
        root / "src" / "strategy_studio_service",
        root / "frontend-studio" / "src",
        root / "frontend-studio" / "package.json",
    ]
    latest: float | None = None
    for search_root in search_roots:
        if not search_root.exists():
            continue
        candidates = [search_root] if search_root.is_file() else search_root.rglob("*")
        for path in candidates:
            try:
                if not path.is_file():
                    continue
                if path.suffix not in {".py", ".ts", ".tsx", ".css", ".json"}:
                    continue
                mtime = path.stat().st_mtime
            except OSError:
                continue
            latest = mtime if latest is None else max(latest, mtime)
    if latest is None:
        return None
    return _format_update_time(datetime.fromtimestamp(latest, tz=timezone.utc))


def _get_service(request: Request) -> StrategyStudioService:
    service = getattr(request.app.state, "strategy_studio_service", None)
    if not isinstance(service, StrategyStudioService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Studio service unavailable",
        )
    return service


def _is_platform_admin_request(request: Request) -> bool:
    admin_header = str(request.headers.get("x-cloud-is-admin") or "").strip().lower()
    roles = {
        item.strip().lower()
        for item in str(request.headers.get("x-cloud-roles") or "").split(",")
        if item.strip()
    }
    return (
        admin_header in {"1", "true", "yes"}
        or "platform_admin" in roles
        or "platform_super_admin" in roles
    )


def _require_platform_admin(request: Request) -> None:
    if not _is_platform_admin_request(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Platform admin access required")


def _safe_workflow_detail(detail: StrategyStudioWorkflowDetailResponse) -> StrategyStudioWorkflowDetailResponse:
    workflow = detail.workflow
    safe_nodes = [
        node.model_copy(update={"config": {}}, deep=True)
        for node in workflow.nodes
    ]
    safe_workflow = workflow.model_copy(
        update={
            "workflow_config": StrategyStudioWorkflowConfigSpec(),
            "data_subscription_spec": StrategyStudioDataSubscriptionSpec(),
            "runtime_specs": StrategyStudioRuntimeSpecs(),
            "simulation_spec": {},
            "metrics_spec": {},
            "trade_plan": {},
            "runtime_bindings": {},
            "settings": {},
            "nodes": safe_nodes,
            "metadata": {
                **workflow.metadata,
                "safeSummary": True,
                "nodeCount": len(workflow.nodes),
                "edgeCount": len(workflow.edges),
                "storageBoundary": "workflow_detail_summary",
                "nodeConfigAvailable": False,
                "fullDefinitionRequiresPlatformAdmin": True,
            },
        },
        deep=True,
    )
    return detail.model_copy(update={"workflow": safe_workflow, "workflow_runs": {}})


def _require_internal_service_secret(request: Request) -> None:
    settings = getattr(request.app.state, "settings", None)
    expected = str(getattr(settings, "cloud_service_shared_secret", "") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Internal service secret is not configured",
        )
    provided = str(request.headers.get("x-cloud-service-secret") or "").strip()
    if provided != expected:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid service secret")


@router.get("/strategy-studio/system/info")
async def get_strategy_studio_system_info(request: Request) -> dict[str, Any]:
    settings = getattr(request.app.state, "settings", None)
    version = str(getattr(settings, "version", "") or "unknown")
    image_tag = await _fetch_container_image_tag()
    git_updated_at = _git_last_update_display()
    source_updated_at = _source_tree_last_update_display()
    display_version = image_tag or git_updated_at or source_updated_at or version
    return {
        "name": str(getattr(settings, "app_name", "") or "Strategy Studio Service"),
        "version": version,
        "displayVersion": display_version,
        "imageTag": image_tag,
        "gitUpdatedAt": git_updated_at,
        "sourceUpdatedAt": source_updated_at,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/internal/admin/studio/resources/snapshot")
async def internal_admin_studio_resources_snapshot(request: Request) -> dict[str, Any]:
    return _get_service(request).admin_resources_snapshot()


@router.post("/internal/admin/studio/users/default-workflow")
async def internal_admin_provision_default_workflow(
    request: Request,
    payload: StrategyStudioDefaultWorkflowProvisionRequest,
) -> dict[str, Any]:
    _require_internal_service_secret(request)
    try:
        detail, created = await _get_service(request).ensure_default_trendtracker_workflow(
            owner_user_id=payload.userId,
            tenant_id=payload.tenantId,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return {
        "created": created,
        "workflowId": detail.workflow.workflow_id,
        "workflowName": detail.workflow.name,
        "ownerUserId": detail.owner_user_id,
        "tenantId": detail.tenant_id,
    }


@router.get("/internal/admin/studio/workflow-encryption/storage-stats")
async def internal_admin_workflow_encryption_storage_stats(request: Request) -> dict[str, Any]:
    try:
        return {"stats": await _get_service(request).workflow_encryption_storage_stats_async()}
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post("/internal/admin/studio/workflow-encryption/migrations/encrypt")
async def internal_admin_workflow_encryption_migrate_encrypt(
    request: Request,
    payload: StrategyStudioWorkflowEncryptionEncryptRequest,
) -> dict[str, Any]:
    try:
        service = _get_service(request)
        return {
            "result": await service.migrate_workflows_to_encrypted(
                policy_id=payload.policyId,
                requested_by=payload.requestedBy,
            ),
            "stats": await service.workflow_encryption_storage_stats_async(),
        }
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post("/internal/admin/studio/workflow-encryption/migrations/decrypt")
async def internal_admin_workflow_encryption_migrate_decrypt(
    request: Request,
    payload: StrategyStudioWorkflowEncryptionDecryptRequest,
) -> dict[str, Any]:
    try:
        service = _get_service(request)
        return {
            "result": await service.migrate_workflows_to_plaintext(
                requested_by=payload.requestedBy,
                confirm=payload.confirm,
            ),
            "stats": await service.workflow_encryption_storage_stats_async(),
        }
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post("/internal/admin/studio/guest-migration")
async def internal_admin_studio_guest_migration(
    request: Request,
    payload: StrategyStudioGuestMigrationRequest,
) -> dict[str, Any]:
    try:
        result = await _get_service(request).migrate_guest_resources_to_admin(
            target_user_id=payload.targetUserId,
            target_tenant_id=payload.targetTenantId,
        )
        research_service = getattr(request.app.state, "strategy_studio_research_service", None)
        if isinstance(research_service, StudioResearchService):
            research_result = await research_service.migrate_guest_resources_to_admin(
                target_user_id=payload.targetUserId,
                target_tenant_id=payload.targetTenantId,
            )
            migrated = dict(result.get("migratedResources") or {})
            migrated.update(research_result)
            result = {**result, "migratedResources": migrated, "research": research_result}
        return result
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def _get_simulation_runner(request: Request) -> Any | None:
    return getattr(request.app.state, "strategy_studio_simulation_runner", None)


def _research_source_id_from_workflow_metadata(workflow_metadata: dict[str, Any]) -> str | None:
    value = workflow_metadata.get("researchSourceId") or workflow_metadata.get("research_source_id")
    if not isinstance(value, str):
        return None
    source_id = value.strip()
    return source_id or None


def _is_transient_workflow_id(workflow_id: str) -> bool:
    normalized = str(workflow_id or "").strip()
    return normalized.startswith("agent-draft-")


async def _link_research_source_to_workflow(
    request: Request,
    *,
    source_id: str | None,
    workflow_id: str,
) -> None:
    if not source_id:
        return
    research_service = getattr(request.app.state, "strategy_studio_research_service", None)
    if not isinstance(research_service, StudioResearchService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Studio research service unavailable",
        )
    try:
        await research_service.apply_action(
            source_id,
            StudioResearchActionRequest(
                actionType="link_strategy",
                linkedWorkflowId=workflow_id,
                note="Linked workflow saved from research idea.",
                metadata={
                    "generatedWorkflowId": workflow_id,
                    "sourceId": source_id,
                    "source": "workflow_save",
                },
            ),
        )
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Research source not found: {source_id}",
        ) from exc


def _cloud_worker_context(request: Request) -> dict[str, str]:
    tenant_id = str(request.headers.get("x-cloud-tenant-id") or "").strip()
    user_id = str(request.headers.get("x-cloud-user-id") or "").strip()
    roles = str(request.headers.get("x-cloud-roles") or "").strip()
    is_admin = str(request.headers.get("x-cloud-is-admin") or "").strip()
    language = str(request.headers.get("x-cloud-user-language") or "").strip().lower()
    context: dict[str, str] = {}
    if tenant_id:
        context["__cloudTenantId__"] = tenant_id
    if user_id:
        context["__cloudUserId__"] = user_id
    if roles:
        context["__cloudRoles__"] = roles
    if is_admin:
        context["__cloudIsAdmin__"] = is_admin
    if language in {"en", "zh"}:
        context["__cloudUserLanguage__"] = language
    return context


def _cloud_owner_scope(request: Request) -> tuple[str, str]:
    user_id = str(request.headers.get("x-cloud-user-id") or "").strip()
    tenant_id = str(request.headers.get("x-cloud-tenant-id") or "").strip()
    session_id = str(request.headers.get("x-cloud-session-id") or "").strip()
    if not user_id or not tenant_id or not session_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Cloud session is required")
    if user_id == "guest" or tenant_id == "public-cloud" or session_id == "public-guest":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Cloud user session is required")
    return user_id, tenant_id


def _reject_removed_scope_query_params(request: Request) -> None:
    removed_params = {
        "work" + "space_id",
        "work" + "spaceId",
        "source_" + "work" + "space_id",
        "source" + "Work" + "spaceId",
    }
    present = sorted(param for param in removed_params if param in request.query_params)
    if present:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Removed Strategy Studio scope query parameter(s): {', '.join(present)}",
        )


def _parse_cloud_entitlements(request: Request) -> dict[str, str]:
    raw = str(request.headers.get("x-cloud-entitlements") or "").strip()
    if not raw:
        return {}
    entitlements: dict[str, str] = {}
    for item in raw.split(","):
        key, separator, value = item.partition("=")
        if separator and key.strip():
            entitlements[key.strip()] = value.strip()
    return entitlements


def _workflow_limit_from_entitlements(request: Request) -> int | None:
    entitlements = _parse_cloud_entitlements(request)
    raw = entitlements.get("studio.workflow.max_count")
    if raw is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing entitlement: studio.workflow.max_count")
    if raw == "unlimited":
        return None
    try:
        return max(int(raw), 0)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid entitlement: studio.workflow.max_count",
        ) from exc


def _require_workflow_capacity(request: Request, owner_user_id: str, tenant_id: str) -> None:
    limit = _workflow_limit_from_entitlements(request)
    if limit is None:
        return
    current = _get_service(request).count_workflows_for_owner(owner_user_id=owner_user_id, tenant_id=tenant_id)
    if current >= limit:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Workflow quota exceeded")


def _require_workflow_owner(request: Request, workflow_id: str) -> tuple[str, str]:
    owner_user_id, tenant_id = _cloud_owner_scope(request)
    try:
        workflow_owner_user_id, workflow_tenant_id = _get_service(request).workflow_owner_scope(workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    if workflow_owner_user_id != owner_user_id or workflow_tenant_id != tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found")
    return owner_user_id, tenant_id


async def _ensure_workflow_owner(request: Request, workflow_id: str) -> tuple[str, str]:
    service = _get_service(request)
    owner_user_id, tenant_id = _cloud_owner_scope(request)
    direct_scope_lookup = getattr(service, "workflow_owner_scope_async", None)
    if direct_scope_lookup is None:
        return _require_workflow_owner(request, workflow_id)
    try:
        workflow_owner_user_id, workflow_tenant_id = await direct_scope_lookup(workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    if workflow_owner_user_id != owner_user_id or workflow_tenant_id != tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found")
    return owner_user_id, tenant_id


def _with_worker_context(
    payload: StrategyStudioWorkflowRunRequest,
    request: Request,
) -> StrategyStudioWorkflowRunRequest:
    context = _cloud_worker_context(request)
    if not context:
        return payload
    variables = dict(payload.variables or {})
    variables.update({key: value for key, value in context.items() if value})
    return payload.model_copy(update={"variables": variables})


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
    _require_platform_admin(request)
    normalized = path.strip("/")
    upstream_path = f"/agents/{normalized}" if normalized else "/agents"
    return await _proxy_upstream_request(
        request,
        service_names=("agents", "agents-service"),
        upstream_path=upstream_path,
    )


@router.api_route("/agents", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_agents_root(request: Request) -> Response:
    _require_platform_admin(request)
    return await _proxy_upstream_request(
        request,
        service_names=("agents", "agents-service"),
        upstream_path="/agents",
    )


@router.get("/risk/spec-summary")
async def legacy_risk_spec_summary(request: Request) -> dict[str, Any]:
    return _get_service(request).local_risk_spec_summary(symbol=request.query_params.get("symbol"))


@router.get("/strategy-studio/runtime-contracts/risk-spec-summary")
async def strategy_studio_risk_spec_summary(request: Request, symbol: str | None = None) -> dict[str, Any]:
    return _get_service(request).local_risk_spec_summary(symbol=symbol)


@router.get("/sim/templates")
async def legacy_sim_templates(request: Request) -> list[dict[str, Any]]:
    return _get_service(request).local_simulation_templates()


@router.get("/strategy-studio/runtime-contracts/simulation-templates")
async def strategy_studio_simulation_templates(request: Request) -> list[dict[str, Any]]:
    return _get_service(request).local_simulation_templates()


@router.get("/strategy-studio/workers")
async def list_strategy_studio_workers(request: Request) -> dict[str, Any]:
    service = _get_service(request)
    snapshot = await service.user_worker_snapshot()
    queues = snapshot.get("queues") if isinstance(snapshot.get("queues"), dict) else {}
    items: list[dict[str, Any]] = []
    for user_key, state in queues.items():
        if not isinstance(state, dict):
            continue
        active_jobs = state.get("activeJobs")
        if isinstance(active_jobs, list) and active_jobs:
            jobs = [job for job in active_jobs if isinstance(job, dict)]
        elif state.get("activeJobId"):
            jobs = [{"jobId": state.get("activeJobId"), "jobType": state.get("activeJobType")}]
        else:
            jobs = []
        if not jobs:
            continue
        for active_job in jobs:
            active_job_id = active_job.get("jobId")
            if not active_job_id:
                continue
            items.append(
                {
                    "id": str(active_job_id),
                    "userKey": str(user_key),
                    "jobId": str(active_job_id),
                    "jobType": active_job.get("jobType") or "worker_job",
                    "runtime": "logical",
                    "status": "running",
                    "queued": int(state.get("queued") or 0),
                    "closeable": True,
                    "cpuPercent": None,
                    "memoryUsageBytes": None,
                    "memoryLimitBytes": None,
                    "memoryPercent": None,
                    "networkRxBytes": None,
                    "networkTxBytes": None,
                }
            )
    simulation_runner = _get_simulation_runner(request)
    if simulation_runner is not None and hasattr(simulation_runner, "list_external_workers"):
        for item in simulation_runner.list_external_workers():
            worker = dict(item)
            worker["closeable"] = True
            items.append(worker)
    return {
        "enabled": bool(snapshot.get("enabled", True)),
        "config": snapshot.get("pool") if isinstance(snapshot.get("pool"), dict) else {},
        "items": items,
        "queues": queues,
    }


@router.put("/strategy-studio/workers/config")
async def update_strategy_studio_worker_config(
    payload: StrategyStudioWorkerConfigUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    return await _get_service(request).update_worker_pool_config(payload.model_dump(exclude_none=True))


@router.post("/strategy-studio/workers/{worker_id}/close")
async def close_strategy_studio_worker(worker_id: str, request: Request) -> dict[str, Any]:
    service = _get_service(request)
    closed_logical = await service.close_user_worker_job(worker_id)
    simulation_runner = _get_simulation_runner(request)
    closed_external = False
    if simulation_runner is not None and hasattr(simulation_runner, "close_external_worker"):
        closed_external = bool(await simulation_runner.close_external_worker(worker_id))
    closed = closed_logical or closed_external
    if not closed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Worker not found")
    return {"closed": True, "workerId": worker_id}


@router.post("/strategy-studio/internal/workers/backtests/{run_id}/run")
async def run_backtest_worker_job(run_id: str, request: Request) -> dict[str, Any]:
    if str(request.headers.get("x-strategy-studio-worker-dispatch") or "") != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Worker dispatch header required")
    runner = getattr(request.app.state, "strategy_studio_backtest_runner", None)
    if runner is None or not hasattr(runner, "_run_locked"):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Backtest runner unavailable")
    if hasattr(runner, "_repository") and getattr(runner, "_repository", None) is not None:
        request_model, summary = await runner._repository.get_state(run_id)
        runner._runs[run_id] = runner._runs.get(run_id) or _RunState(request=request_model, summary=summary)
    state = runner._runs[run_id]
    current_task = asyncio.current_task()
    state.task = current_task
    try:
        await runner._run(run_id)
    finally:
        if state.task is current_task:
            state.task = None
    return {"runId": run_id, "status": "completed"}


@router.post("/strategy-studio/internal/workers/simulations/{run_id}/run")
async def run_simulation_worker_job(run_id: str, request: Request) -> dict[str, Any]:
    if str(request.headers.get("x-strategy-studio-worker-dispatch") or "") != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Worker dispatch header required")
    runner = _get_simulation_runner(request)
    if runner is None or not hasattr(runner, "_run"):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Simulation runner unavailable")
    current_task = asyncio.current_task()
    if current_task is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Worker task unavailable")
    runner._tasks[run_id] = current_task
    try:
        await runner._run(run_id)
    finally:
        if runner._tasks.get(run_id) is current_task:
            runner._tasks.pop(run_id, None)
    return {"runId": run_id, "status": "completed"}


@router.post("/strategy-studio/internal/workers/backtests/{run_id}/cancel")
async def cancel_backtest_worker_job(run_id: str, request: Request) -> dict[str, Any]:
    if str(request.headers.get("x-strategy-studio-worker-dispatch") or "") != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Worker dispatch header required")
    runner = getattr(request.app.state, "strategy_studio_backtest_runner", None)
    state = getattr(runner, "_runs", {}).get(run_id) if runner is not None else None
    if state is None or state.task is None or state.task.done():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Worker job not active")
    await runner.cancel_run(run_id)
    return {"runId": run_id, "cancelled": True}


@router.post("/strategy-studio/internal/workers/simulations/{run_id}/cancel")
async def cancel_simulation_worker_job(run_id: str, request: Request) -> dict[str, Any]:
    if str(request.headers.get("x-strategy-studio-worker-dispatch") or "") != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Worker dispatch header required")
    runner = _get_simulation_runner(request)
    task = getattr(runner, "_tasks", {}).get(run_id) if runner is not None else None
    if task is None or task.done():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Worker job not active")
    await runner.cancel_run(run_id)
    return {"runId": run_id, "cancelled": True}


@router.get("/strategy-studio/internal/workers/backtests/{run_id}/active")
async def active_backtest_worker_job(run_id: str, request: Request) -> dict[str, Any]:
    if str(request.headers.get("x-strategy-studio-worker-dispatch") or "") != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Worker dispatch header required")
    runner = getattr(request.app.state, "strategy_studio_backtest_runner", None)
    state = getattr(runner, "_runs", {}).get(run_id) if runner is not None else None
    return {"runId": run_id, "active": bool(state is not None and state.task is not None and not state.task.done())}


@router.get("/strategy-studio/internal/workers/simulations/{run_id}/active")
async def active_simulation_worker_job(run_id: str, request: Request) -> dict[str, Any]:
    if str(request.headers.get("x-strategy-studio-worker-dispatch") or "") != "1":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Worker dispatch header required")
    runner = _get_simulation_runner(request)
    task = getattr(runner, "_tasks", {}).get(run_id) if runner is not None else None
    return {"runId": run_id, "active": bool(task is not None and not task.done())}


@router.get(
    "/strategy-studio/workflows",
    response_model=StrategyStudioWorkflowListResponse,
)
async def list_workflows(request: Request) -> StrategyStudioWorkflowListResponse:
    _reject_removed_scope_query_params(request)
    query = request.query_params
    owner_user_id, tenant_id = _cloud_owner_scope(request)
    return await _get_service(request).list_workflows_async(
        owner_user_id=owner_user_id,
        tenant_id=tenant_id,
        availability=query.get("availability"),
        query=query.get("query"),
        page=int(query["page"]) if "page" in query else None,
        page_size=int(query["page_size"]) if "page_size" in query else None,
    )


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
    try:
        owner_user_id, tenant_id = _cloud_owner_scope(request)
        _require_workflow_capacity(request, owner_user_id, tenant_id)
        return _safe_workflow_detail(await _get_service(request).create_workflow(
            name=normalized.name,
            description=normalized.description,
            category=normalized.category,
            clone_from_workflow_id=normalized.clone_from_workflow_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
        ))
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(include_url=False),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/workflows/source",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def create_workflow_from_source(
    request: Request,
    payload: StrategyStudioWorkflowSourceRequest,
) -> StrategyStudioWorkflowDetailResponse:
    try:
        owner_user_id, tenant_id = _cloud_owner_scope(request)
        _require_workflow_capacity(request, owner_user_id, tenant_id)
        return _safe_workflow_detail(await _get_service(request).create_workflow_from_source(
            source_text=payload.source_text,
            name=payload.name,
            description=payload.description,
            category=payload.category,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            change_note=payload.change_note,
        ))
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(include_url=False),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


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
        await _ensure_workflow_owner(request, workflow_id)
        return _safe_workflow_detail(await _get_service(request).get_workflow_detail(workflow_id, include_runs=include_runs))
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
) -> StrategyStudioWorkflowVersionListResponse:
    try:
        await _ensure_workflow_owner(request, workflow_id)
        return await _get_service(request).list_workflow_versions(
            workflow_id,
            page=page,
            page_size=page_size,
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
        await _ensure_workflow_owner(request, workflow_id)
        return _safe_workflow_detail(await _get_service(request).get_workflow_version_detail(workflow_id, version))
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
        await _ensure_workflow_owner(request, workflow_id)
        return _safe_workflow_detail(await _get_service(request).activate_workflow_version(workflow_id, version))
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
        await _ensure_workflow_owner(request, workflow_id)
        return _safe_workflow_detail(_get_service(request).get_workflow_binding(workflow_id))
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.get(
    "/strategy-studio/workflows/{workflow_id}/node-configs",
    response_model=StrategyStudioWorkflowNodeConfigProjectionResponse,
)
async def get_workflow_node_config_projection(
    workflow_id: str,
    request: Request,
) -> StrategyStudioWorkflowNodeConfigProjectionResponse:
    try:
        await _ensure_workflow_owner(request, workflow_id)
        return await _get_service(request).get_workflow_node_config_projection(workflow_id)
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
        owner_user_id, tenant_id = await _ensure_workflow_owner(request, workflow_id)
        return _safe_workflow_detail(await _get_service(request).update_workflow_metadata(
            workflow,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
        ))
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.post(
    "/strategy-studio/workflows/{workflow_id}/archive",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def archive_workflow(
    workflow_id: str,
    request: Request,
) -> StrategyStudioWorkflowDetailResponse:
    try:
        owner_user_id, tenant_id = await _ensure_workflow_owner(request, workflow_id)
        return _safe_workflow_detail(await _get_service(request).archive_workflow(
            workflow_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
        ))
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.put(
    "/strategy-studio/workflows/{workflow_id}",
    response_model=StrategyStudioWorkflowDetailResponse,
)
async def save_workflow(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowUpdateRequest | None = None,
) -> StrategyStudioWorkflowDetailResponse:
    payload = payload or StrategyStudioWorkflowUpdateRequest()
    service = _get_service(request)
    owner_user_id, tenant_id = _cloud_owner_scope(request)
    target_workflow_id = workflow_id
    if payload.workflow is not None:
        workflow = payload.workflow.model_copy(deep=True)
        workflow.workflow_id = workflow_id
        # Agent draft ids are client-side, transient identifiers.  Saving one is
        # always a create operation; it must never be treated as an update just
        # because a stale draft with the same id happens to exist.
        if _is_transient_workflow_id(workflow_id):
            _require_workflow_capacity(request, owner_user_id, tenant_id)
            target_workflow_id = f"wf-{uuid4().hex[:10]}"
            workflow.workflow_id = target_workflow_id
            workflow.metadata = {
                **dict(workflow.metadata or {}),
                "sourceDraftWorkflowId": workflow_id,
            }
        else:
            await _ensure_workflow_owner(request, workflow_id)
        validation = service._validate_and_store_workflow_draft(target_workflow_id, workflow)
        if not validation.ok:
            issues = "; ".join(issue.message for issue in validation.issues if issue.severity == "error")
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=issues or "Workflow validation failed",
            )
        research_source_id = _research_source_id_from_workflow_metadata(dict(workflow.metadata or {}))
    else:
        await _ensure_workflow_owner(request, workflow_id)
        research_source_id = None
    try:
        response = await service.save_workflow_draft(
            target_workflow_id,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
            change_note=payload.change_note,
        )
        research_source_id = research_source_id or _research_source_id_from_workflow_metadata(
            dict(response.workflow.metadata or {})
        )
        await _link_research_source_to_workflow(
            request,
            source_id=research_source_id,
            workflow_id=response.workflow.workflow_id,
        )
        return _safe_workflow_detail(response)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.put(
    "/strategy-studio/workflows/{workflow_id}/source",
    response_model=StrategyStudioWorkflowValidateResponse,
)
async def save_workflow_source(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowSourceRequest,
) -> StrategyStudioWorkflowValidateResponse:
    try:
        await _ensure_workflow_owner(request, workflow_id)
        return await _get_service(request).save_workflow_source(
            workflow_id,
            source_text=payload.source_text,
            change_note=payload.change_note,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(include_url=False),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/workflows/{workflow_id}/spec-editor/{kind}",
    response_model=StrategyStudioWorkflowSpecEditorResponse,
)
async def get_workflow_spec_editor_draft(
    workflow_id: str,
    kind: str,
    request: Request,
) -> StrategyStudioWorkflowSpecEditorResponse:
    try:
        await _ensure_workflow_owner(request, workflow_id)
        return StrategyStudioWorkflowSpecEditorResponse(
            workflowId=workflow_id,
            kind=kind,
            draft=await _get_service(request).get_workflow_spec_editor_draft(workflow_id, kind),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.put(
    "/strategy-studio/workflows/{workflow_id}/spec-editor/{kind}",
    response_model=StrategyStudioWorkflowValidateResponse,
)
async def apply_workflow_spec_editor_draft(
    workflow_id: str,
    kind: str,
    request: Request,
    payload: StrategyStudioWorkflowSpecEditorApplyRequest,
) -> StrategyStudioWorkflowValidateResponse:
    try:
        await _ensure_workflow_owner(request, workflow_id)
        return _get_service(request).apply_workflow_spec_editor_draft(
            workflow_id,
            kind,
            payload.draft,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.errors(include_url=False)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.put(
    "/strategy-studio/workflows/{workflow_id}/nodes/{node_id}/config",
    response_model=StrategyStudioWorkflowValidateResponse,
)
async def apply_workflow_node_config_patch(
    workflow_id: str,
    node_id: str,
    request: Request,
    payload: StrategyStudioNodeConfigPatchRequest,
) -> StrategyStudioWorkflowValidateResponse:
    try:
        await _ensure_workflow_owner(request, workflow_id)
        return _get_service(request).apply_workflow_node_config_patch(
            workflow_id,
            node_id,
            operation=payload.operation,
            path=payload.path,
            key=payload.key,
            value=payload.value,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow or node not found") from exc
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.errors(include_url=False)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.put(
    "/strategy-studio/workflows/{workflow_id}/designer",
    response_model=StrategyStudioWorkflowValidateResponse,
)
async def apply_workflow_designer_patch(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowDesignerPatchRequest,
) -> StrategyStudioWorkflowValidateResponse:
    try:
        await _ensure_workflow_owner(request, workflow_id)
        return _get_service(request).apply_workflow_designer_patch(
            workflow_id,
            operation=payload.operation,
            node_id=payload.node_id,
            node_type=payload.node_type,
            position=payload.position,
            positions=payload.positions,
            from_node_id=payload.from_node_id,
            to_node_id=payload.to_node_id,
            to_input_key=payload.to_input_key,
            from_path=payload.from_path,
            edge_index=payload.edge_index,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow designer target not found") from exc
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.errors(include_url=False)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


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
        await _ensure_workflow_owner(request, workflow_id)
        return _safe_workflow_detail(await _get_service(request).update_workflow_binding(workflow_id, payload.binding))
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
    payload: StrategyStudioWorkflowValidateRequest | None = None,
) -> StrategyStudioWorkflowValidateResponse:
    await _ensure_workflow_owner(request, workflow_id)
    scoped_payload = (payload or StrategyStudioWorkflowValidateRequest()).model_copy(deep=True)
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
    "/strategy-studio/specs/apply-template",
    response_model=StrategyStudioSpecTemplateApplyResponse,
)
async def apply_spec_template(
    request: Request,
    payload: StrategyStudioSpecTemplateApplyRequest,
) -> StrategyStudioSpecTemplateApplyResponse:
    return _get_service(request).apply_spec_template(payload)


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
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/specs/apply-runtime-defaults",
    response_model=StrategyStudioRuntimeDefaultsApplyResponse,
)
async def apply_runtime_defaults(
    request: Request,
    payload: StrategyStudioRuntimeDefaultsApplyRequest,
) -> StrategyStudioRuntimeDefaultsApplyResponse:
    return _get_service(request).apply_runtime_defaults(payload)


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
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/specs/preview-ee-calculations",
    response_model=StrategyStudioEECalculationPreviewResponse,
)
async def preview_ee_calculations(
    request: Request,
    payload: StrategyStudioEECalculationPreviewRequest,
) -> StrategyStudioEECalculationPreviewResponse:
    try:
        await _ensure_workflow_owner(request, payload.workflow_id)
        return _get_service(request).preview_ee_calculations(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.errors()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/spec",
    response_model=StrategySpecDocument,
)
async def get_strategy_spec_document(
    request: Request,
    workflow_id: str | None = None,
    version: int | None = None,
) -> StrategySpecDocument:
    _reject_removed_scope_query_params(request)
    try:
        if version is not None:
            if not workflow_id:
                raise ValueError("workflow_id is required when version is provided")
            await _ensure_workflow_owner(request, workflow_id)
            return await _get_service(request).get_strategy_spec_document_for_version(
                workflow_id=workflow_id,
                version=version,
            )
        if workflow_id:
            await _ensure_workflow_owner(request, workflow_id)
        return _get_service(request).get_strategy_spec_document(
            workflow_id=workflow_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/strategy-studio/spec/runtime-baseline",
    response_model=StrategyStudioRuntimeBaselineResponse,
)
async def get_strategy_spec_runtime_baseline(
    request: Request,
    workflow_id: str,
    version: int | None = None,
) -> StrategyStudioRuntimeBaselineResponse:
    _reject_removed_scope_query_params(request)
    try:
        await _ensure_workflow_owner(request, workflow_id)
        return await _get_service(request).get_workflow_runtime_baseline(
            workflow_id=workflow_id,
            version=version,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.get(
    "/strategy-studio/spec/deployments",
    response_model=StrategyStudioSpecDeploymentListResponse,
)
async def list_strategy_spec_deployments(
    request: Request,
    workflow_id: str | None = None,
) -> StrategyStudioSpecDeploymentListResponse:
    _reject_removed_scope_query_params(request)
    try:
        if workflow_id:
            await _ensure_workflow_owner(request, workflow_id)
        return _get_service(request).list_spec_deployments(
            workflow_id=workflow_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc


@router.get(
    "/strategy-studio/spec/summary",
    response_model=StrategyStudioSpecSummaryResponse,
)
async def get_strategy_spec_summary(
    request: Request,
    workflow_id: str | None = None,
    version: int | None = None,
) -> StrategyStudioSpecSummaryResponse:
    _reject_removed_scope_query_params(request)
    try:
        if version is not None:
            if not workflow_id:
                raise ValueError("workflow_id is required when version is provided")
            await _ensure_workflow_owner(request, workflow_id)
            return await _get_service(request).get_strategy_spec_summary_for_version(
                workflow_id=workflow_id,
                version=version,
            )
        if workflow_id:
            await _ensure_workflow_owner(request, workflow_id)
            direct_summary = getattr(_get_service(request), "get_strategy_spec_summary_for_workflow", None)
            if direct_summary is not None:
                return await direct_summary(workflow_id=workflow_id)
        return _get_service(request).get_strategy_spec_summary(workflow_id=workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/strategy-studio/workflows/{workflow_id}/run",
    response_model=StrategyStudioWorkflowRunResponse,
)
async def run_workflow_by_id(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowRunRequest,
) -> StrategyStudioWorkflowRunResponse:
    await _ensure_workflow_owner(request, workflow_id)
    scoped_payload = payload.model_copy(deep=True)
    scoped_payload.workflow_id = workflow_id
    return await _get_service(request).run_workflow(_with_worker_context(scoped_payload, request))


@router.post(
    "/strategy-studio/workflows/{workflow_id}/run-async",
    response_model=StrategyStudioWorkflowRunResponse,
)
async def run_workflow_by_id_async(
    workflow_id: str,
    request: Request,
    payload: StrategyStudioWorkflowRunRequest,
) -> StrategyStudioWorkflowRunResponse:
    await _ensure_workflow_owner(request, workflow_id)
    scoped_payload = payload.model_copy(deep=True)
    scoped_payload.workflow_id = workflow_id
    scoped_payload.async_mode = True
    return await _get_service(request).run_workflow(_with_worker_context(scoped_payload, request))


@router.delete("/strategy-studio/workflows/{workflow_id}")
async def delete_workflow(
    workflow_id: str,
    request: Request,
) -> dict[str, bool]:
    await _ensure_workflow_owner(request, workflow_id)
    deleted = await _get_service(request).delete_workflow(workflow_id)
    return {"deleted": deleted}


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
    "/strategy-studio/signal-rule-engine/schema",
    response_model=StrategyStudioSignalRuleEngineSchemaResponse,
)
async def get_signal_rule_engine_schema(request: Request) -> StrategyStudioSignalRuleEngineSchemaResponse:
    return _get_service(request).get_signal_rule_engine_schema()


@router.get(
    "/strategy-studio/signal-rule-engine/operators",
    response_model=StrategyStudioSignalRuleEngineOperatorListResponse,
)
async def get_signal_rule_engine_operators(request: Request) -> StrategyStudioSignalRuleEngineOperatorListResponse:
    return _get_service(request).get_signal_rule_engine_operators()


@router.post(
    "/strategy-studio/signal-rule-engine/validate",
    response_model=StrategyStudioSignalRuleEngineValidateResponse,
)
async def validate_signal_rule_engine_config(
    request: Request,
    payload: StrategyStudioSignalRuleEngineValidateRequest,
) -> StrategyStudioSignalRuleEngineValidateResponse:
    return _get_service(request).validate_signal_rule_engine_config(payload)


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
    if payload.workflow_id:
        await _ensure_workflow_owner(request, payload.workflow_id)
    return _get_service(request).validate_workflow(payload)


@router.post(
    "/strategy-studio/workflows/run",
    response_model=StrategyStudioWorkflowRunResponse,
)
async def run_workflow(
    request: Request,
    payload: StrategyStudioWorkflowRunRequest,
) -> StrategyStudioWorkflowRunResponse:
    if payload.workflow_id:
        await _ensure_workflow_owner(request, payload.workflow_id)
    return await _get_service(request).run_workflow(_with_worker_context(payload, request))


@router.post(
    "/strategy-studio/workflows/run-async",
    response_model=StrategyStudioWorkflowRunResponse,
)
async def run_workflow_async(
    request: Request,
    payload: StrategyStudioWorkflowRunRequest,
) -> StrategyStudioWorkflowRunResponse:
    if payload.workflow_id:
        await _ensure_workflow_owner(request, payload.workflow_id)
    scoped_payload = payload.model_copy(deep=True)
    scoped_payload.async_mode = True
    return await _get_service(request).run_workflow(_with_worker_context(scoped_payload, request))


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
    request: Request,
    payload: StrategyStudioWorkflowUpdateRequest | None = None,
) -> StrategyStudioWorkflowBindingResolutionResponse:
    try:
        await _ensure_workflow_owner(request, workflow_id)
        return _get_service(request).resolve_workflow_bindings(
            workflow_id,
            inline_workflow=payload.workflow if payload else None,
        )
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
    owner_user_id, tenant_id = _cloud_owner_scope(request)
    if workflow_id:
        await _ensure_workflow_owner(request, workflow_id)
        return _get_service(request).list_workflow_runs(workflow_id=workflow_id)
    response = _get_service(request).list_workflow_runs(workflow_id=None)
    scoped_items = []
    for item in response.items:
        try:
            workflow_owner_user_id, workflow_tenant_id = await _get_service(request).workflow_owner_scope_async(item.workflow_id)
        except KeyError:
            continue
        if workflow_owner_user_id == owner_user_id and workflow_tenant_id == tenant_id:
            scoped_items.append(item)
    return StrategyStudioWorkflowRunListResponse(items=scoped_items)


@router.get(
    "/strategy-studio/runs/{run_id}",
    response_model=StrategyStudioWorkflowRunState,
)
async def get_workflow_run(
    run_id: str,
    request: Request,
) -> StrategyStudioWorkflowRunState:
    try:
        run = _get_service(request).get_workflow_run(run_id)
        await _ensure_workflow_owner(request, run.workflow_id)
        return run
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
        run = _get_service(request).get_workflow_run(run_id)
        await _ensure_workflow_owner(request, run.workflow_id)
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
        run = _get_service(request).get_workflow_run(run_id)
        await _ensure_workflow_owner(request, run.workflow_id)
        return _get_service(request).get_workflow_run_node(run_id, node_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow run node not found") from exc


@router.get("/strategy-studio/runs/{run_id}/events")
async def list_workflow_run_events(
    run_id: str,
    request: Request,
) -> dict[str, Any]:
    try:
        run = _get_service(request).get_workflow_run(run_id)
        await _ensure_workflow_owner(request, run.workflow_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow run not found") from exc
    return _get_service(request).list_workflow_run_events(run_id)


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
        owner_user_id, tenant_id = _cloud_owner_scope(request)
        return await _get_service(request).migrate_workflow_spec_v2(
            workflow_id,
            payload,
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found") from exc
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
    offset: int = 0,
    limit: int = 500,
) -> StrategyStudioArtifactChartResponse:
    try:
        return _get_service(request).get_artifact_chart(artifact_id, offset=offset, limit=limit)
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
