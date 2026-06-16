"""In-process runner for Strategy Studio Monte Carlo analyses."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from src.common.monte_carlo import MonteCarloAnalysisConfig, run_monte_carlo

from .backtest_runner import StudioBacktestRunner
from .monte_carlo_inputs import (
    build_backtest_batch_monte_carlo_input,
    build_backtest_monte_carlo_input,
    build_studio_simulation_monte_carlo_input,
)
from .monte_carlo_repository import StudioMonteCarloRepository
from .monte_carlo_schemas import (
    StudioMonteCarloAnalysesResponse,
    StudioMonteCarloAnalysisCreateRequest,
    StudioMonteCarloAnalysisSummary,
)
from .simulation_repository import StudioSimulationRepository

_BACKTEST_COMPARE_MC_FIELDS = {
    "status",
    "analysisId",
    "reliabilityScore",
    "sampleStatus",
    "tradeCount",
    "originalPnlPercentile",
    "originalMaxDrawdownPercentile",
    "expectancyCiLow",
    "expectancyCiHigh",
    "sharpeCiLow",
    "sharpeCiHigh",
    "profitFactorCiLow",
    "profitFactorCiHigh",
    "p50MaxDrawdownPct",
    "p90MaxDrawdownPct",
    "p95MaxDrawdownPct",
    "p99MaxDrawdownPct",
    "currentRuinProbability",
    "costStressBreakEvenSlippageTicks",
    "costStressWorstPnlPct",
    "overfitRisk",
}


class StudioMonteCarloRunner:
    def __init__(
        self,
        repository: StudioMonteCarloRepository,
        *,
        backtest_runner: StudioBacktestRunner,
        simulation_repository: StudioSimulationRepository | None = None,
    ) -> None:
        self._repository = repository
        self._backtest_runner = backtest_runner
        self._simulation_repository = simulation_repository
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._conditions: dict[str, asyncio.Condition] = {}
        self._stream_versions: dict[str, int] = {}

    @property
    def repository(self) -> StudioMonteCarloRepository:
        return self._repository

    async def aclose(self) -> None:
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()

    async def create_analysis(self, request: StudioMonteCarloAnalysisCreateRequest) -> StudioMonteCarloAnalysisSummary:
        if request.source_type == "studio_simulation":
            raise ValueError("Simulation Monte Carlo must run inline during the simulation while runtime details are in memory.")
        analysis_id = f"mc_{uuid4().hex[:12]}"
        now = datetime.now(UTC)
        analysis = await self._repository.create_analysis(
            analysis_id=analysis_id,
            request_payload=request.model_dump(mode="json", by_alias=True),
            source_type=request.source_type,
            source_run_id=request.source_run_id,
            seed=request.seed,
            iteration_count=request.iteration_count,
            now=now,
        )
        await self._notify(analysis_id)
        self._tasks[analysis_id] = asyncio.create_task(self._run_analysis(analysis_id, request))
        return analysis

    async def list_analyses(
        self,
        *,
        source_type: str | None = None,
        source_run_id: str | None = None,
    ) -> StudioMonteCarloAnalysesResponse:
        items = await self._repository.list_analyses(source_type=source_type, source_run_id=source_run_id)
        return StudioMonteCarloAnalysesResponse(items=items, total=len(items))

    async def get_analysis(self, analysis_id: str) -> StudioMonteCarloAnalysisSummary:
        analysis = await self._repository.get_analysis(analysis_id)
        if analysis is None:
            raise KeyError(analysis_id)
        return analysis

    async def get_report(self, analysis_id: str) -> dict[str, Any]:
        report = await self._repository.get_report(analysis_id)
        if report is None:
            raise KeyError(analysis_id)
        return report

    async def cancel(self, analysis_id: str) -> StudioMonteCarloAnalysisSummary:
        task = self._tasks.get(analysis_id)
        if task is not None and not task.done():
            task.cancel()
        analysis = await self._repository.cancel(analysis_id, now=datetime.now(UTC))
        if analysis is None:
            raise KeyError(analysis_id)
        await self._notify(analysis_id)
        return analysis

    async def rerun(self, analysis_id: str) -> StudioMonteCarloAnalysisSummary:
        payload = await self._repository.get_request_payload(analysis_id)
        if payload is None:
            raise KeyError(analysis_id)
        request = StudioMonteCarloAnalysisCreateRequest.model_validate(payload)
        if request.source_type == "studio_simulation":
            raise ValueError("Completed simulation Monte Carlo analyses cannot be rerun; rerun the simulation with MC stress enabled.")
        return await self.create_analysis(request)

    async def enrich_backtest_compare(self, response: Any) -> Any:
        for item in response.items:
            metrics = await self._repository.latest_compare_metrics(item.run_id)
            if metrics:
                item.mc = {
                    key: value
                    for key, value in metrics.items()
                    if key in _BACKTEST_COMPARE_MC_FIELDS
                }
            else:
                item.mc = {"status": "not_run"}
        return response

    async def _run_analysis(self, analysis_id: str, request: StudioMonteCarloAnalysisCreateRequest) -> None:
        try:
            await self._repository.mark_running(analysis_id, now=datetime.now(UTC))
            await self._notify(analysis_id)
            if request.source_type == "backtest":
                input_set = await build_backtest_monte_carlo_input(
                    runner=self._backtest_runner,
                    run_id=request.source_run_id,
                )
            elif request.source_type == "backtest_batch":
                input_set = await build_backtest_batch_monte_carlo_input(
                    runner=self._backtest_runner,
                    batch_id=request.source_run_id,
                )
                input_set.metadata["componentEvidence"] = await self._batch_component_evidence(input_set, request)
            elif request.source_type == "studio_simulation":
                if self._simulation_repository is None:
                    raise ValueError("Simulation Monte Carlo analysis is not available")
                input_set = await build_studio_simulation_monte_carlo_input(
                    repository=self._simulation_repository,
                    run_id=request.source_run_id,
                )
            else:
                raise ValueError(f"Unsupported Monte Carlo source type: {request.source_type}")
            await self._set_progress(analysis_id, 0.35)
            config = MonteCarloAnalysisConfig(
                seed=request.seed,
                iterationCount=request.iteration_count,
                methods=request.methods,
                constraints=request.constraints,
                stress=request.stress,
                positionSizing=request.position_sizing,
            )
            await self._set_progress(analysis_id, 0.55)
            report = run_monte_carlo(
                analysis_id=analysis_id,
                input_set=input_set,
                config=config,
            )
            await self._repository.save_report(
                analysis_id,
                report.model_dump(mode="json", by_alias=True),
                now=datetime.now(UTC),
            )
            await self._notify(analysis_id)
        except asyncio.CancelledError:
            await self._repository.cancel(analysis_id, now=datetime.now(UTC))
            await self._notify(analysis_id)
            raise
        except Exception as exc:  # noqa: BLE001
            await self._repository.mark_failed(analysis_id, str(exc), now=datetime.now(UTC))
            await self._notify(analysis_id)

    async def _set_progress(self, analysis_id: str, progress: float) -> None:
        await self._repository.update_progress(analysis_id, progress, now=datetime.now(UTC))
        await self._notify(analysis_id)

    async def stream_payload(self, analysis_id: str) -> dict[str, Any]:
        analysis = await self.get_analysis(analysis_id)
        payload: dict[str, Any] = {
            "analysis": analysis.model_dump(mode="json", by_alias=True),
            "streamVersion": self._stream_versions.get(analysis_id, 0),
        }
        if analysis.status in {"completed", "blocked"}:
            report = await self._repository.get_report(analysis_id)
            if report is not None:
                payload["report"] = report
        return payload

    async def wait_for_update(self, analysis_id: str, last_version: int, timeout: float = 15.0) -> dict[str, Any]:
        condition = self._condition(analysis_id)
        async with condition:
            if self._stream_versions.get(analysis_id, 0) <= last_version:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(condition.wait(), timeout=timeout)
        return await self.stream_payload(analysis_id)

    def _condition(self, analysis_id: str) -> asyncio.Condition:
        condition = self._conditions.get(analysis_id)
        if condition is None:
            condition = asyncio.Condition()
            self._conditions[analysis_id] = condition
        return condition

    async def _notify(self, analysis_id: str) -> None:
        self._stream_versions[analysis_id] = self._stream_versions.get(analysis_id, 0) + 1
        condition = self._condition(analysis_id)
        async with condition:
            condition.notify_all()

    async def _batch_component_evidence(
        self,
        input_set: Any,
        request: StudioMonteCarloAnalysisCreateRequest,
    ) -> dict[str, Any]:
        backtest_mc: list[dict[str, Any]] = []
        for item in input_set.batch_runs:
            run_id = str(item.get("runId") or "")
            if not run_id:
                continue
            report = await self._repository.latest_report_for_source("backtest", run_id)
            if report:
                backtest_mc.append(
                    {
                        "sourceRunId": run_id,
                        "analysisId": report.get("analysisId"),
                        "verdict": report.get("verdict"),
                        "reliabilityScore": report.get("reliabilityScore"),
                        "sampleQuality": report.get("sampleQuality"),
                        "compareMetrics": report.get("compareMetrics"),
                    }
                )
        simulation_mc: list[dict[str, Any]] = []
        simulation_run_ids = request.constraints.get("simulationRunIds")
        if isinstance(simulation_run_ids, list):
            for raw_run_id in simulation_run_ids:
                run_id = str(raw_run_id).strip()
                if not run_id:
                    continue
                report = await self._repository.latest_report_for_source("studio_simulation", run_id)
                if report:
                    simulation_mc.append(
                        {
                            "sourceRunId": run_id,
                            "analysisId": report.get("analysisId"),
                            "verdict": report.get("verdict"),
                            "reliabilityScore": report.get("reliabilityScore"),
                            "compareMetrics": report.get("compareMetrics"),
                            "executionStress": report.get("executionStress"),
                            "riskRuleStress": report.get("riskRuleStress"),
                            "parameterFragility": report.get("parameterFragility"),
                        }
                    )
        return {"backtestMc": backtest_mc, "simulationMc": simulation_mc}
