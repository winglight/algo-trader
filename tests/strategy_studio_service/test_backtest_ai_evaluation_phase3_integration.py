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
from src.strategy_studio_service.backtest_evaluation_repository import StudioBacktestAiEvaluationRepository
from src.strategy_studio_service.backtest_evaluation_schemas import StudioBacktestAiEvaluationGenerateRequest
from src.strategy_studio_service.backtest_evaluation_service import StudioBacktestAiEvaluationService
from src.strategy_studio_service.backtest_schemas import (
    StudioBacktestReportResponse,
    StudioBacktestRunSummary,
    StudioBacktestTradeRecord,
)


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env_file = Path(".env")
    if env_file.exists():
        env.update(parse_env_file(env_file))
    if not env.get("MARIADB_URL"):
        pytest.skip("MARIADB_URL is required for Phase 3 integration tests")
    if not env.get("REDIS_URL"):
        pytest.skip("REDIS_URL is required for Phase 3 integration tests")
    env["MARIADB_URL"] = _localize_url(env["MARIADB_URL"], {"mariadb", "middle-mariadb-1"}, "127.0.0.1")
    env["REDIS_URL"] = _localize_url(env["REDIS_URL"], {"redis", "middle-redis-1"}, "127.0.0.1")
    return env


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


class _Runner:
    def __init__(self, run_id: str) -> None:
        self.run_id = run_id

    def get_run(self, run_id: str) -> StudioBacktestRunSummary:
        if run_id != self.run_id:
            raise KeyError(run_id)
        return StudioBacktestRunSummary.model_validate(
            {
                "runId": run_id,
                "workflowId": "wf-phase3",
                "strategyName": "Phase 3 Integration Strategy",
                "symbols": ["SPY"],
                "timeframe": "1d",
                "timeframes": ["1d"],
                "status": "completed",
                "progress": 1,
                "processedBars": 10,
                "totalBars": 10,
                "liveTradeCount": 1,
                "totalPnl": 120,
                "winRate": 1,
                "createdAt": "2026-06-03T00:00:00Z",
                "updatedAt": "2026-06-03T00:00:00Z",
            }
        )

    def get_report(self, run_id: str) -> StudioBacktestReportResponse:
        self.get_run(run_id)
        return StudioBacktestReportResponse.model_validate(
            {
                "runId": run_id,
                "batchId": "sbtb_phase3",
                "workflow": {"workflowId": "wf-phase3", "name": "Phase 3 Integration Strategy"},
                "window": {"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-02-01T00:00:00Z"},
                "universe": {"symbols": ["SPY"], "timeframe": "1d", "timeframes": ["1d"]},
                "execution": {"totalPnl": 120, "totalReturn": 0.012, "maxDrawdown": 20, "endingEquity": 100120},
                "orders": {"total": 2, "filled": 2, "rejected": 0},
                "trades": {"total": 1, "winRate": 1, "profitFactor": 2.5},
                "exitEngine": {"variantId": "fixed"},
                "request": {"workflowId": "wf-phase3"},
                "curves": {"equity": [{"time": "2026-01-01T00:00:00Z", "value": 100000}]},
                "chart": {},
                "tradeList": [],
                "logs": [],
                "notes": [],
                "generatedAt": "2026-06-03T00:00:00Z",
            }
        )

    async def get_report_async(self, run_id: str) -> StudioBacktestReportResponse:
        return self.get_report(run_id)

    def get_trades(self, run_id: str) -> list[StudioBacktestTradeRecord]:
        self.get_run(run_id)
        return [
            StudioBacktestTradeRecord.model_validate(
                {
                    "tradeId": "trade-phase3",
                    "symbol": "SPY",
                    "side": "LONG",
                    "quantity": 1,
                    "entryTime": "2026-01-05T00:00:00Z",
                    "entryPrice": 100,
                    "exitTime": "2026-01-10T00:00:00Z",
                    "exitPrice": 120,
                    "pnl": 20,
                    "exitReason": "take_profit",
                    "holdingSeconds": 432000,
                }
            )
        ]

    async def get_trades_async(self, run_id: str) -> list[StudioBacktestTradeRecord]:
        return self.get_trades(run_id)

    def get_curves(self, run_id: str) -> dict[str, list[dict[str, Any]]]:
        self.get_run(run_id)
        return {"equity": [{"time": "2026-01-01T00:00:00Z", "value": 100000}], "drawdown": []}

    async def get_curves_async(self, run_id: str) -> dict[str, list[dict[str, Any]]]:
        return self.get_curves(run_id)


class _FailingLlm:
    async def run(self, **_: Any) -> Any:
        return type("Result", (), {"ok": False, "log_id": "phase3-llm-log", "error": "LLM request failed", "json_payload": None})()


class _MemoryEvaluationRepository:
    def __init__(self) -> None:
        self.saved: dict[str, Any] | None = None

    async def latest_for_run(self, run_id: str) -> dict[str, Any] | None:
        return self.saved if self.saved and self.saved.get("runId") == run_id else None

    async def save_evaluation(self, **kwargs: Any) -> dict[str, Any]:
        evaluation = kwargs.get("evaluation")
        self.saved = {
            "evaluationId": kwargs["evaluation_id"],
            "runId": kwargs["run_id"],
            "status": kwargs["status"],
            "templateId": kwargs["template_id"],
            "llmLogId": kwargs["llm_log_id"],
            "inputSummary": kwargs["input_summary"],
            "evaluation": evaluation,
            "error": kwargs.get("error_message"),
        }
        if isinstance(evaluation, dict):
            self.saved.update(evaluation)
        return self.saved


class _MonteCarloRepository:
    async def latest_report_for_source(self, source_type: str, source_run_id: str | None) -> dict[str, Any] | None:
        if source_type == "backtest" and source_run_id:
            return {"analysisId": "mc_run", "verdict": "watch", "reliabilityScore": 0.7}
        if source_type == "backtest_batch" and source_run_id:
            return {"analysisId": "mc_batch", "verdict": "ready", "overfit": {"risk": "low"}}
        return None


class _CapturingLlm:
    def __init__(self) -> None:
        self.variables: dict[str, Any] | None = None

    async def run(self, **kwargs: Any) -> Any:
        self.variables = kwargs["variables"]
        return type(
            "Result",
            (),
            {
                "ok": True,
                "log_id": "llm-log",
                "error": None,
                "json_payload": {
                    "recommendation": "paper_test",
                    "confidenceScore": 0.8,
                    "summary": "MC evidence is included.",
                },
            },
        )()


@pytest.mark.asyncio
async def test_backtest_ai_evaluation_sends_monte_carlo_context_to_llm() -> None:
    run_id = "phase3_unit_run"
    llm = _CapturingLlm()
    service = StudioBacktestAiEvaluationService(
        _MemoryEvaluationRepository(),  # type: ignore[arg-type]
        runner=_Runner(run_id),  # type: ignore[arg-type]
        llm_service=llm,  # type: ignore[arg-type]
        monte_carlo_repository=_MonteCarloRepository(),  # type: ignore[arg-type]
    )

    result = await service.generate(run_id, StudioBacktestAiEvaluationGenerateRequest(includeTrades=1))

    assert result["status"] == "evaluated"
    assert llm.variables is not None
    assert llm.variables["monteCarlo"]["backtest"]["analysisId"] == "mc_run"
    assert llm.variables["monteCarlo"]["batch"]["analysisId"] == "mc_batch"


@pytest.mark.asyncio
async def test_backtest_ai_evaluation_exposes_only_constrained_strategy_patch_operations() -> None:
    run_id = "phase3_patch_run"
    repository = _MemoryEvaluationRepository()
    repository.saved = {
        "runId": run_id,
        "status": "evaluated",
        "evaluation": {
            "summary": "A small signal-rule adjustment is testable.",
            "workflowPatch": {
                "summary": "Tighten the existing signal rule.",
                "operations": [
                    {
                        "type": "merge_node_config",
                        "nodeId": "signal_rule_engine",
                        "configPatch": {"entryRules": [{"id": "rule-1"}]},
                        "reason": "Low-quality entries occurred during drawdowns.",
                    },
                    {"type": "delete_node", "nodeId": "market_bars", "configPatch": {"x": 1}},
                    {"type": "merge_node_config", "nodeId": "", "configPatch": {"entryRules": []}},
                ],
            },
        },
    }
    service = StudioBacktestAiEvaluationService(
        repository,  # type: ignore[arg-type]
        runner=_Runner(run_id),  # type: ignore[arg-type]
    )

    patch = await service.build_strategy_patch(run_id)

    assert patch.applicable is True
    assert patch.workflow_id == "wf-phase3"
    assert patch.summary == "Tighten the existing signal rule."
    assert patch.operations == [
        {
            "type": "merge_node_config",
            "nodeId": "signal_rule_engine",
            "configPatch": {"entryRules": [{"id": "rule-1"}]},
            "reason": "Low-quality entries occurred during drawdowns.",
            "evidence": None,
            "source": "backtest_ai_assessment",
        }
    ]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_phase3_backtest_ai_evaluation_uses_real_mariadb_and_redis() -> None:
    env = _env()
    redis_manager = RedisClientManager(_redis_settings_from_url(env["REDIS_URL"]))
    engine = create_async_engine(DatabaseSettings.from_env(env=env))
    try:
        redis_client = await redis_manager.init_pool()
        registry = await redis_client.hget("services:registry", "strategy-studio")
        assert registry is not None

        repository = StudioBacktestAiEvaluationRepository(engine.session_factory())
        await repository.ensure_schema()
        run_id = "phase3_integration_run"
        await repository.execute("DELETE FROM studio_backtest_ai_evaluations WHERE run_id = ?", (run_id,))
        service = StudioBacktestAiEvaluationService(repository, runner=_Runner(run_id), llm_service=_FailingLlm())  # type: ignore[arg-type]

        result = await service.generate(run_id, StudioBacktestAiEvaluationGenerateRequest(includeTrades=1))

        assert result["runId"] == run_id
        assert result["status"] == "llm_request_failed"
        assert result["llmLogId"] == "phase3-llm-log"
        assert result["inputSummary"]["trades"]["total"] == 1
        latest = await repository.latest_for_run(run_id)
        assert latest is not None
        assert latest["status"] == "llm_request_failed"
    finally:
        await redis_manager.close()
        await engine.dispose()
