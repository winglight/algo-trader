from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.strategy_studio_service import research_api


class FakeResearchService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def create_sources_from_input_for_user(
        self,
        payload: Any,
        *,
        owner_user_id: str,
        allow_url_batch: bool,
    ) -> list[dict[str, Any]]:
        self.calls.append(
            {
                "method": "create_sources_from_input_for_user",
                "owner_user_id": owner_user_id,
                "allow_url_batch": allow_url_batch,
            }
        )
        lines = [line.strip() for line in str(payload.content).splitlines() if line.strip()]
        if not allow_url_batch and len(lines) > 1:
            raise ValueError("Batch URL crawl requires Studio Pro")
        return [
            {
                "sourceId": f"src_{index}",
                "sourceType": "manual",
                "title": f"Idea {index}",
                "url": url,
                "author": None,
                "collectedAt": "2026-07-07T00:00:00Z",
                "processingStatus": "collected",
                "symbolsMentioned": [],
                "timeframesMentioned": [],
                "rightsStatus": "user_provided",
                "source": {"crawlRunId": "crawl_test"},
                "latestEvaluation": None,
                "latestAction": None,
            }
            for index, url in enumerate(lines, start=1)
        ]

    async def run_collect(
        self,
        payload: Any,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        credit_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "method": "run_collect",
                "tenant_id": tenant_id,
                "user_id": user_id,
                "credit_context": credit_context,
            }
        )
        return {
            "runId": "collect_test",
            "status": "completed",
            "startedAt": "2026-07-07T00:00:00Z",
            "finishedAt": "2026-07-07T00:00:01Z",
            "sourcesRequested": ["github"],
            "totalFound": 0,
            "totalCreated": 0,
            "totalDuplicates": 0,
            "totalFailed": 0,
            "items": [],
            "logs": [],
        }


def _client(monkeypatch: Any, service: FakeResearchService) -> TestClient:
    app = FastAPI()
    app.include_router(research_api.router)
    monkeypatch.setattr(research_api, "_service", lambda _request: service)
    return TestClient(app)


def _cloud_headers(*, research_batch: bool = False) -> dict[str, str]:
    headers = {
        "X-Cloud-Tenant-Id": "tenant_1",
        "X-Cloud-User-Id": "user_1",
        "X-Cloud-Session-Id": "session_1",
        "X-Cloud-Is-Admin": "false",
    }
    if research_batch:
        headers["X-Cloud-Research-Batch-Enabled"] = "true"
    return headers


def test_collect_run_requires_research_batch_entitlement(monkeypatch: Any) -> None:
    service = FakeResearchService()
    client = _client(monkeypatch, service)

    response = client.post(
        "/strategy-studio/research/collect-runs",
        json={"sourceTypes": ["github"]},
        headers=_cloud_headers(),
    )

    assert response.status_code == 403
    assert service.calls == []


def test_collect_run_allows_pro_research_batch_entitlement(monkeypatch: Any) -> None:
    service = FakeResearchService()
    client = _client(monkeypatch, service)

    response = client.post(
        "/strategy-studio/research/collect-runs",
        json={"sourceTypes": ["github"]},
        headers=_cloud_headers(research_batch=True),
    )

    assert response.status_code == 201
    assert response.json()["run"]["runId"] == "collect_test"
    assert service.calls[0]["user_id"] == "user_1"


def test_multi_url_input_requires_research_batch_entitlement(monkeypatch: Any) -> None:
    service = FakeResearchService()
    client = _client(monkeypatch, service)

    response = client.post(
        "/strategy-studio/research/sources/input",
        json={"content": "https://example.com/a\nhttps://example.com/b"},
        headers=_cloud_headers(),
    )

    assert response.status_code == 422
    assert "Studio Pro" in response.text
    assert service.calls[0]["allow_url_batch"] is False


def test_multi_url_input_allows_pro_research_batch_entitlement(monkeypatch: Any) -> None:
    service = FakeResearchService()
    client = _client(monkeypatch, service)

    response = client.post(
        "/strategy-studio/research/sources/input",
        json={"content": "https://example.com/a\nhttps://example.com/b"},
        headers=_cloud_headers(research_batch=True),
    )

    assert response.status_code == 201
    assert len(response.json()["sources"]) == 2
    assert service.calls[0]["allow_url_batch"] is True
    assert service.calls[0]["owner_user_id"] == "user_1"
