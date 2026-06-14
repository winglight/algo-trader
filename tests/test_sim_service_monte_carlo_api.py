from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.sim_service.api import router


def test_local_simulation_monte_carlo_endpoint_uses_shared_engine() -> None:
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    response = client.post(
        "/sim/monte-carlo/analyze",
        json={
            "analysisId": "local_mc_test",
            "inputSet": {
                "sourceType": "local_simulation",
                "sourceRunId": "sim_local",
                "workflowId": "wf_test",
                "workflowVersion": 1,
                "orderEvents": [
                    {
                        "id": "order_1",
                        "eventTime": "2026-01-01T14:30:00Z",
                        "payload": {
                            "status": "simulated",
                            "assetSimulation": {
                                "summary": {
                                    "expected_slippage": 0.8,
                                    "fill_prob_30s": 0.82,
                                    "p_loss": 0.2,
                                }
                            },
                        },
                    }
                ],
                "riskEvents": [
                    {
                        "id": "risk_1",
                        "eventTime": "2026-01-01T14:30:00Z",
                        "payload": {"decision": "allow"},
                    }
                ],
            },
            "config": {
                "seed": 7,
                "iterationCount": 300,
                "stress": {"slippageTicks": [0, 2], "fillFailureRates": [0.0], "latencySeconds": [0, 30]},
            },
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["analysisId"] == "local_mc_test"
    assert payload["source"]["type"] == "local_simulation"
    assert payload["compareMetrics"]["status"] == "completed"
    assert payload["executionStress"]["scenarios"]
