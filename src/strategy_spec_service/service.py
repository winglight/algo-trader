"""Core import, query, and update logic for the Strategy Spec service."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from urllib.parse import urlencode

import httpx
from pydantic import ValidationError

from src.common.schemas import (
    StrategyPackageBundle,
    StrategyPackageManifest,
    StrategySpecCompatibilityReport,
    StrategySpecDocument,
    StrategySpecReleaseMetadata,
    compute_strategy_spec_hash,
)

from .repository import StrategySpecRepository
from .schemas import (
    StrategySpecBundleResponse,
    StrategySpecBundleSaveRequest,
    StrategySpecBundleSaveResponse,
    StrategySpecCloudWorkflowImportRequest,
    StrategySpecCloudWorkflowListResponse,
    StrategySpecCloudWorkflowSummary,
    StrategySpecCreateFromSpecRequest,
    StrategySpecDeploymentCreateRequest,
    StrategySpecDeploymentListResponse,
    StrategySpecDeploymentSummary,
    StrategySpecCloudReleaseMetadata,
    StrategySpecImportIssue,
    StrategySpecImportRequest,
    StrategySpecImportResponse,
    StrategySpecImportSummary,
    StrategySpecInstallUpdateRequest,
    StrategySpecInstallUpdateResponse,
    StrategySpecPackageDetailResponse,
    StrategySpecPackageListResponse,
    StrategySpecPackageSummary,
    StrategySpecPerformanceSummaryResponse,
    StrategySpecRuntimeEventListResponse,
    StrategySpecRuntimeEventSummary,
    StrategySpecRuntimeSummaryResponse,
    StrategySpecUpdateCheckItem,
    StrategySpecUpdateCheckRequest,
    StrategySpecUpdateCheckResponse,
    StrategySpecVersionSummary,
)


class StrategySpecService:
    """Provide bundle persistence and cloud update checks."""

    def __init__(
        self,
        repository: StrategySpecRepository | None = None,
        *,
        request_timeout: float = 10.0,
        cloud_base_url: str | None = None,
    ) -> None:
        self._repository = repository
        self._request_timeout = request_timeout
        self._cloud_base_url = (cloud_base_url or "").strip().rstrip("/") or None

    @property
    def repository(self) -> StrategySpecRepository:
        if self._repository is None:
            raise RuntimeError("Strategy Spec repository is not configured")
        return self._repository

    async def create_package_from_spec(
        self,
        request: StrategySpecCreateFromSpecRequest,
    ) -> StrategySpecBundleSaveResponse:
        bundle = self._build_bundle_from_spec(request)
        import_request = StrategySpecImportRequest(
            bundle=bundle,
            source="inline_json",
            overwriteExisting=request.overwrite_existing,
        )
        import_result = await self.import_bundle(import_request)
        if not import_result.accepted:
            raise ValueError("spec bundle import failed validation")
        return await self._build_bundle_save_response(
            package_key=bundle.release_metadata.package_key,
            version_label=bundle.release_metadata.version_label,
            import_result=import_result,
        )

    async def import_bundle(
        self,
        request: StrategySpecImportRequest,
        *,
        installed_from_release_uri: str | None = None,
        update_channel: str | None = None,
    ) -> StrategySpecImportResponse:
        bundle = request.bundle
        issues: list[StrategySpecImportIssue] = []

        computed_hash = compute_strategy_spec_hash(bundle.normalized_spec)
        release_hash = bundle.release_metadata.spec_hash
        if computed_hash != release_hash:
            issues.append(
                StrategySpecImportIssue(
                    severity="error",
                    path="bundle.releaseMetadata.specHash",
                    message="release metadata specHash does not match normalizedSpec hash",
                )
            )

        manifest_schema = bundle.manifest.schema_version
        release_schema = bundle.release_metadata.schema_version
        if manifest_schema != release_schema:
            issues.append(
                StrategySpecImportIssue(
                    severity="error",
                    path="bundle.manifest.schemaVersion",
                    message="manifest schemaVersion does not match release metadata",
                )
            )

        metadata_name = bundle.normalized_spec.metadata.name.strip()
        if not metadata_name:
            issues.append(
                StrategySpecImportIssue(
                    severity="error",
                    path="bundle.normalizedSpec.metadata.name",
                    message="normalizedSpec metadata.name is required",
                )
            )

        package_metadata_name = str(bundle.manifest.metadata.get("name") or "").strip()
        if package_metadata_name and package_metadata_name != metadata_name:
            issues.append(
                StrategySpecImportIssue(
                    severity="warning",
                    path="bundle.manifest.metadata.name",
                    message="manifest metadata.name differs from normalizedSpec metadata.name",
                )
            )

        compatible = (
            all(report.compatible for report in bundle.compatibility_reports)
            if bundle.compatibility_reports
            else True
        )
        if not compatible:
            issues.append(
                StrategySpecImportIssue(
                    severity="warning",
                    path="bundle.compatibilityReports",
                    message="bundle contains compatibility reports marked incompatible",
                )
            )

        summary = StrategySpecImportSummary(
            packageKey=bundle.release_metadata.package_key,
            versionLabel=bundle.release_metadata.version_label,
            schemaVersion=bundle.release_metadata.schema_version,
            specHash=computed_hash,
            workflowName=metadata_name,
            compatibilityReportCount=len(bundle.compatibility_reports),
        )
        has_error = any(issue.severity == "error" for issue in issues)
        response = StrategySpecImportResponse(
            ok=not has_error,
            accepted=not has_error,
            summary=summary,
            issues=issues,
        )
        if has_error:
            return response
        await self.repository.import_bundle(
            bundle=bundle,
            source=request.source,
            overwrite_existing=request.overwrite_existing,
            installed_from_release_uri=installed_from_release_uri,
            update_channel=update_channel,
        )
        return response

    async def list_packages(self) -> StrategySpecPackageListResponse:
        rows = await self.repository.list_packages()
        return StrategySpecPackageListResponse(
            items=[StrategySpecPackageSummary.model_validate(row) for row in rows]
        )

    async def get_package(self, package_id: int) -> StrategySpecPackageDetailResponse | None:
        package = await self.repository.get_package(package_id)
        if package is None:
            return None
        versions = await self.repository.list_versions_for_package(package_id)
        return StrategySpecPackageDetailResponse(
            package=StrategySpecPackageSummary.model_validate(package),
            versions=[StrategySpecVersionSummary.model_validate(item) for item in versions],
        )

    async def get_version(self, version_id: int) -> StrategySpecVersionSummary | None:
        row = await self.repository.get_version(version_id)
        if row is None:
            return None
        return StrategySpecVersionSummary.model_validate(row)

    async def get_version_bundle(self, version_id: int) -> StrategySpecBundleResponse | None:
        version = await self.repository.get_version(version_id)
        if version is None:
            return None
        bundle = await self.repository.get_version_bundle(version_id)
        if bundle is None:
            return None
        return StrategySpecBundleResponse(
            packageId=int(version["package_id"]),
            versionId=version_id,
            bundle=bundle,
        )

    async def save_version_bundle(
        self,
        version_id: int,
        request: StrategySpecBundleSaveRequest,
    ) -> StrategySpecBundleSaveResponse:
        version = await self.repository.get_version(version_id)
        if version is None:
            raise KeyError("version not found")
        package = await self.repository.get_package(int(version["package_id"]))
        if package is None:
            raise KeyError("package not found")
        bundle = request.bundle
        if bundle.release_metadata.package_key != str(package["package_key"]):
            raise ValueError("bundle packageKey does not match target package")
        if bundle.release_metadata.version_label != str(version["version_label"]):
            raise ValueError("bundle versionLabel does not match target version")
        import_request = StrategySpecImportRequest(
            bundle=bundle,
            source="inline_json",
            overwriteExisting=True,
        )
        import_result = await self.import_bundle(import_request)
        if not import_result.accepted:
            raise ValueError("bundle save failed validation")
        return await self._build_bundle_save_response(
            package_key=bundle.release_metadata.package_key,
            version_label=bundle.release_metadata.version_label,
            import_result=import_result,
        )

    async def check_updates(
        self,
        request: StrategySpecUpdateCheckRequest,
    ) -> StrategySpecUpdateCheckResponse:
        packages = await self.repository.list_packages()
        package_ids = set(request.package_ids)
        if package_ids:
            packages = [row for row in packages if int(row["id"]) in package_ids]
        items: list[StrategySpecUpdateCheckItem] = []
        async with httpx.AsyncClient(timeout=self._request_timeout) as client:
            for package in packages:
                package_id = int(package["id"])
                package_key = str(package["package_key"])
                local_version_label = package.get("latest_version_label")
                remote = await self._fetch_remote_release_metadata(
                    client=client,
                    cloud_base_url=self._resolve_cloud_base_url(request.cloud_base_url),
                    package_key=package_key,
                    target_version_label=None,
                    channel=request.channel,
                )
                if isinstance(remote, str):
                    items.append(
                        StrategySpecUpdateCheckItem(
                            packageId=package_id,
                            packageKey=package_key,
                            localVersionLabel=local_version_label,
                            remoteVersionLabel=None,
                            remoteSpecHash=None,
                            remotePublishedAt=None,
                            hasUpdate=False,
                            downloadUrl=None,
                            releaseNotes=None,
                            error=remote,
                        )
                    )
                    continue
                download_url = remote.bundle_download_url or remote.download_url
                has_update = bool(
                    remote.version_label and remote.version_label != local_version_label
                )
                items.append(
                    StrategySpecUpdateCheckItem(
                        packageId=package_id,
                        packageKey=package_key,
                        localVersionLabel=local_version_label,
                        remoteVersionLabel=remote.version_label,
                        remoteSpecHash=remote.spec_hash,
                        remotePublishedAt=remote.published_at,
                        hasUpdate=has_update,
                        downloadUrl=download_url,
                        releaseNotes=remote.release_notes,
                        error=None,
                    )
                )
        return StrategySpecUpdateCheckResponse(items=items)

    async def install_update(
        self,
        package_id: int,
        request: StrategySpecInstallUpdateRequest,
    ) -> StrategySpecInstallUpdateResponse:
        package = await self.repository.get_package(package_id)
        if package is None:
            raise KeyError("package not found")
        async with httpx.AsyncClient(timeout=self._request_timeout) as client:
            remote = await self._fetch_remote_release_metadata(
                client=client,
                cloud_base_url=self._resolve_cloud_base_url(request.cloud_base_url),
                package_key=str(package["package_key"]),
                target_version_label=request.target_version_label,
                channel=request.channel,
            )
            if isinstance(remote, str):
                raise ValueError(remote)
            download_url = remote.bundle_download_url or remote.download_url
            if not download_url:
                raise ValueError("remote release metadata does not include download url")
            bundle = await self._download_bundle(client, download_url)
        import_request = StrategySpecImportRequest(
            bundle=bundle,
            source="cloud_release",
            overwriteExisting=request.overwrite_existing,
        )
        import_result = await self.import_bundle(
            import_request,
            installed_from_release_uri=download_url,
            update_channel=request.channel,
        )
        if not import_result.accepted:
            raise ValueError("remote bundle import failed validation")
        package_detail = await self.get_package(package_id)
        if package_detail is None:
            raise RuntimeError("package disappeared after update install")
        version = next(
            (item for item in package_detail.versions if item.version_label == remote.version_label),
            None,
        )
        if version is None:
            raise RuntimeError("installed version was not found after import")
        return StrategySpecInstallUpdateResponse(
            ok=True,
            package=package_detail.package,
            version=version,
            importResult=import_result,
        )

    async def create_deployment(
        self,
        request: StrategySpecDeploymentCreateRequest,
    ) -> StrategySpecDeploymentSummary:
        package = await self.repository.get_package(request.package_id)
        if package is None:
            raise KeyError("package not found")
        version = await self.repository.get_version(request.version_id)
        if version is None or int(version["package_id"]) != request.package_id:
            raise ValueError("version does not belong to package")
        row = await self.repository.create_deployment(
            package_id=request.package_id,
            version_id=request.version_id,
            runtime_profile_key=request.runtime_profile_key,
            symbol_override=request.symbol_override,
            runtime_override=request.runtime_override,
            compatibility_snapshot={
                "runtimeProfileKey": request.runtime_profile_key,
                "compatible": True,
            },
            deployment_validation={
                "ok": True,
                "symbolOverride": request.symbol_override,
            },
        )
        await self.repository.record_event(
            package_id=request.package_id,
            version_id=request.version_id,
            deployment_id=int(row["deployment_id"]),
            event_scope="deploy",
            event_type="deployment",
            event_name="strategy_spec.deployment.created",
            severity="info",
            payload={
                "deploymentId": row["deployment_id"],
                "runtimeProfileKey": request.runtime_profile_key,
            },
        )
        return StrategySpecDeploymentSummary.model_validate(row)

    async def list_deployments(self) -> StrategySpecDeploymentListResponse:
        rows = await self.repository.list_deployments()
        return StrategySpecDeploymentListResponse(
            items=[StrategySpecDeploymentSummary.model_validate(row) for row in rows]
        )

    async def get_deployment(self, deployment_id: int) -> StrategySpecDeploymentSummary | None:
        row = await self.repository.get_deployment(deployment_id)
        return None if row is None else StrategySpecDeploymentSummary.model_validate(row)

    async def start_deployment(self, deployment_id: int) -> StrategySpecDeploymentSummary:
        row = await self.repository.update_deployment_status(deployment_id, status="running")
        if row is None:
            raise KeyError("deployment not found")
        await self.repository.record_event(
            package_id=int(row["package_id"]),
            version_id=int(row["version_id"]),
            deployment_id=deployment_id,
            event_scope="runtime",
            event_type="deployment",
            event_name="strategy_spec.deployment.started",
            severity="info",
            payload={"deploymentId": deployment_id, "status": "running"},
        )
        return StrategySpecDeploymentSummary.model_validate(row)

    async def stop_deployment(self, deployment_id: int) -> StrategySpecDeploymentSummary:
        row = await self.repository.update_deployment_status(deployment_id, status="stopped")
        if row is None:
            raise KeyError("deployment not found")
        await self.repository.record_event(
            package_id=int(row["package_id"]),
            version_id=int(row["version_id"]),
            deployment_id=deployment_id,
            event_scope="runtime",
            event_type="deployment",
            event_name="strategy_spec.deployment.stopped",
            severity="info",
            payload={"deploymentId": deployment_id, "status": "stopped"},
        )
        return StrategySpecDeploymentSummary.model_validate(row)

    async def list_runtime_events(
        self,
        *,
        deployment_id: int | None = None,
        limit: int = 50,
    ) -> StrategySpecRuntimeEventListResponse:
        rows = await self.repository.list_runtime_events(deployment_id=deployment_id, limit=limit)
        return StrategySpecRuntimeEventListResponse(
            items=[StrategySpecRuntimeEventSummary.model_validate(row) for row in rows]
        )

    async def get_runtime_summary(self) -> StrategySpecRuntimeSummaryResponse:
        packages = await self.repository.list_packages()
        deployments = await self.repository.list_deployments()
        events = await self.repository.list_runtime_events(limit=20)
        active_count = sum(1 for item in deployments if str(item["status"]) == "running")
        return StrategySpecRuntimeSummaryResponse(
            activeDeploymentCount=active_count,
            deploymentCount=len(deployments),
            packageCount=len(packages),
            latestEvents=[StrategySpecRuntimeEventSummary.model_validate(item) for item in events],
        )

    async def get_performance_summary(self) -> StrategySpecPerformanceSummaryResponse:
        packages = await self.repository.list_packages()
        deployments = await self.repository.list_deployments()
        version_count = 0
        for package in packages:
            version_count += len(await self.repository.list_versions_for_package(int(package["id"])))
        active_count = sum(1 for item in deployments if str(item["status"]) == "running")
        return StrategySpecPerformanceSummaryResponse(
            packageCount=len(packages),
            versionCount=version_count,
            deploymentCount=len(deployments),
            activeDeploymentCount=active_count,
        )

    async def list_cloud_workflows(self) -> StrategySpecCloudWorkflowListResponse:
        base_url = self._require_cloud_base_url()
        async with httpx.AsyncClient(timeout=self._request_timeout) as client:
            payload = await self._fetch_json(
                client,
                f"{base_url}/strategy-studio/workflows",
                error_prefix="cloud workflow list request failed",
            )
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            raise RuntimeError("cloud workflow list payload is invalid")
        items: list[StrategySpecCloudWorkflowSummary] = []
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            try:
                items.append(StrategySpecCloudWorkflowSummary.model_validate(raw_item))
            except ValidationError:
                continue
        return StrategySpecCloudWorkflowListResponse(items=items)

    async def import_cloud_workflow(
        self,
        request: StrategySpecCloudWorkflowImportRequest,
    ) -> StrategySpecBundleSaveResponse:
        base_url = self._require_cloud_base_url()
        workflow_id = request.workflow_id.strip()
        if not workflow_id:
            raise ValueError("workflowId is required")
        async with httpx.AsyncClient(timeout=self._request_timeout) as client:
            detail_payload = await self._fetch_json(
                client,
                f"{base_url}/strategy-studio/workflows/{workflow_id}",
                error_prefix="cloud workflow detail request failed",
            )
            workflow_payload = detail_payload.get("workflow")
            if not isinstance(workflow_payload, dict):
                raise RuntimeError("cloud workflow detail payload is invalid")
            source_workspace_id = (
                request.source_workspace_id
                or str(detail_payload.get("sourceWorkspaceId") or "").strip()
            )
            if not source_workspace_id:
                raise RuntimeError("cloud workflow source workspace is missing")
            spec_payload = await self._fetch_json(
                client,
                f"{base_url}/strategy-studio/spec?{urlencode({'workspace_id': source_workspace_id, 'workflow_id': workflow_id})}",
                error_prefix="cloud workflow spec request failed",
            )
            deployment_payload = await self._fetch_json(
                client,
                f"{base_url}/strategy-studio/spec/deployments?{urlencode({'workspace_id': source_workspace_id, 'workflow_id': workflow_id})}",
                error_prefix="cloud workflow deployment request failed",
            )

        normalized_spec = StrategySpecDocument.model_validate(spec_payload)
        remote_workflow = StrategySpecCloudWorkflowSummary.model_validate(
            {
                **workflow_payload,
                "workflowId": workflow_id,
                "sourceWorkspaceId": source_workspace_id,
            }
        )
        deployments = deployment_payload.get("items")
        remote_package_key = None
        remote_version_label = None
        release_notes = None
        if isinstance(deployments, list) and deployments:
            first_item = deployments[0]
            if isinstance(first_item, dict):
                remote_package_key = str(first_item.get("packageKey") or "").strip() or None
                remote_version_label = str(first_item.get("versionLabel") or "").strip() or None
                release_notes = str(first_item.get("changeNote") or "").strip() or None

        response = await self.create_package_from_spec(
            StrategySpecCreateFromSpecRequest(
                packageKey=remote_package_key or f"{source_workspace_id}__{workflow_id}",
                versionLabel=remote_version_label or "v1",
                name=remote_workflow.name,
                description=remote_workflow.description,
                tags=remote_workflow.tags,
                releaseNotes=release_notes,
                normalizedSpec=normalized_spec,
                overwriteExisting=request.overwrite_existing,
            )
        )
        return response

    async def _build_bundle_save_response(
        self,
        *,
        package_key: str,
        version_label: str,
        import_result: StrategySpecImportResponse,
    ) -> StrategySpecBundleSaveResponse:
        package = await self.repository.get_package_by_key(package_key)
        if package is None:
            raise RuntimeError("package not found after save")
        version = await self.repository.get_version_by_label(int(package["id"]), version_label)
        if version is None:
            raise RuntimeError("version not found after save")
        return StrategySpecBundleSaveResponse(
            ok=True,
            package=StrategySpecPackageSummary.model_validate(package),
            version=StrategySpecVersionSummary.model_validate(version),
            importResult=import_result,
        )

    def _build_bundle_from_spec(
        self,
        request: StrategySpecCreateFromSpecRequest,
    ) -> StrategyPackageBundle:
        spec = request.normalized_spec.model_copy(deep=True)
        spec.metadata.name = request.name.strip() or spec.metadata.name
        spec.metadata.tags = [str(item).strip() for item in request.tags if str(item).strip()]
        spec.spec_hash = compute_strategy_spec_hash(spec)
        package_key = self._normalize_package_key(request.package_key, spec.metadata.workflow_id)
        exported_at = datetime.now(timezone.utc).isoformat()
        return StrategyPackageBundle(
            manifest=StrategyPackageManifest(
                metadata={
                    "name": request.name.strip(),
                    "description": request.description,
                    "workflowId": spec.metadata.workflow_id,
                    "workflowName": spec.metadata.name,
                    "tags": spec.metadata.tags,
                },
                workflowConfig={},
                dataSubscriptionSpec=spec.data_subscription_spec.model_dump(by_alias=True, mode="json"),
                signalGraph=spec.stage_graph_spec.model_dump(by_alias=True, mode="json"),
                runtimeSpecs={},
                simulationSpec=request.simulation_summary,
                runtimeBindings=spec.execution_wiring_spec.model_dump(by_alias=True, mode="json"),
                uiLayout=request.ui_layout,
            ),
            normalizedSpec=spec,
            compiledSpec=request.compiled_spec or {
                "workflowId": spec.metadata.workflow_id,
                "specHash": spec.spec_hash,
            },
            uiLayout=request.ui_layout,
            compileDiagnostics=request.compile_diagnostics,
            simulationSummary=request.simulation_summary,
            releaseMetadata=StrategySpecReleaseMetadata(
                packageKey=package_key,
                versionLabel=request.version_label.strip(),
                specHash=spec.spec_hash,
                compilerVersion="strategy-spec-service",
                exportedAt=exported_at,
                exportedBy="strategy-spec-service",
                releaseNotes=request.release_notes,
            ),
            compatibilityReports=[
                StrategySpecCompatibilityReport(
                    runtimeFamily="algo-trader-local",
                    runtimeVersion="default",
                    compatible=True,
                    issues=[],
                    warnings=[],
                )
            ],
        )

    @staticmethod
    def _normalize_package_key(raw_value: str, fallback: str) -> str:
        candidate = (raw_value or "").strip() or fallback
        normalized = re.sub(r"[^a-zA-Z0-9._-]+", "-", candidate).strip("-_.").lower()
        return normalized or "spec-package"

    async def _fetch_remote_release_metadata(
        self,
        *,
        client: httpx.AsyncClient,
        cloud_base_url: str,
        package_key: str,
        target_version_label: str | None,
        channel: str | None,
    ) -> StrategySpecCloudReleaseMetadata | str:
        base = cloud_base_url.rstrip("/")
        if target_version_label:
            path = f"/studio/releases/packages/{package_key}/versions/{target_version_label}"
        else:
            path = f"/studio/releases/packages/{package_key}/versions/latest"
        query = f"?{urlencode({'channel': channel})}" if channel else ""
        try:
            response = await client.get(f"{base}{path}{query}")
            response.raise_for_status()
        except httpx.HTTPError as exc:
            return str(exc)
        try:
            payload = response.json()
        except ValueError as exc:
            return f"invalid remote release payload: {exc}"
        if isinstance(payload, dict) and "item" in payload and isinstance(payload["item"], dict):
            payload = payload["item"]
        if not isinstance(payload, dict):
            return "remote release payload must be a JSON object"
        try:
            return StrategySpecCloudReleaseMetadata.model_validate(payload)
        except Exception as exc:
            return f"remote release payload validation failed: {exc}"

    async def _download_bundle(
        self,
        client: httpx.AsyncClient,
        download_url: str,
    ) -> StrategyPackageBundle:
        response = await client.get(download_url)
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and "bundle" in payload and isinstance(payload["bundle"], dict):
            payload = payload["bundle"]
        return StrategyPackageBundle.model_validate(payload)

    def _require_cloud_base_url(self) -> str:
        if not self._cloud_base_url:
            raise RuntimeError("Strategy Spec cloud base URL is not configured")
        return self._cloud_base_url

    def _resolve_cloud_base_url(self, explicit_value: str | None) -> str:
        candidate = (explicit_value or "").strip().rstrip("/")
        if candidate:
            return candidate
        return self._require_cloud_base_url()

    async def _fetch_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        error_prefix: str,
    ) -> dict[str, object]:
        try:
            response = await client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise RuntimeError(f"{error_prefix}: {exc}") from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(f"{error_prefix}: invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"{error_prefix}: payload must be a JSON object")
        return payload
