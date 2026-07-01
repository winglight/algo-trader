from __future__ import annotations

import pytest
from starlette.datastructures import Headers

from src.agents_service import cloud_credits


def test_cloud_credit_context_from_headers() -> None:
    context = cloud_credits.cloud_credit_context_from_headers(
        Headers(
            {
                "X-Cloud-Tenant-Id": "tenant_1",
                "X-Cloud-User-Id": "user_1",
                "X-Cloud-Credit-Reference-Id": "req-1",
                "X-Cloud-Credit-Reason": "llm_call",
                "X-Cloud-Credit-Amount": "8",
            }
        )
    )

    assert context == {
        "originalReferenceId": "req-1",
        "tenantId": "tenant_1",
        "userId": "user_1",
        "creditReason": "llm_call",
        "creditAmount": "8",
    }


@pytest.mark.asyncio
async def test_report_credit_terminal_failure_posts_task_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    class FakeResponse:
        status_code = 200
        text = "{}"

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, *, json=None, headers=None):
            calls.append({"url": url, "json": json, "headers": headers})
            return FakeResponse()

    monkeypatch.setattr(cloud_credits.httpx, "AsyncClient", FakeAsyncClient)

    await cloud_credits.report_credit_terminal_failure(
        platform_url="http://platform.test",
        service_secret="secret",
        credit_context={
            "tenantId": "tenant_1",
            "userId": "user_1",
            "originalReferenceId": "req-1",
            "creditReason": "llm_call",
            "creditAmount": "8",
        },
        status="failed",
        run_id="agent-run-1",
        action_id="generate_workflow",
        error="model failed",
    )

    assert calls == [
        {
            "url": "http://platform.test/internal/credits/task-terminal",
            "json": {
                "tenantId": "tenant_1",
                "userId": "user_1",
                "status": "failed",
                "originalReferenceId": "req-1",
                "reason": "llm_call_terminal_failure_refund",
                "referenceType": "agent_action",
                "referenceId": "agent-run-1:terminal-refund",
                "metadata": {
                    "runId": "agent-run-1",
                    "actionId": "generate_workflow",
                    "product": "agents",
                    "error": "model failed",
                    "chargedCredits": "8",
                },
            },
            "headers": {"X-Request-Id": "agent-run-1:terminal", "X-Cloud-Service-Secret": "secret"},
        }
    ]


@pytest.mark.asyncio
async def test_report_credit_terminal_failure_skips_without_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            calls.append({"created": True})

    monkeypatch.setattr(cloud_credits.httpx, "AsyncClient", FakeAsyncClient)

    await cloud_credits.report_credit_terminal_failure(
        platform_url="http://platform.test",
        service_secret=None,
        credit_context={"tenantId": "tenant_1"},
        status="failed",
        run_id="agent-run-1",
        action_id="generate_workflow",
    )

    assert calls == []
