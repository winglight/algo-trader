from __future__ import annotations

import pytest

from src.strategy_studio_service.service import StrategyStudioService


@pytest.mark.asyncio
async def test_backtest_dispatch_bypasses_environment_proxy(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Client:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def post(self, path: str, **kwargs: object) -> _Response:
            captured["path"] = path
            captured["post_kwargs"] = kwargs
            return _Response()

    monkeypatch.setattr("src.strategy_studio_service.service.httpx.AsyncClient", _Client)
    service = StrategyStudioService(
        signal_channel="strategy-studio-signals",
        stage_job_channel="strategy-studio-stage-jobs",
        worker_pool_enabled=True,
        worker_pool_base_url_template="http://cloud-strategy-studio-worker-{index}:8112",
    )

    async def _reconcile(*, reason: str) -> None:
        captured["reason"] = reason

    service._reconcile_worker_pool_runtime = _reconcile  # type: ignore[method-assign]
    await service.dispatch_backtest_to_worker_pool("sbt_test")

    assert captured["base_url"] == "http://cloud-strategy-studio-worker-1:8112"
    assert captured["trust_env"] is False
    assert captured["path"] == "/strategy-studio/internal/workers/backtests/sbt_test/run"
