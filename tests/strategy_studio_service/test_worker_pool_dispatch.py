from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.strategy_studio_service import api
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


@pytest.mark.asyncio
async def test_simulation_dispatch_uses_same_worker_pool_contract(monkeypatch) -> None:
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

    await service.dispatch_simulation_to_worker_pool("ssim_test")

    assert captured["reason"] == "simulations_dispatch"
    assert captured["path"] == "/strategy-studio/internal/workers/simulations/ssim_test/run"


@pytest.mark.asyncio
async def test_internal_simulation_worker_tracks_active_task() -> None:
    captured: dict[str, bool] = {}

    class _Runner:
        def __init__(self) -> None:
            self._tasks: dict[str, object] = {}

        async def _run(self, run_id: str) -> None:
            captured["activeDuringRun"] = run_id in self._tasks

    runner = _Runner()
    request = SimpleNamespace(
        headers={"x-strategy-studio-worker-dispatch": "1"},
        app=SimpleNamespace(state=SimpleNamespace(strategy_studio_simulation_runner=runner)),
    )

    result = await api.run_simulation_worker_job("ssim_test", request)

    assert result == {"runId": "ssim_test", "status": "completed"}
    assert captured["activeDuringRun"] is True
    assert runner._tasks == {}


@pytest.mark.asyncio
async def test_worker_pool_cancel_and_active_queries_cover_all_containers(monkeypatch) -> None:
    calls: list[tuple[str, str, str]] = []

    class _Response:
        def __init__(self, status_code: int, payload: dict[str, bool]) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict[str, bool]:
            return self._payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400 and self.status_code != 404:
                raise AssertionError(f"unexpected status {self.status_code}")

    class _Client:
        def __init__(self, *, base_url: str, **_kwargs: object) -> None:
            self.base_url = base_url

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, path: str, **_kwargs: object) -> _Response:
            calls.append(("POST", self.base_url, path))
            found = self.base_url.endswith("-2:8112")
            return _Response(200 if found else 404, {"cancelled": found})

        async def get(self, path: str, **_kwargs: object) -> _Response:
            calls.append(("GET", self.base_url, path))
            active = self.base_url.endswith("-2:8112")
            return _Response(200, {"active": active})

    monkeypatch.setattr("src.strategy_studio_service.service.httpx.AsyncClient", _Client)
    service = StrategyStudioService(
        signal_channel="strategy-studio-signals",
        stage_job_channel="strategy-studio-stage-jobs",
        worker_pool_enabled=True,
        worker_pool_container_count=2,
        worker_pool_base_url_template="http://cloud-strategy-studio-worker-{index}:8112",
    )

    assert await service.cancel_worker_pool_job("simulations", "ssim_test") is True
    assert await service.is_worker_pool_job_active("backtests", "sbt_test") is True
    assert calls == [
        ("POST", "http://cloud-strategy-studio-worker-1:8112", "/strategy-studio/internal/workers/simulations/ssim_test/cancel"),
        ("POST", "http://cloud-strategy-studio-worker-2:8112", "/strategy-studio/internal/workers/simulations/ssim_test/cancel"),
        ("GET", "http://cloud-strategy-studio-worker-1:8112", "/strategy-studio/internal/workers/backtests/sbt_test/active"),
        ("GET", "http://cloud-strategy-studio-worker-2:8112", "/strategy-studio/internal/workers/backtests/sbt_test/active"),
    ]
