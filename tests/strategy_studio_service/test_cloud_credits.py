from __future__ import annotations

import asyncio
from typing import Any

from src.strategy_studio_service import cloud_credits


class _MockResponse:
    status_code = 200
    text = "ok"


class _MockAsyncClient:
    calls: list[dict[str, Any]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs

    async def __aenter__(self) -> _MockAsyncClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> _MockResponse:
        self.calls.append({"url": url, "json": json, "headers": headers})
        return _MockResponse()


def test_report_credit_terminal_failure_posts_task_terminal(monkeypatch) -> None:
    async def scenario() -> None:
        _MockAsyncClient.calls.clear()
        monkeypatch.setattr(cloud_credits.httpx, "AsyncClient", _MockAsyncClient)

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

        assert _MockAsyncClient.calls == [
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

    asyncio.run(scenario())


def test_report_credit_terminal_failure_skips_without_credit_reference(monkeypatch) -> None:
    async def scenario() -> None:
        _MockAsyncClient.calls.clear()
        monkeypatch.setattr(cloud_credits.httpx, "AsyncClient", _MockAsyncClient)

        await cloud_credits.report_credit_terminal_failure(
            platform_url="http://platform.test",
            service_secret=None,
            worker_context={"__cloudTenantId__": "tenant_1"},
            status="failed",
            product="studio_backtest",
            run_id="bt_1",
        )

        assert _MockAsyncClient.calls == []

    asyncio.run(scenario())


def test_report_llm_token_usage_charges_credits_from_total_tokens(monkeypatch) -> None:
    async def scenario() -> None:
        _MockAsyncClient.calls.clear()
        monkeypatch.setattr(cloud_credits.httpx, "AsyncClient", _MockAsyncClient)

        usage = await cloud_credits.report_llm_token_usage(
            platform_url="http://platform.test",
            service_secret="shared-secret",
            tenant_id="tenant_1",
            user_id="user_1",
            product="studio_research_evaluation",
            module="strategy_research_evaluation",
            model="gpt-test",
            request_id="src_1",
            log_id="llm_log_1",
            token_usage={"promptTokens": 1200, "completionTokens": 50, "totalTokens": 1250},
        )

        assert usage == {
            "credits": 2,
            "totalTokens": 1250,
            "creditUsage": {
                "credits": 2,
                "algorithm": "weighted_token_cost_v1",
                "promptTokens": 1200,
                "completionTokens": 50,
                "totalTokens": 1250,
                "inputUsdPer1M": 5.0,
                "outputUsdPer1M": 22.5,
                "rawCostUsd": 0.007125,
                "markup": 2.2,
                "creditUsdPrice": 0.01,
            },
            "referenceId": "llm_log_1",
        }
        call = _MockAsyncClient.calls[0]
        assert call["url"] == "http://platform.test/internal/credits/usage"
        assert call["headers"]["X-Cloud-Service-Secret"] == "shared-secret"
        assert call["json"]["tenantId"] == "tenant_1"
        assert call["json"]["userId"] == "user_1"
        assert call["json"]["credits"] == 2
        assert call["json"]["operationClass"] == "ai"
        assert call["json"]["reason"] == "llm_token_usage"
        assert call["json"]["referenceType"] == "strategy_studio_llm_log"
        assert call["json"]["referenceId"] == "llm_log_1"
        assert call["json"]["metadata"]["product"] == "studio_research_evaluation"
        assert call["json"]["metadata"]["tokenUsage"]["totalTokens"] == 1250

    asyncio.run(scenario())


def test_report_llm_token_usage_skips_without_tenant(monkeypatch) -> None:
    async def scenario() -> None:
        _MockAsyncClient.calls.clear()
        monkeypatch.setattr(cloud_credits.httpx, "AsyncClient", _MockAsyncClient)

        usage = await cloud_credits.report_llm_token_usage(
            platform_url="http://platform.test",
            service_secret=None,
            tenant_id=None,
            user_id="user_1",
            product="studio_research_evaluation",
            module="strategy_research_evaluation",
            model=None,
            request_id="src_1",
            log_id="llm_log_1",
            token_usage={"totalTokens": 1250},
        )

        assert usage is None
        assert _MockAsyncClient.calls == []

    asyncio.run(scenario())


def test_report_llm_token_usage_does_not_charge_a_gateway_prepaid_request(monkeypatch) -> None:
    async def scenario() -> None:
        _MockAsyncClient.calls.clear()
        monkeypatch.setattr(cloud_credits.httpx, "AsyncClient", _MockAsyncClient)

        usage = await cloud_credits.report_llm_token_usage(
            platform_url="http://platform.test",
            service_secret="shared-secret",
            tenant_id="tenant_1",
            user_id="user_1",
            product="studio_research_evaluation",
            module="strategy_research_evaluation",
            model="gpt-test",
            request_id="src_1",
            log_id="llm_log_1",
            token_usage={"promptTokens": 1200, "completionTokens": 50, "totalTokens": 1250},
            credit_reference_id="gateway-request-1",
        )

        assert usage is not None
        assert usage["credits"] == 2
        assert _MockAsyncClient.calls == []

    asyncio.run(scenario())
