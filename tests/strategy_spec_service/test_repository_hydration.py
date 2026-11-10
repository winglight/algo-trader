from __future__ import annotations

from ati_shared_sdk.common.schemas import StrategySpecDocument
from src.strategy_spec_service.repository import StrategySpecRepository
from src.strategy_spec_service.schemas import StrategySpecDeploymentListItem


def _build_repository() -> StrategySpecRepository:
    return StrategySpecRepository(lambda: None)  # type: ignore[arg-type]


def test_hydrate_package_row_includes_latest_version_no() -> None:
    repository = _build_repository()

    row = repository._hydrate_package_row(  # type: ignore[attr-defined]
        {
            "id": 7,
            "package_key": "alpha",
            "name": "Alpha Strategy",
            "description": "desc",
            "schema_version": "spec.v2",
            "package_type": "STRATEGY_DEFINITION_PACKAGE",
            "lifecycle_status": "published",
            "source_type": "import",
            "latest_version_id": 11,
            "latest_version_no": 3,
            "latest_version_label": "release-2026-05",
            "latest_remote_version_label": "v41",
            "latest_spec_hash": "abc",
            "created_at": None,
            "updated_at": None,
        }
    )

    assert row["latest_version_no"] == 3
    assert row["latest_remote_version_label"] == "v41"


def test_hydrate_deployment_row_uses_deployment_version_not_id() -> None:
    repository = _build_repository()

    row = repository._hydrate_deployment_row(  # type: ignore[attr-defined]
        {
            "id": 42,
            "package_id": 7,
            "version_id": 11,
            "deployment_version": 2,
            "package_key": "alpha",
            "package_name": "Alpha Strategy",
            "package_type": "ML_STRATEGY_PACKAGE",
            "version_no": 3,
            "version_label": "release-2026-05",
            "runtime_profile_key": "strategy-spec-service-default",
            "status": "draft",
            "run_id": None,
            "symbol_override": None,
            "runtime_override_json": "{}",
            "runtime_state_json": "{}",
            "subscription_bindings_json": "[]",
            "compatibility_snapshot_json": "{}",
            "deployment_validation_json": "{}",
            "created_at": None,
            "updated_at": None,
            "started_at": None,
            "stopped_at": None,
            "last_heartbeat_at": None,
        }
    )

    assert row["deployment_id"] == 42
    assert row["deployment_version"] == 2
    assert row["package_name"] == "Alpha Strategy"
    assert row["package_type"] == "ML_STRATEGY_PACKAGE"
    assert row["version_no"] == 3


def test_hydrate_deployment_summary_includes_runtime_blocking_error() -> None:
    repository = _build_repository()
    row = repository._hydrate_deployment_summary_row(  # type: ignore[attr-defined]
        {
            "id": 42,
            "package_id": 7,
            "version_id": 11,
            "deployment_version": 2,
            "package_key": "alpha",
            "package_name": "Alpha Strategy",
            "version_no": 3,
            "version_label": "release-2026-05",
            "runtime_profile_key": "strategy-spec-service-default",
            "status": "running",
            "runtime_override_json": "{}",
            "runtime_state_json": '{"runtimeBlockingError":{"code":"workflow_validation_failed"}}',
            "subscription_bindings_json": '[{"symbol":"MNQ","timeframe":"5m","stream":"bars","subscriptionId":"MNQ|bar_5m","unused":"not-for-list"}]',
            "deployment_validation_json": "{}",
        }
    )

    assert row["runtime_state"]["runtimeBlockingError"]["code"] == "workflow_validation_failed"
    assert row["requires_deployment_update"] is True
    assert row["symbol"] == "MNQ"
    payload = StrategySpecDeploymentListItem.model_validate(row).model_dump(by_alias=True)
    assert payload["subscriptionBindings"] == [
        {"symbol": "MNQ", "timeframe": "5m", "stream": "bars", "subscriptionId": "MNQ|bar_5m"}
    ]


def test_hydrate_position_group_includes_trade_identity_fields() -> None:
    repository = _build_repository()

    row = repository._hydrate_position_group_row(  # type: ignore[attr-defined]
        {
            "id": 5,
            "package_id": 7,
            "version_id": 11,
            "deployment_id": 42,
            "underlying_symbol": "TNON",
            "status": "closed",
            "entry_order_id": 101,
            "exit_order_id": 102,
            "closed_at": "2026-09-12 10:00:00",
            "metadata_json": "{}",
        }
    )

    assert row["deployment_id"] == 42
    assert row["entry_order_id"] == 101
    assert row["exit_order_id"] == 102


def _same_version_deployment_row(*, applied_spec_hash: str) -> dict[str, object]:
    return {
        "id": 42,
        "package_id": 7,
        "version_id": 11,
        "deployment_version": 2,
        "package_key": "alpha",
        "package_name": "Alpha Strategy",
        "version_no": 3,
        "version_label": "v5",
        "latest_published_version_id": 11,
        "latest_spec_hash": "corrected-hash",
        "runtime_profile_key": "strategy-spec-service-default",
        "status": "running",
        "run_id": None,
        "symbol_override": None,
        "runtime_override_json": "{}",
        "runtime_state_json": f'{{"specHash":"{applied_spec_hash}"}}',
        "subscription_bindings_json": "[]",
        "compatibility_snapshot_json": "{}",
        "deployment_validation_json": f'{{"ok":true,"specHash":"{applied_spec_hash}"}}',
        "created_at": None,
        "updated_at": None,
        "started_at": None,
        "stopped_at": None,
        "last_heartbeat_at": None,
    }


def test_hydrate_deployment_detects_same_version_spec_content_refresh() -> None:
    repository = _build_repository()

    row = repository._hydrate_deployment_row(  # type: ignore[attr-defined]
        _same_version_deployment_row(applied_spec_hash="stale-hash")
    )

    assert row["version_id"] == 11
    assert row["requires_deployment_update"] is True


def test_hydrate_deployment_marks_revalidated_same_version_content_current() -> None:
    repository = _build_repository()

    row = repository._hydrate_deployment_row(  # type: ignore[attr-defined]
        _same_version_deployment_row(applied_spec_hash="corrected-hash")
    )

    assert row["requires_deployment_update"] is False


def test_strategy_spec_ignores_unknown_persisted_risk_and_ee_fields() -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-fallback", "name": "Fallback compatibility"},
            "riskManagementSpec": {
                "fallbackPolicy": {
                    "whenRuleUnsupported": "reject_spec",
                    "emitAuditEvent": True,
                },
            },
            "exitEngineSpec": {
                "strategyEESpec": {"layers": {"risk": [], "profit": [], "state": []}},
                "legacyAssetEESpec": {"schemaVersion": "legacy_asset_ee.v1"},
                "fallbackPolicy": {"whenStrategyEEMissing": "use_legacy_asset_ee"},
            },
        }
    )

    payload = spec.model_dump(by_alias=True, exclude_none=True)

    assert "fallbackPolicy" not in payload["riskManagementSpec"]
    assert "legacyAssetEESpec" not in payload["exitEngineSpec"]
    assert "fallbackPolicy" not in payload["exitEngineSpec"]


def test_strategy_spec_preserves_declared_legacy_ee_compatibility_across_round_trip(
) -> None:
    spec = StrategySpecDocument.model_validate(
        {
            "metadata": {"workflowId": "wf-legacy-ee", "name": "Legacy EE compatibility"},
            "exitEngineSpec": {
                "schemaVersion": "ee.v2",
                "eeSpecId": "ee.legacy",
                "strategyEESpec": None,
                "legacyAssetEESpec": {
                    "schemaVersion": "legacy_asset_ee.v1",
                    "compatibilityMode": True,
                },
                "fallbackPolicy": {"whenStrategyEEMissing": "use_legacy_asset_ee"},
            },
        }
    )

    payload = spec.model_dump(by_alias=True, exclude_none=True, mode="json")
    restored = StrategySpecDocument.model_validate(payload)

    assert payload["exitEngineSpec"]["legacyAssetEESpec"]["compatibilityMode"] is True
    assert payload["exitEngineSpec"]["fallbackPolicy"] == {
        "whenStrategyEEMissing": "use_legacy_asset_ee"
    }
    assert restored.exit_engine_spec is not None
    assert restored.exit_engine_spec.strategy_ee_spec is None
