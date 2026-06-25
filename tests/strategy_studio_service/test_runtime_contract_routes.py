from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.strategy_studio_service.api import router
from src.strategy_studio_service.repository import StrategyStudioWorkspaceStore
from src.strategy_studio_service.service import StrategyStudioService


def _app(tmp_path) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.strategy_studio_service = StrategyStudioService(
        workspace_store=StrategyStudioWorkspaceStore(tmp_path / "workspace.json"),
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )
    return app


def test_runtime_contract_routes_are_local(tmp_path) -> None:
    client = TestClient(_app(tmp_path))

    risk_response = client.get("/strategy-studio/runtime-contracts/risk-spec-summary?symbol=MNQ")
    assert risk_response.status_code == 200
    risk_payload = risk_response.json()
    assert risk_payload["symbol"] == "MNQ"
    assert risk_payload["globalSettings"]["requiresExternalRiskService"] is False
    assert risk_payload["strategyRules"]
    assert risk_payload["exitTemplates"]

    sim_response = client.get("/strategy-studio/runtime-contracts/simulation-templates")
    assert sim_response.status_code == 200
    sim_payload = sim_response.json()
    assert {item["template_id"] for item in sim_payload} >= {
        "simulation_template.historical_replay",
        "simulation_template.shadow_live",
        "simulation_template.counterfactual",
    }
    assert all(item["config"]["profiles"][0]["riskModel"]["useRiskSpec"] for item in sim_payload)


def test_legacy_runtime_contract_routes_do_not_proxy(tmp_path) -> None:
    client = TestClient(_app(tmp_path))

    risk_response = client.get("/risk/spec-summary?symbol=MNQ")
    assert risk_response.status_code == 200
    assert risk_response.json()["globalSettings"]["source"] == "strategy_studio_local_contract"

    sim_response = client.get("/sim/templates")
    assert sim_response.status_code == 200
    assert sim_response.json()[0]["template_id"].startswith("simulation_template.")
