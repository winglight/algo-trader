from __future__ import annotations

from typing import Any

import httpx
import pytest

from ati_shared_sdk.llm.service import _builtin_prompt_templates
from src.strategy_spec_service.remote_agents_llm import (
    RemoteAgentsLlmService,
    remote_agents_llm_context,
)


class _FakeAsyncClient:
    calls: list[dict[str, Any]] = []

    def __init__(self, *, timeout: float) -> None:
        self.timeout = timeout

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def post(self, url: str, **kwargs: object) -> httpx.Response:
        self.calls.append({"url": url, "kwargs": kwargs})
        return httpx.Response(
            200,
            json={
                "ok": True,
                "json": {"summary": "ok"},
                "model": "test-model",
                "log_id": "llm-log-1",
            },
            request=httpx.Request("POST", url),
        )


def test_shared_llm_templates_include_runtime_report_modules() -> None:
    modules = {template.module for template in _builtin_prompt_templates()}

    assert "strategy_spec_runtime_daily_report" in modules
    assert "strategy_spec_runtime_periodic_report" in modules


@pytest.mark.asyncio
async def test_remote_agents_llm_uses_forwarded_runtime_authorization(monkeypatch) -> None:
    _FakeAsyncClient.calls = []
    monkeypatch.setattr(
        "src.strategy_spec_service.remote_agents_llm.httpx.AsyncClient",
        _FakeAsyncClient,
    )
    service = RemoteAgentsLlmService(gateway_url="http://cloud-gateway:8200/")

    with remote_agents_llm_context(
        {"x-ati-cloud-authorization": "Bearer runtime-token"}
    ):
        result = await service.run(module="strategy_spec_runtime_daily_report", variables={})

    assert result.ok is True
    assert _FakeAsyncClient.calls == [
        {
            "url": "http://cloud-gateway:8200/agents/llm/run",
            "kwargs": {
                "json": {
                    "module": "strategy_spec_runtime_daily_report",
                    "template_id": None,
                    "variables": {},
                    "request_id": None,
                },
                "headers": {
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Authorization": "Bearer runtime-token",
                },
            },
        }
    ]


@pytest.mark.asyncio
async def test_remote_agents_llm_reports_missing_authorization(monkeypatch) -> None:
    monkeypatch.delenv("ATI_CLOUD_SESSION_TOKEN", raising=False)
    service = RemoteAgentsLlmService()

    result = await service.run(module="strategy_spec_runtime_daily_report", variables={})

    assert result.ok is False
    assert result.error == "Cloud authorization is not configured"


@pytest.mark.asyncio
async def test_process_environment_cannot_implicitly_authorize_paid_cloud_ai(monkeypatch):
    monkeypatch.setenv('ATI_CLOUD_SESSION_TOKEN', 'synthetic-obsolete-environment-token')
    _FakeAsyncClient.calls = []
    monkeypatch.setattr('src.strategy_spec_service.remote_agents_llm.httpx.AsyncClient', _FakeAsyncClient)
    service = RemoteAgentsLlmService()
    assert service.can_run_without_request_context() is False
    result = await service.run(module='strategy_spec_runtime_daily_report', variables={})
    assert not result.ok and result.error == 'Cloud authorization is not configured'
    assert not _FakeAsyncClient.calls
