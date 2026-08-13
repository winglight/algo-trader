from __future__ import annotations

from src.strategy_spec_service.repository import StrategySpecRepository
from src.strategy_spec_service.schemas import StrategySpecDeploymentCreateRequest
from src.strategy_spec_service.schemas import StrategySpecDeploymentSummary


def test_one_shot_create_contract_requires_typed_screener_binding() -> None:
    request = StrategySpecDeploymentCreateRequest.model_validate(
        {
            "packageId": 7,
            "versionId": 9,
            "deploymentType": "SCREENER_ONE_SHOT",
            "screenerBinding": {
                "screenerId": "small-cap-hod",
                "screenerRevision": 4,
                "selectionPolicy": "FIRST_QUALIFIED",
            },
        }
    )

    assert request.deployment_type == "SCREENER_ONE_SHOT"
    assert request.symbol_override is None
    assert request.screener_binding is not None
    assert request.screener_binding.screener_revision == 4


def test_one_shot_hydration_exposes_dedicated_state_and_assignment() -> None:
    repository = StrategySpecRepository(lambda: None)  # type: ignore[arg-type]
    row = repository._hydrate_deployment_row(  # type: ignore[attr-defined]
        {
            "id": 42,
            "package_id": 7,
            "version_id": 9,
            "deployment_version": 2,
            "package_key": "momentum",
            "package_name": "Momentum",
            "version_no": 1,
            "version_label": "v1",
            "runtime_profile_key": "strategy-spec-service-default",
            "status": "running",
            "run_id": "one-shot-42",
            "symbol_override": "TEST",
            "runtime_override_json": "{}",
            "runtime_state_json": "{}",
            "subscription_bindings_json": "[]",
            "compatibility_snapshot_json": "{}",
            "deployment_validation_json": "{}",
            "deployment_type": "SCREENER_ONE_SHOT",
            "screener_id": "small-cap-hod",
            "screener_revision": 4,
            "selection_policy": "FIRST_QUALIFIED",
            "one_shot_state": "WAITING_FOR_ENTRY",
            "assigned_symbol": "TEST",
            "assigned_symbol_key": "STK:TEST",
            "assigned_candidate_id": "candidate-1",
            "assigned_event_id": "event-1",
            "assigned_contract_json": "{}",
            "one_shot_version": 2,
            "created_at": None,
            "updated_at": None,
            "started_at": None,
            "stopped_at": None,
            "last_heartbeat_at": None,
            "deadline_at": None,
            "armed_at": None,
            "assigned_at": None,
            "completion_reason": None,
        }
    )

    assert row["deployment_type"] == "SCREENER_ONE_SHOT"
    assert row["one_shot_state"] == "WAITING_FOR_ENTRY"
    assert row["assigned_symbol"] == "TEST"
    assert row["assigned_candidate_id"] == "candidate-1"

    summary = StrategySpecDeploymentSummary.model_validate(row)
    assert summary.armed_at is None
    assert summary.assigned_symbol_key == "STK:TEST"
    assert summary.assigned_contract == {}
    assert summary.one_shot_version == 2
