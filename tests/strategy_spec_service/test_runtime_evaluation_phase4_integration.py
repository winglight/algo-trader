from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

import pytest

from src.common.env_shared import parse_env_file
from src.database.engine import create_async_engine
from src.database.settings import DatabaseSettings
from src.redis_client.manager import RedisClientManager
from src.redis_client.settings import RedisSettings
from src.strategy_spec_service.runtime_evaluation_repository import StrategySpecRuntimeEvaluationRepository
from src.strategy_spec_service.runtime_evaluation_schemas import (
    StrategySpecRuntimeBaselineRequest,
    StrategySpecRuntimeEvaluationSettings,
    StrategySpecRuntimeReportGenerateRequest,
)
from src.strategy_spec_service.runtime_evaluation_service import StrategySpecRuntimeEvaluationService
from src.strategy_spec_service.schemas import StrategySpecPerformanceDetailResponse


def _localize_url(url: str, container_hosts: set[str], local_host: str) -> str:
    parts = urlsplit(url)
    if parts.hostname not in container_hosts:
        return url
    netloc = local_host
    if parts.username or parts.password:
        netloc = parts.username or ""
        if parts.password:
            netloc += f":{parts.password}"
        netloc += f"@{local_host}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env_file = Path(".env")
    if env_file.exists():
        env.update(parse_env_file(env_file))
    if not env.get("MARIADB_URL"):
        pytest.skip("MARIADB_URL is required for Phase 4 integration tests")
    if not env.get("REDIS_URL"):
        pytest.skip("REDIS_URL is required for Phase 4 integration tests")
    env["MARIADB_URL"] = _localize_url(env["MARIADB_URL"], {"mariadb", "middle-mariadb-1"}, "127.0.0.1")
    env["REDIS_URL"] = _localize_url(env["REDIS_URL"], {"redis", "middle-redis-1"}, "127.0.0.1")
    return env


def _redis_settings_from_url(url: str) -> RedisSettings:
    parts = urlsplit(url)
    settings = RedisSettings()
    settings.host = parts.hostname or "127.0.0.1"
    settings.port = parts.port or 6379
    settings.password = parts.password
    if parts.path.strip("/"):
        settings.db = int(parts.path.strip("/"))
    query = parse_qs(parts.query)
    if "socket_timeout" in query:
        settings.socket_timeout = float(query["socket_timeout"][-1])
    if "socket_connect_timeout" in query:
        settings.socket_connect_timeout = float(query["socket_connect_timeout"][-1])
    return settings


class _SpecService:
    async def get_deployment_performance(self, deployment_id: int, **_: Any) -> StrategySpecPerformanceDetailResponse:
        assert deployment_id == 424242
        return StrategySpecPerformanceDetailResponse.model_validate(
            {
                "scope": "deployment",
                "packageId": 9001,
                "versionId": 9002,
                "deploymentId": deployment_id,
                "packageKey": "phase4-integration-package",
                "packageName": "Phase 4 Integration Package",
                "versionLabel": "v1",
                "deploymentStatus": "running",
                "realizedPnl": 128.5,
                "unrealizedPnl": 0,
                "commission": 1.5,
                "netPnl": 127.0,
                "tradeCount": 42,
                "filledOrderCount": 42,
                "winRate": 0.62,
                "profitFactor": 1.8,
                "maxDrawdown": 18.0,
                "sharpe": 1.1,
                "openPositionGroupCount": 0,
                "closedPositionGroupCount": 21,
                "byDay": [],
                "recentOrders": [],
                "positionGroups": [],
                "rangeStart": "2026-06-02T00:00:00Z",
                "rangeEnd": "2026-06-03T00:00:00Z",
                "ordersPage": 1,
                "ordersPageSize": 50,
                "ordersTotal": 42,
                "updatedAt": "2026-06-03T00:00:00Z",
            }
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_phase4_runtime_evaluation_uses_real_mariadb_and_redis() -> None:
    env = _env()
    redis_manager = RedisClientManager(_redis_settings_from_url(env["REDIS_URL"]))
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    repository = StrategySpecRuntimeEvaluationRepository(engine.session_factory())
    deployment_id = 424242
    try:
        redis_client = await redis_manager.init_pool()
        registry = await redis_client.hget("services:registry", "strategy-spec")
        assert registry is not None

        await repository.ensure_schema()
        await repository.execute("DELETE FROM spec_runtime_performance_reports WHERE deployment_id = ?", (deployment_id,))
        await repository.execute("DELETE FROM spec_runtime_daily_performance WHERE deployment_id = ?", (deployment_id,))
        await repository.execute("DELETE FROM spec_runtime_backtest_baselines WHERE deployment_id = ?", (deployment_id,))
        await repository.execute("DELETE FROM spec_runtime_evaluation_settings WHERE settings_key = ?", ("default",))

        service = StrategySpecRuntimeEvaluationService(repository, spec_service=_SpecService())  # type: ignore[arg-type]
        settings, _ = await service.save_settings(
            StrategySpecRuntimeEvaluationSettings(
                dailyReportTime="16:05",
                minPaperTradesForJudgement=10,
            ),
            updated_by="phase4-integration",
        )
        assert settings.daily_report_time == "16:05"
        assert settings.min_paper_trades_for_judgement == 10

        baseline = await service.save_baseline(
            deployment_id,
            StrategySpecRuntimeBaselineRequest(
                packageId="9001",
                versionId="9002",
                workflowId="phase4-workflow",
                backtestRunId="phase4-backtest-run",
                baseline={
                    "tradeCount": 40,
                    "winRate": 0.6,
                    "profitFactor": 1.7,
                    "maxDrawdown": 20,
                    "netPnl": 100,
                },
            ),
        )
        assert baseline.deployment_id == deployment_id
        assert baseline.baseline["profitFactor"] == 1.7

        report = await service.generate_report(
            StrategySpecRuntimeReportGenerateRequest(
                deploymentId=deployment_id,
                periodType="daily",
                includeLlm=False,
                periodStart="2026-06-02T00:00:00Z",
                periodEnd="2026-06-03T00:00:00Z",
            )
        )
        assert report.deployment_id == deployment_id
        assert report.period_type == "daily"
        assert report.recommendation == "continue_observation"
        assert report.drift_type == "random_variation"
        assert report.report["llmStatus"] == "not_requested"

        reports, total = await service.list_reports(deployment_id=deployment_id, period_type="daily")
        assert total >= 1
        assert reports[0].report_id == report.report_id

        daily_row = await repository.fetch_one(
            "SELECT trade_count, total_pnl, profit_factor FROM spec_runtime_daily_performance WHERE deployment_id = ?",
            (deployment_id,),
        )
        assert daily_row is not None
        assert int(daily_row["trade_count"]) == 42
        assert float(daily_row["total_pnl"]) == 127.0
        assert float(daily_row["profit_factor"]) == 1.8
    finally:
        await redis_manager.close()
        await engine.dispose()
