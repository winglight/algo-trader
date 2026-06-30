from __future__ import annotations

import pytest

from src.strategy_studio_service import cloud_credits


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
        worker_context={
            "__cloudTenantId__": "tenant_1",
            "__cloudUserId__": "user_1",
            "__cloudCreditReferenceId__": "req-1",
            "__cloudCreditReason__": "backtest",
            "__cloudCreditAmount__": "80",
        },
        status="failed",
        product="studio_backtest",
        run_id="bt_1",
        error="bad workflow",
    )

    assert calls == [
        {
            "url": "http://platform.test/internal/credits/task-terminal",
            "json": {
                "tenantId": "tenant_1",
                "userId": "user_1",
                "status": "failed",
                "originalReferenceId": "req-1",
                "reason": "backtest_terminal_failure_refund",
                "referenceType": "studio_backtest",
                "referenceId": "bt_1:terminal-refund",
                "metadata": {
                    "runId": "bt_1",
                    "product": "studio_backtest",
                    "error": "bad workflow",
                    "chargedCredits": "80",
                },
            },
            "headers": {"X-Request-Id": "bt_1:terminal", "X-Cloud-Service-Secret": "secret"},
        }
    ]


@pytest.mark.asyncio
async def test_report_credit_terminal_failure_skips_without_credit_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            calls.append({"created": True})

    monkeypatch.setattr(cloud_credits.httpx, "AsyncClient", FakeAsyncClient)

    await cloud_credits.report_credit_terminal_failure(
        platform_url="http://platform.test",
        service_secret=None,
        worker_context={"__cloudTenantId__": "tenant_1"},
        status="failed",
        product="studio_backtest",
        run_id="bt_1",
    )

    assert calls == []
