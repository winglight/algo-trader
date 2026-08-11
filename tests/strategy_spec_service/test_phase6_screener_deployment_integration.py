from __future__ import annotations

import os
from uuid import uuid4

import httpx
import pytest


@pytest.mark.asyncio
async def test_phase6_internal_screener_route_creates_one_draft_paper_deployment() -> None:
    if os.environ.get("RUN_SCREENERS_DEPLOYMENT_INTEGRATION") != "1":
        pytest.skip("RUN_SCREENERS_DEPLOYMENT_INTEGRATION=1 is required")
    base_url = os.environ.get(
        "STRATEGY_SPEC_INTEGRATION_BASE_URL", "http://127.0.0.1:8114"
    ).rstrip("/")
    identity = uuid4().hex
    package_id: int | None = None
    async with httpx.AsyncClient(base_url=base_url, timeout=20.0) as client:
        try:
            created = await client.post(
                "/spec/packages/from-spec",
                json={
                    "packageKey": f"phase6-screener-{identity}",
                    "versionLabel": "v1",
                    "name": "Phase 6 Screener Integration",
                    "normalizedSpec": {
                        "metadata": {
                            "workflowId": f"phase6-screener-{identity}",
                            "name": "Phase 6 Screener Integration",
                        },
                        "stageGraphSpec": {"nodes": [], "edges": []},
                        "riskManagementSpec": {"strategyRules": []},
                    },
                },
            )
            created.raise_for_status()
            package = created.json()["package"]
            version = created.json()["version"]
            package_id = int(package["id"])
            event_id = f"phase6-event-{identity}"
            body = {
                "packageId": package_id,
                "versionId": int(version["id"]),
                "deploymentTemplateId": "phase6-paper-default",
                "runtimeProfileKey": "strategy-spec-service-default",
                # The running local adapter may be IB Paper or OKX Demo Paper.
                # This integration verifies the draft/idempotency boundary;
                # STK capability enforcement is covered by the unit contract.
                "symbol": os.environ.get(
                    "SCREENERS_DEPLOYMENT_INTEGRATION_SYMBOL", "BTC/USDT"
                ),
                "eventId": event_id,
                "screenerId": f"phase6-screener-{identity}",
                "definitionRevision": 1,
                "actor": "phase6-integration",
                "mode": "MANUAL",
                "paperOnly": True,
                "maxActiveDeployments": 3,
                "perSymbolCooldownSeconds": 0,
            }
            first = await client.post(
                "/internal/spec/deployments/from-screener-event",
                json=body,
                headers={"Idempotency-Key": f"{event_id}:CREATE_DEPLOYMENT"},
            )
            assert first.status_code == 200, first.text
            first_payload = first.json()
            assert first_payload["deployment"]["status"] == "draft"
            assert first_payload["deployment"]["startedAt"] is None
            assert first_payload["started"] is False
            assert first_payload["deduplicated"] is False

            second = await client.post(
                "/internal/spec/deployments/from-screener-event",
                json=body,
                headers={"Idempotency-Key": f"{event_id}:CREATE_DEPLOYMENT"},
            )
            second.raise_for_status()
            second_payload = second.json()
            assert second_payload["deduplicated"] is True
            assert (
                second_payload["deployment"]["deploymentId"]
                == first_payload["deployment"]["deploymentId"]
            )
        finally:
            if package_id is not None:
                response = await client.delete(f"/spec/packages/{package_id}")
                assert response.status_code == 204
