"""Core import validation logic for the Strategy Spec service."""

from __future__ import annotations

from src.common.schemas import StrategyPackageBundle, compute_strategy_spec_hash

from .schemas import (
    StrategySpecImportIssue,
    StrategySpecImportRequest,
    StrategySpecImportResponse,
    StrategySpecImportSummary,
)


class StrategySpecService:
    """Provide minimal bundle validation for import requests."""

    def validate_import(
        self,
        request: StrategySpecImportRequest,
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
                    message=(
                        "release metadata specHash does not match normalizedSpec hash"
                    ),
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
                    message=(
                        "manifest metadata.name differs from normalizedSpec metadata.name"
                    ),
                )
            )

        compatible = all(
            report.compatible for report in bundle.compatibility_reports
        ) if bundle.compatibility_reports else True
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
        return StrategySpecImportResponse(
            ok=not has_error,
            accepted=not has_error,
            summary=summary,
            issues=issues,
        )
