"""Risk replay preserves effective settings and qualified calendar authority."""

from copy import deepcopy

import httpx
import pytest

from ati_shared_sdk.common.schemas import StrategyPackageBundle, compute_strategy_spec_hash
from tests.strategy_spec_service.test_risk_replay_projection_isolation import setup_service
from tests.strategy_spec_service.test_runtime_risk_gate import (
    _bundle_with_exit_engine,
    _deployment_row,
)


@pytest.mark.asyncio
async def test_replay_preserves_effective_rules_and_qualified_session_source():
    bundle_payload = _bundle_with_exit_engine().model_dump(by_alias=True, mode="json")
    bundle_payload["normalizedSpec"]["dataSubscriptionSpec"] = {
        "subscriptions": [{
            "subscriptionId": "MNQ|bar_1m",
            "symbol": "MNQ",
            "stream": "bars",
            "timeframe": "1m",
            "metadata": {
                "session": "RTH",
                "contractIdentity": {"symbol": "MNQ", "conId": 1001},
            },
        }],
    }
    bundle = StrategyPackageBundle.model_validate(bundle_payload)
    bundle.normalized_spec.spec_hash = compute_strategy_spec_hash(bundle.normalized_spec)
    bundle.release_metadata.spec_hash = bundle.normalized_spec.spec_hash
    bundle.compiled_spec["specHash"] = bundle.normalized_spec.spec_hash
    ee_overlay = bundle.normalized_spec.exit_engine_spec.model_dump(by_alias=True, mode="json")
    ee_overlay["strategyEESpec"]["layers"]["risk"][0]["params"]["value"] = 17
    no_overnight_params = {
        "noEntryBeforeCloseMinutes": 10,
        "forceCloseBeforeCloseMinutes": 2,
    }
    qualified_identity = {"symbol": "NQ", "localSymbol": "NQZ6", "conId": 2002}
    row = _deployment_row(
        symbol_override="NQ",
        runtime_override={
            "riskEeOverlay": {
                "riskManagementSpec": {
                    "enabled": True,
                    "rules": {"position": [{
                        "ruleId": "session.no-overnight",
                        "type": "no_overnight_positions",
                        "enabled": True,
                        "params": no_overnight_params,
                    }]},
                },
                "exitEngineSpec": ee_overlay,
            },
        },
        subscription_bindings=[{
            "subscriptionId": "NQ|bar_1m",
            "symbol": "NQ",
            "stream": "bars",
            "timeframe": "1m",
            "contractIdentity": qualified_identity,
            "metadata": {"session": "ETH", "sessionProfile": "qualified-cme-session"},
        }],
        runtime_state={"subscriptionBindingCount": "obsolete-display-value"},
    )
    row_before = deepcopy(row)
    bundle_before = bundle.model_dump(mode="json")
    service, repository, risk, app = setup_service([row])
    repository.get_version_bundle.return_value = bundle
    effective = service._effective_spec_for_deployment(bundle, row)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/internal/runtime/risk-spec/reload")

    assert response.status_code == 200, response.text
    risk.register_spec_runtime.assert_awaited_once()
    payload = risk.register_spec_runtime.await_args.args[0]
    assert payload["workflowId"] == bundle.normalized_spec.metadata.workflow_id
    assert payload["strategyId"] == row["package_key"]
    assert payload["specHash"] == compute_strategy_spec_hash(effective)
    assert payload["specHash"] != bundle.normalized_spec.spec_hash
    assert payload["riskManagementSpec"]["target"]["symbols"] == ["NQ"]
    assert payload["riskManagementSpec"]["rules"]["position"][0]["params"] == no_overnight_params
    strategy_ee = payload["exitEngineSpec"]["strategyEESpec"]
    assert strategy_ee["target"]["symbols"] == ["NQ"]
    assert strategy_ee["layers"]["risk"][0]["params"]["value"] == 17
    metadata = payload["metadata"]
    assert metadata["deploymentId"] == row["deployment_id"]
    assert metadata["symbolOverride"] == "NQ"
    assert metadata["symbols"] == ["NQ"]
    assert metadata["sessionCalendarStatus"] == "broker_required"
    assert metadata["sessionCalendarSources"] == [{
        "subscriptionId": "NQ|bar_1m",
        "symbol": "NQ",
        "session": "ETH",
        "contractIdentity": qualified_identity,
    }]
    # Authored/display profiles are not exchange-calendar authority. Recovery
    # retains the qualified contract and explicit risk session instead.
    assert "sessionProfile" not in metadata["sessionCalendarSources"][0]
    assert row == row_before
    assert bundle.model_dump(mode="json") == bundle_before
    repository.update_deployment_runtime.assert_not_awaited()
    assert repository.events == []
