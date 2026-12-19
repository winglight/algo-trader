"""API routes for the Strategy Spec service."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Literal, Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from pydantic import ValidationError
from starlette.datastructures import UploadFile as StarletteUploadFile

from ati_shared_sdk.common.broker.errors import BrokerCapabilityError, BrokerConnectionError
from ati_shared_sdk.common.broker_switch import BrokerSwitchGateError
from ati_shared_sdk.common.ml_strategy_package import MlStrategyPackageError
from ati_shared_sdk.common.spec_compatibility import SpecUpgradeRequiredError

from .schemas import (
    StrategySpecDeploymentEntriesRequest,
    MlObservationReportSealRequest,
    MlObservationReportSealResponse,
    MlPaperReportSealResponse,
    MlStrategyDeploymentOverviewResponse,
    MlStrategyRollbackRequest,
    StrategySpecBundleSaveResponse,
    StrategySpecCloudWorkflowImportRequest,
    StrategySpecCloudWorkflowListResponse,
    StrategySpecCreateFromSpecRequest,
    StrategySpecDeploymentCreateRequest,
    StrategySpecOneShotCandidateEvent,
    StrategySpecDeploymentDetailResponse,
    StrategySpecDeploymentListResponse,
    StrategySpecDeploymentPerformanceListResponse,
    StrategySpecDeploymentStartResponse,
    StrategySpecDeploymentSummary,
    StrategySpecScreenerDeploymentRequest,
    StrategySpecScreenerDeploymentResponse,
    StrategySpecDeploymentUpdateRequest,
    StrategySpecImportRequest,
    StrategySpecImportResponse,
    StrategySpecInstallUpdateRequest,
    StrategySpecInstallUpdateResponse,
    StrategySpecPackageDetailResponse,
    StrategySpecPackageListResponse,
    StrategySpecPerformanceDetailResponse,
    StrategySpecPerformanceSummaryResponse,
    StrategySpecRuntimeEventListResponse,
    StrategySpecRuntimeLogGroupsResponse,
    StrategySpecRuntimeParityShadowResponse,
    StrategySpecRuntimeSummaryResponse,
    StrategySpecRiskEEApplyResponse,
    StrategySpecRiskEEEditablePayload,
    StrategySpecRiskEEEditableApplyRequest,
    StrategySpecRiskEEOverlayRequest,
    StrategySpecRiskEESummaryResponse,
    StrategySpecRiskEEValidationResponse,
    StrategySpecRiskEESpecPayload,
    StrategySpecUpdateCheckRequest,
    StrategySpecUpdateCheckResponse,
    StrategySpecVersionSummary,
)
from .runtime_evaluation_schemas import (
    StrategySpecRuntimeBaselineRequest,
    StrategySpecRuntimeBaselineResponse,
    StrategySpecRuntimeDriftResponse,
    StrategySpecRuntimeEvaluationSettingsUpdateRequest,
    StrategySpecRuntimeEvaluationSettingsResponse,
    StrategySpecRuntimeManualLlmEvaluationRequest,
    StrategySpecRuntimeReportCatalogResponse,
    StrategySpecRuntimePeriodReportGenerateRequest,
    StrategySpecRuntimePeriodReportListResponse,
    StrategySpecRuntimePeriodReportPreviewResponse,
    StrategySpecRuntimePeriodReportSummary,
    StrategySpecRuntimeRecommendationResponse,
    StrategySpecRuntimeReportTaskRunListResponse,
    StrategySpecRuntimeReportListResponse,
    StrategySpecRuntimeReportSummary,
)
from .runtime_evaluation_service import StrategySpecRuntimeEvaluationService
from .service import (
    CloudAuthorizationForbiddenError,
    CloudAuthorizationRequiredError,
    StrategySpecService,
)

router = APIRouter(tags=["strategy-spec"])


def _parse_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _get_service(request: Request) -> StrategySpecService:
    service = getattr(request.app.state, "strategy_spec_service", None)
    if not isinstance(service, StrategySpecService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Spec service unavailable",
        )
    return service


def _get_evaluation_service(request: Request) -> StrategySpecRuntimeEvaluationService:
    path = request.url.path
    if not path.endswith("/evaluation/baseline"):
        raise HTTPException(410, detail={"code": "REPORTS_RETIRED", "redirect": "/reports"})

    service = getattr(request.app.state, "strategy_spec_runtime_evaluation_service", None)
    if not isinstance(service, StrategySpecRuntimeEvaluationService):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Strategy Spec runtime evaluation service unavailable",
        )
    return service


def _cloud_base_url_from_request(request: Request) -> str | None:
    del request
    return None


def _announce_runtime_ready(request: Request) -> None:
    signals = getattr(request.app.state, "readiness_signals", None)
    if signals is not None:
        # The first HTTP probe arrives after lifespan startup. Registry
        # registration may already have woken Risk before this API could serve.
        signals.notify("service.ready", "strategy-spec")
        request.app.state.readiness_signals = None


@router.get("/healthz")
async def healthz(request: Request) -> dict[str, str]:
    _announce_runtime_ready(request)
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> dict[str, str]:
    _announce_runtime_ready(request)
    return {"status": "ready"}


@router.post("/internal/runtime/risk-spec/reload")
async def reload_running_risk_specs(request: Request) -> dict[str, bool]:
    """Replay active SPEC EE registrations after a Risk-service restart."""

    service = _get_service(request)
    # ``synchronize_running_risk_spec_runtime`` also runs during normal
    # Strategy Spec startup, where an unavailable Risk client is harmless.
    # It is not harmless for this recovery action: returning success here
    # would make a freshly restarted Risk service stop retrying with an empty
    # in-memory registry.
    if service._risk_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="risk_spec_runtime_client_unavailable",
        )
    synced = await service.synchronize_running_risk_spec_runtime()
    if not synced:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="risk_spec_runtime_sync_failed",
        )
    return {"synced": True}


@router.get("/internal/runtime/risk-ee-spec")
async def active_risk_ee_specs_for_symbol(
    request: Request,
    symbol: str = Query(..., min_length=1),
    isolate_invalid_deployments: bool = Query(False),
) -> dict[str, object]:
    """Return the current effective Risk/EE SPECs that explicitly target a symbol.

    This is an internal recovery boundary for Risk.  The response contains only
    the compiled Risk/EE runtime payload, never a workflow definition.
    """

    service = _get_service(request)
    normalized_symbol = symbol.strip().upper()
    try:
        unavailable = [] if isolate_invalid_deployments else None
        if unavailable is None:
            records = await service.active_risk_runtime_records_for_symbol(normalized_symbol)
        else:
            records = await service.active_risk_runtime_records_for_symbol(
                normalized_symbol, unavailable_deployments=unavailable,
            )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="risk_ee_spec_snapshot_unavailable",
        ) from exc
    result = {"symbol": normalized_symbol, "records": records}
    if unavailable is not None:
        result["unavailableDeployments"] = unavailable
    return result


@router.get("/service-info")
async def service_info(request: Request) -> dict[str, object]:
    settings = request.app.state.settings
    return {
        "service": "strategy-spec-service",
        "version": settings.version,
        "schemaVersion": "spec.v2",
        "capabilities": {
            "import": True,
            "updateCheck": True,
            "deployment": True,
            "runtime": True,
            "performance": True,
        },
    }


@router.get(
    "/spec/cloud/workflows",
    response_model=StrategySpecCloudWorkflowListResponse,
)
async def list_cloud_workflows(
    request: Request,
) -> StrategySpecCloudWorkflowListResponse:
    try:
        return await _get_service(request).list_cloud_workflows(
            cloud_base_url=_cloud_base_url_from_request(request),
            cloud_request_headers=request.headers,
        )
    except CloudAuthorizationRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="cloud_auth_required",
        ) from exc
    except CloudAuthorizationForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="cloud_auth_forbidden",
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post(
    "/spec/cloud/workflows/import",
    response_model=StrategySpecBundleSaveResponse,
)
async def import_cloud_workflow(
    request: Request,
    payload: StrategySpecCloudWorkflowImportRequest,
) -> StrategySpecBundleSaveResponse:
    try:
        return await _get_service(request).import_cloud_workflow(
            payload,
            cloud_base_url=_cloud_base_url_from_request(request),
            cloud_request_headers=request.headers,
        )
    except CloudAuthorizationRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="cloud_auth_required",
        ) from exc
    except CloudAuthorizationForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="cloud_auth_forbidden",
        ) from exc
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post(
    "/spec/packages/from-spec",
    response_model=StrategySpecBundleSaveResponse,
)
async def create_package_from_spec(
    request: Request,
    payload: StrategySpecCreateFromSpecRequest,
) -> StrategySpecBundleSaveResponse:
    try:
        return await _get_service(request).create_package_from_spec(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post(
    "/spec/packages/import",
    response_model=StrategySpecImportResponse,
)
async def import_package(
    request: Request,
) -> StrategySpecImportResponse:
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if content_type.startswith("multipart/form-data"):
            form = await request.form()
            upload = form.get("file") or form.get("bundle")
            if not isinstance(upload, StarletteUploadFile):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="multipart import requires a 'file' upload field",
                )
            raw = await upload.read()
            if not raw:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="uploaded bundle file is empty",
                )
            try:
                bundle_payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="uploaded bundle file must be valid UTF-8 JSON",
                ) from exc
            payload = StrategySpecImportRequest(
                bundle=bundle_payload,
                source=str(form.get("source") or "manual_upload"),
                overwriteExisting=_parse_bool(form.get("overwriteExisting"), default=False),
            )
        else:
            payload = StrategySpecImportRequest.model_validate(await request.json())
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(include_url=False),
        ) from exc
    try:
        return await _get_service(request).import_bundle(payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/spec/packages",
    response_model=StrategySpecPackageListResponse,
)
async def list_packages(request: Request) -> StrategySpecPackageListResponse:
    try:
        return await _get_service(request).list_packages()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/spec/packages/{package_id}",
    response_model=StrategySpecPackageDetailResponse,
)
async def get_package(
    package_id: int,
    request: Request,
) -> StrategySpecPackageDetailResponse:
    try:
        response = await _get_service(request).get_package(package_id)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Stored Strategy Spec is invalid: {exc.errors()[0]['msg']}",
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    if response is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Package not found")
    return response


@router.delete(
    "/spec/packages/{package_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_package(
    package_id: int,
    request: Request,
) -> Response:
    try:
        await _get_service(request).delete_package(package_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/spec/versions/{version_id}",
    response_model=StrategySpecVersionSummary,
)
async def get_version(
    version_id: int,
    request: Request,
) -> StrategySpecVersionSummary:
    try:
        response = await _get_service(request).get_version(version_id)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    if response is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Version not found")
    return response


@router.get(
    "/spec/versions/{version_id}/risk-ee/editable",
    response_model=StrategySpecRiskEEEditablePayload,
)
async def get_version_risk_ee_editable(
    version_id: int,
    request: Request,
) -> StrategySpecRiskEEEditablePayload:
    try:
        return await _get_service(request).get_version_risk_ee_editable(version_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        issue = exc.errors()[0]
        path = ".".join(str(part) for part in issue.get("loc", ()))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Stored Strategy Spec validation failed at {path}: {issue['msg']}",
        ) from exc
    except SpecUpgradeRequiredError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=exc.guidance.model_dump(by_alias=True, mode="json", exclude_none=True)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=str(exc)) from exc


@router.post(
    "/spec/versions/{version_id}/risk-ee/editable/resolve",
    response_model=StrategySpecRiskEESpecPayload,
)
async def resolve_version_risk_ee_editable(
    version_id: int,
    payload: StrategySpecRiskEEEditablePayload,
    request: Request,
) -> StrategySpecRiskEESpecPayload:
    try:
        return await _get_service(request).resolve_version_risk_ee_editable(
            version_id,
            payload,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        issue = exc.errors()[0]
        path = ".".join(str(part) for part in issue.get("loc", ()))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Stored Strategy Spec validation failed at {path}: {issue['msg']}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post(
    "/spec/packages/check-updates",
    response_model=StrategySpecUpdateCheckResponse,
)
async def check_updates(
    request: Request,
    payload: StrategySpecUpdateCheckRequest,
) -> StrategySpecUpdateCheckResponse:
    try:
        return await _get_service(request).check_updates(
            payload,
            cloud_request_headers=request.headers,
        )
    except CloudAuthorizationRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="cloud_auth_required",
        ) from exc
    except CloudAuthorizationForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="cloud_auth_forbidden",
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/spec/packages/{package_id}/updates",
    response_model=StrategySpecUpdateCheckResponse,
)
async def get_updates_for_package(
    package_id: int,
    request: Request,
    cloud_base_url: str | None = None,
    channel: str | None = None,
) -> StrategySpecUpdateCheckResponse:
    payload = StrategySpecUpdateCheckRequest(
        packageIds=[package_id],
        cloudBaseUrl=cloud_base_url,
        channel=channel,
    )
    try:
        return await _get_service(request).check_updates(
            payload,
            cloud_request_headers=request.headers,
        )
    except CloudAuthorizationRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="cloud_auth_required",
        ) from exc
    except CloudAuthorizationForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="cloud_auth_forbidden",
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post(
    "/spec/packages/{package_id}/install-update",
    response_model=StrategySpecInstallUpdateResponse,
)
async def install_update(
    package_id: int,
    request: Request,
    payload: StrategySpecInstallUpdateRequest,
) -> StrategySpecInstallUpdateResponse:
    try:
        return await _get_service(request).install_update(
            package_id,
            payload,
            cloud_request_headers=request.headers,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Package not found") from exc
    except SpecUpgradeRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.guidance.model_dump(by_alias=True, mode="json"),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post(
    "/spec/deployments",
    response_model=StrategySpecDeploymentSummary,
)
async def create_deployment(
    request: Request,
    payload: StrategySpecDeploymentCreateRequest,
) -> StrategySpecDeploymentSummary:
    try:
        return await _get_service(request).create_deployment(payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Package not found") from exc
    except ValueError as exc:
        detail = str(exc)
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
                if detail == "screener_deployment_symbol_already_active"
                else status.HTTP_400_BAD_REQUEST
            ),
            detail=detail,
        ) from exc


@router.post(
    "/internal/spec/deployments/from-screener-event",
    response_model=StrategySpecScreenerDeploymentResponse,
)
async def create_deployment_from_screener_event(
    request: Request,
    payload: StrategySpecScreenerDeploymentRequest,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1),
) -> StrategySpecScreenerDeploymentResponse:
    try:
        return await _get_service(request).create_deployment_from_screener_event(
            payload,
            idempotency_key=idempotency_key,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except BrokerCapabilityError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except BrokerConnectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        detail = str(exc)
        conflict = detail in {
            "screener_deployment_max_active_reached",
            "screener_deployment_symbol_already_active",
            "screener_deployment_symbol_cooldown_active",
        }
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT if conflict else status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=detail,
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get(
    "/spec/deployments",
    response_model=StrategySpecDeploymentListResponse,
)
async def list_deployments(request: Request) -> StrategySpecDeploymentListResponse:
    return await _get_service(request).list_deployments()


async def _timed_view_read(stage, deployment_id, section, operation):
    started = time.perf_counter()
    outcome = "error"
    try:
        result = await operation
        outcome = "ok"
        return result
    finally:
        logging.getLogger(__name__).info(
            "strategy_spec.deployment_view.stage",
            extra={"stage": stage, "deployment_id": deployment_id, "section": section,
                   "elapsed_ms": round((time.perf_counter() - started) * 1000, 3), "outcome": outcome},
        )


@router.get("/spec/deployments/{deployment_id}/view", summary="Read only the visible deployment detail section")
async def get_deployment_view(
    deployment_id: int,
    request: Request,
    section: Literal["overview", "trades", "performance", "events", "configuration"] = Query("overview"),
    start_time: str | None = Query(None),
    end_time: str | None = Query(None),
    orders_page: int = Query(1, ge=1),
    orders_page_size: int = Query(10, ge=1, le=50),
) -> dict[str, Any]:
    """Presentation projection; all calculations and mutation gates stay in the existing service."""
    service = _get_service(request)
    try:
        if section == "configuration":
            return await _timed_view_read("configuration", deployment_id, section,
                service.get_deployment_configuration_view(deployment_id))
        deployment = await _timed_view_read("deployment", deployment_id, section,
            service.get_deployment(deployment_id))
        if deployment is None:
            raise KeyError("deployment not found")
        result: dict[str, Any] = {"deployment": deployment.model_dump(by_alias=True, mode="json", exclude={"runtime_override", "compatibility_snapshot", "deployment_validation"})}
        # These independent reads used to add their I/O latencies. Keep the
        # existing calculations/contracts, but wait for both concurrently.
        async def read_logs():
            return await _timed_view_read("runtime_logs", deployment_id, section,
                service.get_runtime_log_groups(
                    deployment_id, limit=3 if section == "overview" else 20,
                    load_history_snapshots=section == "events", compact_payload=True,
                ))

        async def read_performance():
            try:
                return await _timed_view_read("performance", deployment_id, section,
                    service.get_deployment_performance(
                        deployment_id, start_time=start_time, end_time=end_time,
                        orders_page=orders_page, orders_page_size=orders_page_size if section == "trades" else 1,
                    ))
            except HTTPException as exc:
                code = (exc.detail.get("code") if isinstance(exc.detail, dict)
                        else str(exc.detail).split(":", 1)[0])
                unavailable = exc.status_code == 503 or (
                    exc.status_code == 409 and code in {"ACCOUNT_SCOPE_CHANGED", "DAILY_METRICS_NOT_READY"}
                )
                if section != "overview" or not unavailable:
                    raise
                # Runtime/configuration inspection does not depend on the
                # current account ledger. Preserve its rejection separately;
                # never replace missing performance with zero or a cached scope.
                result["performanceError"] = {"status": exc.status_code, "detail": exc.detail}
                return None

        groups = performance = None
        if section == "overview":
            # Cancel/join sibling work on error or client cancellation; never
            # leave a failed view's expensive read running in the background.
            tasks = [asyncio.create_task(read_logs()), asyncio.create_task(read_performance())]
            try:
                groups, performance = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        elif section == "events":
            groups = await read_logs()
        else:
            performance = await read_performance()
        if groups is not None:
            result["runtimeLogGroups"] = groups.model_dump(by_alias=True, mode="json")
        if performance is not None:
            excluded = {"by_day"} if section == "trades" else {"recent_orders", "position_groups"} if section == "performance" else {"by_day"}
            result["performance"] = performance.model_dump(by_alias=True, mode="json", exclude=excluded)
            if section == "overview":
                result["performance"]["positionGroups"] = [
                    item for item in result["performance"].get("positionGroups", []) if item.get("status") == "open"
                ][:3]
        return result
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Deployment not found") from exc
    except ValidationError as exc:
        raise HTTPException(status_code=409, detail=f"Stored Strategy Spec is invalid: {exc.errors()[0]['msg']}") from exc


@router.get(
    "/spec/deployments/{deployment_id}/detail",
    response_model=StrategySpecDeploymentDetailResponse,
)
async def get_deployment_detail(
    deployment_id: int,
    request: Request,
    start_time: str | None = Query(default=None, alias="start_time"),
    end_time: str | None = Query(default=None, alias="end_time"),
    orders_page: int = Query(default=1, alias="orders_page", ge=1),
    orders_page_size: int = Query(default=20, alias="orders_page_size", ge=1, le=200),
    runtime_log_limit: int = Query(default=4, alias="runtime_log_limit", ge=1, le=20),
) -> StrategySpecDeploymentDetailResponse:
    try:
        return await _get_service(request).get_deployment_detail(
            deployment_id,
            start_time=start_time,
            end_time=end_time,
            orders_page=orders_page,
            orders_page_size=orders_page_size,
            runtime_log_limit=runtime_log_limit,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Stored Strategy Spec is invalid: {exc.errors()[0]['msg']}",
        ) from exc


@router.get(
    "/spec/deployments/{deployment_id}",
    response_model=StrategySpecDeploymentSummary,
)
async def get_deployment(
    deployment_id: int,
    request: Request,
) -> StrategySpecDeploymentSummary:
    response = await _get_service(request).get_deployment(deployment_id)
    if response is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found")
    return response


@router.get(
    "/spec/deployments/{deployment_id}/ml/overview",
    response_model=MlStrategyDeploymentOverviewResponse,
)
async def get_ml_deployment_overview(
    deployment_id: int,
    request: Request,
) -> MlStrategyDeploymentOverviewResponse:
    try:
        return await _get_service(request).get_ml_deployment_overview(deployment_id)
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Deployment not found",
        ) from exc
    except (ValueError, MlStrategyPackageError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc


@router.post(
    "/spec/deployments/{deployment_id}/ml/observation-report:seal",
    response_model=MlObservationReportSealResponse,
)
async def seal_ml_observation_report(
    deployment_id: int,
    payload: MlObservationReportSealRequest,
    request: Request,
) -> MlObservationReportSealResponse:
    try:
        envelope = await _get_service(request).seal_ml_observation_report(
            deployment_id,
            research_run_id=payload.research_run_id,
        )
        return MlObservationReportSealResponse(envelope=envelope)
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Deployment not found",
        ) from exc


@router.post(
    "/spec/deployments/{deployment_id}/ml/paper-report:seal",
    response_model=MlPaperReportSealResponse,
)
async def seal_ml_paper_report(
    deployment_id: int,
    payload: MlObservationReportSealRequest,
    request: Request,
) -> MlPaperReportSealResponse:
    try:
        envelope = await _get_service(request).seal_ml_paper_report(
            deployment_id,
            research_run_id=payload.research_run_id,
        )
        return MlPaperReportSealResponse(envelope=envelope)
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Deployment not found",
        ) from exc
    except (ValueError, MlStrategyPackageError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except (ValueError, MlStrategyPackageError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.delete(
    "/spec/deployments/{deployment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_deployment(
    deployment_id: int,
    request: Request,
) -> Response:
    try:
        await _get_service(request).delete_deployment(deployment_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/spec/deployments/{deployment_id}",
    response_model=StrategySpecDeploymentSummary,
)
async def update_deployment(
    deployment_id: int,
    payload: StrategySpecDeploymentUpdateRequest,
    request: Request,
) -> StrategySpecDeploymentSummary:
    try:
        return await _get_service(request).update_deployment(deployment_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
                if code
                in {
                    "ml_strategy_deployment_revision_conflict",
                    "ml_strategy_version_change_requires_stopped_deployment",
                    "strategy_deployment_revision_conflict",
                    "strategy_deployment_version_has_unsettled_execution",
                    "strategy_deployment_target_hash_conflict",
                }
                else status.HTTP_400_BAD_REQUEST
            ),
            detail=code,
        ) from exc


@router.post(
    "/spec/deployments/{deployment_id}/ml/rollback",
    response_model=StrategySpecDeploymentSummary,
)
async def rollback_ml_deployment(
    deployment_id: int,
    payload: MlStrategyRollbackRequest,
    request: Request,
) -> StrategySpecDeploymentSummary:
    try:
        return await _get_service(request).rollback_ml_deployment(deployment_id, payload)
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/spec/deployments/{deployment_id}/start",
    response_model=StrategySpecDeploymentStartResponse,
)
async def start_deployment(
    deployment_id: int,
    request: Request,
) -> StrategySpecDeploymentStartResponse:
    try:
        deployment = await _get_service(request).start_deployment(deployment_id)
        return StrategySpecDeploymentStartResponse(
            deploymentId=deployment.deployment_id,
            status="running",
            accepted=True,
        )
    except BrokerSwitchGateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_payload(),
        ) from exc
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except BrokerCapabilityError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.to_payload()) from exc
    except BrokerConnectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=exc.to_payload(),
        ) from exc
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
                if code in {"one_shot_waiting_for_symbol", "strategy_deployment_revision_conflict"}
                else status.HTTP_400_BAD_REQUEST
            ),
            detail=code,
        ) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post(
    "/spec/deployments/{deployment_id}/entries",
    response_model=StrategySpecDeploymentSummary,
)
async def set_deployment_entries_paused(
    deployment_id: int,
    payload: StrategySpecDeploymentEntriesRequest,
    request: Request,
) -> StrategySpecDeploymentSummary:
    try:
        return await _get_service(request).set_deployment_entries_paused(
            deployment_id, paused=payload.paused, expected_version=payload.expected_deployment_version,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Deployment not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post(
    "/spec/deployments/{deployment_id}/stop",
    response_model=StrategySpecDeploymentSummary,
)
async def stop_deployment(
    deployment_id: int,
    request: Request,
) -> StrategySpecDeploymentSummary:
    try:
        return await _get_service(request).stop_deployment(deployment_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc


@router.post(
    "/spec/deployments/{deployment_id}/one-shot/cancel",
    response_model=StrategySpecDeploymentSummary,
)
async def cancel_one_shot(
    deployment_id: int, request: Request
) -> StrategySpecDeploymentSummary:
    try:
        return await _get_service(request).cancel_one_shot(deployment_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/internal/spec/one-shot/candidates",
    response_model=list[StrategySpecDeploymentSummary],
)
async def deliver_one_shot_candidate(
    payload: StrategySpecOneShotCandidateEvent, request: Request
) -> list[StrategySpecDeploymentSummary]:
    return await _get_service(request).deliver_one_shot_candidate(payload)


@router.get(
    "/spec/deployments/{deployment_id}/risk-ee/summary",
    response_model=StrategySpecRiskEESummaryResponse,
)
async def get_risk_ee_summary(
    deployment_id: int,
    request: Request,
) -> StrategySpecRiskEESummaryResponse:
    try:
        return await _get_service(request).get_effective_risk_ee(deployment_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except SpecUpgradeRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.guidance.model_dump(by_alias=True, mode="json"),
        ) from exc


@router.get(
    "/spec/deployments/{deployment_id}/effective-risk-ee",
    response_model=StrategySpecRiskEESummaryResponse,
)
async def get_effective_risk_ee(
    deployment_id: int,
    request: Request,
) -> StrategySpecRiskEESummaryResponse:
    try:
        return await _get_service(request).get_effective_risk_ee(deployment_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except SpecUpgradeRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.guidance.model_dump(by_alias=True, mode="json"),
        ) from exc


@router.post(
    "/spec/deployments/{deployment_id}/risk-ee/validate",
    response_model=StrategySpecRiskEEValidationResponse,
)
async def validate_risk_ee_overlay(
    deployment_id: int,
    payload: StrategySpecRiskEEOverlayRequest,
    request: Request,
) -> StrategySpecRiskEEValidationResponse:
    try:
        return await _get_service(request).validate_risk_ee_overlay(deployment_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put(
    "/spec/deployments/{deployment_id}/risk-ee/overlay",
    response_model=StrategySpecRiskEEApplyResponse,
)
async def save_risk_ee_overlay(
    deployment_id: int,
    payload: StrategySpecRiskEEOverlayRequest,
    request: Request,
) -> StrategySpecRiskEEApplyResponse:
    try:
        return await _get_service(request).apply_risk_ee_overlay(deployment_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/spec/deployments/{deployment_id}/risk-ee/apply",
    response_model=StrategySpecRiskEEApplyResponse,
)
async def apply_risk_ee_overlay(
    deployment_id: int,
    payload: StrategySpecRiskEEOverlayRequest,
    request: Request,
) -> StrategySpecRiskEEApplyResponse:
    try:
        return await _get_service(request).apply_risk_ee_overlay(deployment_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/spec/deployments/{deployment_id}/risk-ee/editable/apply",
    response_model=StrategySpecRiskEEApplyResponse,
)
async def apply_risk_ee_editable(
    deployment_id: int,
    payload: StrategySpecRiskEEEditableApplyRequest,
    request: Request,
) -> StrategySpecRiskEEApplyResponse:
    try:
        return await _get_service(request).apply_risk_ee_editable(deployment_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/spec/runtime/events",
    response_model=StrategySpecRuntimeEventListResponse,
)
async def list_runtime_events(
    request: Request,
    deployment_id: int | None = None,
    event_type: str | None = None,
    limit: int = 50,
) -> StrategySpecRuntimeEventListResponse:
    return await _get_service(request).list_runtime_events(
        deployment_id=deployment_id,
        event_type=event_type,
        limit=limit,
    )


@router.get(
    "/spec/deployments/{deployment_id}/runtime-parity-shadow",
    response_model=StrategySpecRuntimeParityShadowResponse,
)
async def get_runtime_parity_shadow(
    deployment_id: int,
    request: Request,
) -> StrategySpecRuntimeParityShadowResponse:
    try:
        return await _get_service(request).get_runtime_parity_shadow(deployment_id)
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Deployment not found",
        ) from exc


@router.get(
    "/spec/deployments/{deployment_id}/runtime-log-groups",
    response_model=StrategySpecRuntimeLogGroupsResponse,
)
async def get_runtime_log_groups(
    deployment_id: int,
    request: Request,
    limit: int = 4,
    recover_market_data: bool = Query(False),
    include_history: bool = Query(False),
    compact: bool = Query(True),
) -> StrategySpecRuntimeLogGroupsResponse:
    try:
        return await _get_service(request).get_runtime_log_groups(
            deployment_id,
            limit=limit,
            recover_market_data=recover_market_data,
            load_history_snapshots=include_history,
            compact_payload=compact,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc


@router.get(
    "/spec/runtime/summary",
    response_model=StrategySpecRuntimeSummaryResponse,
)
async def get_runtime_summary(request: Request) -> StrategySpecRuntimeSummaryResponse:
    return await _get_service(request).get_runtime_summary()


@router.get(
    "/spec/performance/summary",
    response_model=StrategySpecPerformanceSummaryResponse,
)
async def get_performance_summary(request: Request) -> StrategySpecPerformanceSummaryResponse:
    return await _get_service(request).get_performance_summary()


@router.get(
    "/spec/performance/deployments",
    response_model=StrategySpecDeploymentPerformanceListResponse,
)
async def list_deployment_performance(
    request: Request,
    start_time: str | None = Query(default=None, alias="start_time"),
    end_time: str | None = Query(default=None, alias="end_time"),
    scope_kind: str = Query(default="deployment", pattern="^(deployment|package)$"),
) -> StrategySpecDeploymentPerformanceListResponse:
    return await _get_service(request).list_deployment_performance(
        start_time=start_time,
        end_time=end_time,
        scope_kind=scope_kind,
    )


@router.get(
    "/spec/packages/{package_id}/performance",
    response_model=StrategySpecPerformanceDetailResponse,
)
async def get_package_performance(
    package_id: int,
    request: Request,
    start_time: str | None = Query(default=None, alias="start_time"),
    end_time: str | None = Query(default=None, alias="end_time"),
    orders_page: int = Query(default=1, alias="orders_page", ge=1),
    orders_page_size: int = Query(default=20, alias="orders_page_size", ge=1, le=200),
) -> StrategySpecPerformanceDetailResponse:
    try:
        return await _get_service(request).get_package_performance(
            package_id,
            start_time=start_time,
            end_time=end_time,
            orders_page=orders_page,
            orders_page_size=orders_page_size,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Package not found") from exc


@router.get(
    "/spec/deployments/{deployment_id}/performance",
    response_model=StrategySpecPerformanceDetailResponse,
)
async def get_deployment_performance(
    deployment_id: int,
    request: Request,
    start_time: str | None = Query(default=None, alias="start_time"),
    end_time: str | None = Query(default=None, alias="end_time"),
    orders_page: int = Query(default=1, alias="orders_page", ge=1),
    orders_page_size: int = Query(default=20, alias="orders_page_size", ge=1, le=200),
) -> StrategySpecPerformanceDetailResponse:
    try:
        return await _get_service(request).get_deployment_performance(
            deployment_id,
            start_time=start_time,
            end_time=end_time,
            orders_page=orders_page,
            orders_page_size=orders_page_size,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc


@router.get(
    "/spec/runtime/evaluation/settings",
    response_model=StrategySpecRuntimeEvaluationSettingsResponse,
)
async def get_runtime_evaluation_settings(
    request: Request,
) -> StrategySpecRuntimeEvaluationSettingsResponse:
    settings, updated_at = await _get_evaluation_service(request).get_settings()
    return StrategySpecRuntimeEvaluationSettingsResponse(settings=settings, updatedAt=updated_at)


@router.put(
    "/spec/runtime/evaluation/settings",
    response_model=StrategySpecRuntimeEvaluationSettingsResponse,
)
async def save_runtime_evaluation_settings(
    payload: StrategySpecRuntimeEvaluationSettingsUpdateRequest,
    request: Request,
) -> StrategySpecRuntimeEvaluationSettingsResponse:
    settings, updated_at = await _get_evaluation_service(request).save_settings(payload)
    return StrategySpecRuntimeEvaluationSettingsResponse(settings=settings, updatedAt=updated_at)


@router.get(
    "/spec/deployments/{deployment_id}/evaluation/baseline",
    response_model=StrategySpecRuntimeBaselineResponse,
)
async def get_runtime_evaluation_baseline(
    deployment_id: int,
    request: Request,
) -> StrategySpecRuntimeBaselineResponse:
    try:
        return await _get_evaluation_service(request).get_baseline(deployment_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Baseline not found") from exc


@router.put(
    "/spec/deployments/{deployment_id}/evaluation/baseline",
    response_model=StrategySpecRuntimeBaselineResponse,
)
async def save_runtime_evaluation_baseline(
    deployment_id: int,
    payload: StrategySpecRuntimeBaselineRequest,
    request: Request,
) -> StrategySpecRuntimeBaselineResponse:
    return await _get_evaluation_service(request).save_baseline(deployment_id, payload)


@router.post("/spec/runtime/reports/scheduled/run")
async def run_scheduled_runtime_reports(request: Request) -> dict[str, object]:
    try:
        reports = await _get_evaluation_service(request).run_scheduled_reports_with_log()
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return {
        "ok": True,
        "generatedCount": len(reports),
        "reportIds": [report.report_id for report in reports if report.report_id],
    }


@router.get(
    "/spec/runtime/reports/preview",
    response_model=StrategySpecRuntimePeriodReportPreviewResponse,
)
async def preview_runtime_period_report(
    request: Request,
    period_type: str = "daily",
    period_start: str | None = None,
    period_end: str | None = None,
) -> StrategySpecRuntimePeriodReportPreviewResponse:
    try:
        payload = StrategySpecRuntimePeriodReportGenerateRequest(
            periodType=period_type,
            periodStart=period_start,
            periodEnd=period_end,
            includeLlm=False,
        )
        return await _get_evaluation_service(request).preview_period_report(payload)
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/spec/runtime/report-catalog",
    response_model=StrategySpecRuntimeReportCatalogResponse,
)
async def list_runtime_report_catalog(
    request: Request,
    category: str | None = None,
    period_type: str | None = None,
    strategy: str | None = None,
    limit: int = 10,
    offset: int = 0,
) -> StrategySpecRuntimeReportCatalogResponse:
    items, total, strategies = await _get_evaluation_service(request).list_report_catalog(
        category=category,
        period_type=period_type,
        strategy=strategy,
        limit=limit,
        offset=offset,
    )
    return StrategySpecRuntimeReportCatalogResponse(
        items=items,
        total=total,
        limit=max(1, min(int(limit), 50)),
        offset=max(0, int(offset)),
        strategies=strategies,
    )


@router.get(
    "/spec/runtime/reports",
    response_model=StrategySpecRuntimePeriodReportListResponse,
)
async def list_runtime_period_reports(
    request: Request,
    period_type: str | None = None,
    limit: int = 50,
) -> StrategySpecRuntimePeriodReportListResponse:
    items, total = await _get_evaluation_service(request).list_period_reports(
        period_type=period_type,
        limit=limit,
    )
    return StrategySpecRuntimePeriodReportListResponse(items=items, total=total)


@router.get(
    "/spec/runtime/reports/task-runs",
    response_model=StrategySpecRuntimeReportTaskRunListResponse,
)
async def list_runtime_report_task_runs(
    request: Request,
    limit: int = 50,
) -> StrategySpecRuntimeReportTaskRunListResponse:
    items, total = await _get_evaluation_service(request).list_task_runs(limit=limit)
    return StrategySpecRuntimeReportTaskRunListResponse(items=items, total=total)


@router.get(
    "/spec/runtime/reports/{report_id}",
    response_model=StrategySpecRuntimePeriodReportSummary,
)
async def get_runtime_period_report(
    report_id: str,
    request: Request,
) -> StrategySpecRuntimePeriodReportSummary:
    try:
        return await _get_evaluation_service(request).get_period_report(report_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc


@router.post(
    "/spec/runtime/reports/{report_id}/llm-evaluation",
    response_model=StrategySpecRuntimePeriodReportSummary,
    status_code=status.HTTP_202_ACCEPTED,
)
async def evaluate_runtime_period_report_with_llm(
    report_id: str,
    request: Request,
) -> StrategySpecRuntimePeriodReportSummary:
    try:
        return await _get_evaluation_service(request).request_period_report_llm_evaluation(
            report_id
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc


@router.put(
    "/spec/runtime/reports/{report_id}/manual-llm-evaluation",
    response_model=StrategySpecRuntimePeriodReportSummary,
)
async def save_runtime_period_report_manual_llm_evaluation(
    report_id: str,
    payload: StrategySpecRuntimeManualLlmEvaluationRequest,
    request: Request,
) -> StrategySpecRuntimePeriodReportSummary:
    try:
        return await _get_evaluation_service(request).save_period_report_manual_llm_evaluation(report_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/spec/runtime/evaluation/reports",
    response_model=StrategySpecRuntimeReportListResponse,
)
async def list_runtime_evaluation_reports(
    request: Request,
    deployment_id: int | None = None,
    period_type: str | None = None,
    limit: int = 50,
) -> StrategySpecRuntimeReportListResponse:
    items, total = await _get_evaluation_service(request).list_reports(
        deployment_id=deployment_id,
        period_type=period_type,
        limit=limit,
    )
    return StrategySpecRuntimeReportListResponse(items=items, total=total)


@router.get(
    "/spec/runtime/evaluation/reports/{report_id}",
    response_model=StrategySpecRuntimeReportSummary,
)
async def get_runtime_evaluation_report(
    report_id: str,
    request: Request,
) -> StrategySpecRuntimeReportSummary:
    try:
        return await _get_evaluation_service(request).get_report(report_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc


@router.post(
    "/spec/runtime/evaluation/reports/{report_id}/llm-evaluation",
    response_model=StrategySpecRuntimeReportSummary,
    status_code=status.HTTP_202_ACCEPTED,
)
async def evaluate_runtime_evaluation_report_with_llm(
    report_id: str,
    request: Request,
) -> StrategySpecRuntimeReportSummary:
    try:
        return await _get_evaluation_service(request).request_report_llm_evaluation(
            report_id
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc


@router.put(
    "/spec/runtime/evaluation/reports/{report_id}/manual-llm-evaluation",
    response_model=StrategySpecRuntimeReportSummary,
)
async def save_runtime_evaluation_report_manual_llm_evaluation(
    report_id: str,
    payload: StrategySpecRuntimeManualLlmEvaluationRequest,
    request: Request,
) -> StrategySpecRuntimeReportSummary:
    try:
        return await _get_evaluation_service(request).save_report_manual_llm_evaluation(report_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get(
    "/spec/deployments/{deployment_id}/evaluation/drift",
    response_model=StrategySpecRuntimeDriftResponse,
)
async def get_runtime_evaluation_drift(
    deployment_id: int,
    request: Request,
) -> StrategySpecRuntimeDriftResponse:
    try:
        return await _get_evaluation_service(request).get_drift(deployment_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deployment not found") from exc


@router.get(
    "/spec/deployments/{deployment_id}/evaluation/recommendation",
    response_model=StrategySpecRuntimeRecommendationResponse,
)
async def get_runtime_evaluation_recommendation(
    deployment_id: int,
    request: Request,
) -> StrategySpecRuntimeRecommendationResponse:
    recommendation, summary, report = await _get_evaluation_service(request).get_recommendation(deployment_id)
    return StrategySpecRuntimeRecommendationResponse(
        deploymentId=deployment_id,
        recommendation=recommendation,
        summary=summary,
        report=report,
    )

