"""Use cases for Strategy Studio simulation AI evaluation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import Counter
from datetime import UTC, datetime
from typing import Any, Mapping
from uuid import uuid4

from src.llm import LlmService

from .simulation_evaluation_repository import StudioSimulationAiEvaluationRepository
from .simulation_evaluation_schemas import (
    StudioSimulationAiEvaluationGenerateRequest,
    StudioSimulationAiEvaluationManualRequest,
)
from .simulation_runner import StudioSimulationRunner
from .monte_carlo_repository import StudioMonteCarloRepository

LOGGER = logging.getLogger(__name__)
_ACTIVE_EVALUATION_STATUSES = {"queued", "running"}


class StudioSimulationAiEvaluationService:
    def __init__(
        self,
        repository: StudioSimulationAiEvaluationRepository,
        *,
        runner: StudioSimulationRunner,
        llm_service: LlmService | None = None,
        monte_carlo_repository: StudioMonteCarloRepository | None = None,
        llm_timeout_seconds: float = 300.0,
    ) -> None:
        self._repository = repository
        self._runner = runner
        self._llm_service = llm_service
        self._monte_carlo_repository = monte_carlo_repository
        self._llm_timeout_seconds = max(float(llm_timeout_seconds), 1.0)
        self._tasks: dict[str, asyncio.Task[dict[str, Any]]] = {}

    async def aclose(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def latest(self, run_id: str) -> dict[str, Any] | None:
        await self._runner.get_run(run_id)
        return await self._repository.latest_for_run(run_id)

    async def generate(self, run_id: str, request: StudioSimulationAiEvaluationGenerateRequest) -> dict[str, Any]:
        run = await self._runner.get_run(run_id)
        if run.status != "completed":
            raise ValueError("Simulation AI evaluation requires a completed run")
        latest = await self._repository.latest_for_run(run_id)
        if latest is not None and str(latest.get("status") or "") in _ACTIVE_EVALUATION_STATUSES:
            self._start_background_evaluation(run_id, request)
            return latest
        queued = await self._save_evaluation(
            evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
            run_id=run_id,
            status="queued",
            template_id=request.template_id,
            llm_log_id=None,
            input_summary={
                "runId": run_id,
                "status": "queued",
                "queuedAt": datetime.now(UTC).isoformat(),
            },
            evaluation=None,
            error_message=None,
        )
        self._start_background_evaluation(run_id, request)
        return queued

    async def generate_now(self, run_id: str, request: StudioSimulationAiEvaluationGenerateRequest) -> dict[str, Any]:
        return await self._generate_now(run_id, request)

    def _start_background_evaluation(self, run_id: str, request: StudioSimulationAiEvaluationGenerateRequest) -> None:
        existing = self._tasks.get(run_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(self._generate_now(run_id, request))
        self._tasks[run_id] = task

        def _discard(completed: asyncio.Task[dict[str, Any]]) -> None:
            if self._tasks.get(run_id) is completed:
                self._tasks.pop(run_id, None)
            with contextlib.suppress(asyncio.CancelledError):
                exc = completed.exception()
                if exc is not None:
                    LOGGER.error(
                        "Simulation AI evaluation task failed for %s",
                        run_id,
                        exc_info=(type(exc), exc, exc.__traceback__),
                    )

        task.add_done_callback(_discard)

    async def _generate_now(self, run_id: str, request: StudioSimulationAiEvaluationGenerateRequest) -> dict[str, Any]:
        run = await self._runner.get_run(run_id)
        if run.status != "completed":
            raise ValueError("Simulation AI evaluation requires a completed run")
        await self._save_evaluation(
            evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
            run_id=run_id,
            status="running",
            template_id=request.template_id,
            llm_log_id=None,
            input_summary={
                "runId": run_id,
                "status": "running",
                "startedAt": datetime.now(UTC).isoformat(),
            },
            evaluation=None,
            error_message=None,
        )
        summary: dict[str, Any] = {
            "runId": run_id,
            "status": "running",
        }
        try:
            summary = await self._build_input_summary(run_id, include_events=request.include_events)
            if self._llm_service is None:
                return await self._save_evaluation(
                    evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
                    run_id=run_id,
                    status="llm_not_configured",
                    template_id=request.template_id,
                    llm_log_id=None,
                    input_summary=summary,
                    evaluation=None,
                    error_message="LLM service is not configured",
                )
            result = await asyncio.wait_for(
                self._llm_service.run(
                    module="strategy_simulation_evaluation",
                    template_id=request.template_id,
                    variables=self._llm_variables(summary),
                    request_id=run_id,
                ),
                timeout=self._llm_timeout_seconds,
            )
        except TimeoutError:
            return await self._save_evaluation(
                evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
                run_id=run_id,
                status="llm_request_failed",
                template_id=request.template_id,
                llm_log_id=None,
                input_summary=summary,
                evaluation=None,
                error_message=f"Simulation AI evaluation timed out after {self._llm_timeout_seconds:g} seconds",
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Simulation AI evaluation failed before LLM result for %s", run_id)
            return await self._save_evaluation(
                evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
                run_id=run_id,
                status="llm_request_failed",
                template_id=request.template_id,
                llm_log_id=None,
                input_summary=summary,
                evaluation=None,
                error_message=str(exc) or "LLM request failed",
            )
        if not result.ok:
            return await self._save_evaluation(
                evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
                run_id=run_id,
                status="llm_request_failed",
                template_id=request.template_id,
                llm_log_id=result.log_id,
                input_summary=summary,
                evaluation=None,
                error_message=result.error or "LLM request failed",
            )
        if not isinstance(result.json_payload, dict):
            return await self._save_evaluation(
                evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
                run_id=run_id,
                status="llm_parse_failed",
                template_id=request.template_id,
                llm_log_id=result.log_id,
                input_summary=summary,
                evaluation=None,
                error_message="LLM response did not contain a JSON object",
            )
        evaluation = dict(result.json_payload)
        evaluation.setdefault("runId", run_id)
        return await self._save_evaluation(
            evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
            run_id=run_id,
            status="evaluated",
            template_id=request.template_id,
            llm_log_id=result.log_id,
            input_summary=summary,
            evaluation=evaluation,
        )

    async def save_manual(self, run_id: str, request: StudioSimulationAiEvaluationManualRequest) -> dict[str, Any]:
        run = await self._runner.get_run(run_id)
        if run.status != "completed":
            raise ValueError("Manual simulation AI evaluation requires a completed run")
        evaluation = self._normalize_manual_evaluation(run_id, request.evaluation)
        summary = await self._build_input_summary(run_id, include_events=0)
        return await self._save_evaluation(
            evaluation_id=f"sim_eval_{uuid4().hex[:16]}",
            run_id=run_id,
            status="manual_evaluated",
            template_id=request.template_id,
            llm_log_id=None,
            input_summary=summary,
            evaluation=evaluation,
        )

    async def _save_evaluation(
        self,
        *,
        evaluation_id: str,
        run_id: str,
        status: str,
        template_id: str | None,
        llm_log_id: str | None,
        input_summary: Mapping[str, Any],
        evaluation: Mapping[str, Any] | None,
        error_message: str | None = None,
    ) -> dict[str, Any]:
        saved = await self._repository.save_evaluation(
            evaluation_id=evaluation_id,
            run_id=run_id,
            status=status,
            template_id=template_id,
            llm_log_id=llm_log_id,
            input_summary=input_summary,
            evaluation=evaluation,
            error_message=error_message,
        )
        notify = getattr(self._runner, "notify_run_updated", None)
        if callable(notify):
            await notify(run_id)
        return saved

    async def _build_input_summary(self, run_id: str, *, include_events: int) -> dict[str, Any]:
        report = await self._runner.get_report(run_id)
        analysis_limit = max(include_events, 0)
        risk_events = await self._runner.repository.get_risk_events(run_id, limit=analysis_limit) if analysis_limit else []
        exit_events = await self._runner.repository.get_exit_events(run_id, limit=analysis_limit) if analysis_limit else []
        order_events = await self._runner.repository.get_order_events(run_id, limit=analysis_limit) if analysis_limit else []
        monte_carlo_stress = await self._monte_carlo_stress_summary(run_id)
        event_sample = {
            "requestedLimit": analysis_limit,
            "riskEvents": len(risk_events),
            "exitEvents": len(exit_events),
            "orderEvents": len(order_events),
        }
        return {
            "runId": run_id,
            "llmInputMode": "brief_prompt_with_json_attachment",
            "eventSample": event_sample,
            "workflow": dict(report.workflow),
            "window": dict(report.window),
            "template": dict(report.template),
            "verdict": report.verdict,
            "confidenceScore": report.confidence_score,
            "stageSummaries": [dict(item) for item in report.stage_summaries],
            "signalDiagnostics": dict(report.signal_diagnostics),
            "riskDiagnostics": dict(report.risk_diagnostics),
            "exitDiagnostics": dict(report.exit_diagnostics),
            "orderDiagnostics": dict(report.order_diagnostics),
            "tradeDiagnostics": self._report_extra_dict(report, "tradeDiagnostics"),
            "recommendations": [dict(item) for item in report.recommendations],
            "monteCarloStress": monte_carlo_stress,
            "candidateDesignRequest": self._candidate_design_request(report),
            "localAnalysis": self._local_analysis(report, risk_events, exit_events, order_events),
            "constraints": [
                "The deterministic simulation report is the source of truth.",
                "Do not invent performance for parameters outside candidateComparisons.",
                "Untested recommendations must be labeled as next experiments, not verified optimizations.",
                "Detailed event rows are intentionally not provided to the LLM; use the attached local analysis only.",
                "Discuss PnL only when localAnalysis.tradeAndExitPerformance.availability.closedTradePnl is true and use only closedTradePerformance metrics from the simulation trade ledger.",
                "Do not use order-level expected PnL, ev_pnl, favorable excursion, MFE/MAE, or Exit Engine conversion/harvesting quality as strategy PnL evidence.",
                "Discuss Exit Engine only in terms of provided coverage, action counts, trigger reasons, and holding-time metrics.",
                "Classify conclusions into programIssues, simulationIssues, and strategyIssues.",
                "State whether the user should run suggested sweep and whether the workflow patch should be applied, with reasons.",
                "When candidateDesignRequest.needed is true, provide concrete structural workflowCandidates; avoid mechanical HMA/ADX-only sweeps.",
            ],
            "generatedAt": report.generated_at.isoformat(),
        }

    async def _monte_carlo_stress_summary(self, run_id: str) -> dict[str, Any]:
        if self._monte_carlo_repository is None:
            return {"status": "not_configured"}
        report = await self._monte_carlo_repository.latest_report_for_source("studio_simulation", run_id)
        if not report:
            latest = await self._monte_carlo_repository.latest_for_source("studio_simulation", run_id)
            if latest is None:
                return {"status": "not_run"}
            return {
                "status": latest.status,
                "analysisId": latest.analysis_id,
                "verdict": latest.verdict,
                "reliabilityScore": latest.reliability_score,
            }
        return self._compact_monte_carlo_report(report)

    @staticmethod
    def _compact_monte_carlo_report(report: Mapping[str, Any]) -> dict[str, Any]:
        recommendations = report.get("recommendations") if isinstance(report.get("recommendations"), list) else []
        compact_recommendations: list[dict[str, Any]] = []
        for item in recommendations[:8]:
            if not isinstance(item, Mapping):
                continue
            compact_recommendations.append(
                {
                    "type": item.get("type"),
                    "severity": item.get("severity"),
                    "title": item.get("title"),
                }
            )
        return {
            "status": "completed" if str(report.get("verdict") or "") != "blocked" else "blocked",
            "analysisId": report.get("analysisId"),
            "verdict": report.get("verdict"),
            "reliabilityScore": report.get("reliabilityScore"),
            "sampleQuality": report.get("sampleQuality"),
            "reliability": {
                "executionReadinessScore": dict(report.get("reliability") or {}).get("executionReadinessScore")
                if isinstance(report.get("reliability"), Mapping)
                else None,
                "baseline": dict(report.get("reliability") or {}).get("baseline")
                if isinstance(report.get("reliability"), Mapping)
                else None,
                "worstScenario": dict(report.get("reliability") or {}).get("worstScenario")
                if isinstance(report.get("reliability"), Mapping)
                else None,
            },
            "riskOfRuin": report.get("riskOfRuin") if isinstance(report.get("riskOfRuin"), Mapping) else {},
            "costStress": report.get("costStress") if isinstance(report.get("costStress"), Mapping) else {},
            "overfit": report.get("overfit") if isinstance(report.get("overfit"), Mapping) else {},
            "recommendations": compact_recommendations,
        }

    @staticmethod
    def _local_analysis(
        report: Any,
        risk_events: list[Mapping[str, Any]],
        exit_events: list[Mapping[str, Any]],
        order_events: list[Mapping[str, Any]],
    ) -> dict[str, Any]:
        risk_reason_counts: Counter[str] = Counter()
        risk_rule_counts: Counter[str] = Counter()
        for event in risk_events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            reasons = payload.get("reasons") if isinstance(payload.get("reasons"), list) else []
            for reason in reasons:
                if isinstance(reason, str) and reason.strip():
                    risk_reason_counts[reason.strip()] += 1
            rule_results = payload.get("ruleResults") if isinstance(payload.get("ruleResults"), list) else []
            for result in rule_results:
                if not isinstance(result, Mapping):
                    continue
                decision = str(result.get("decision") or "").strip().lower()
                if decision != "block":
                    continue
                rule_id = str(result.get("ruleId") or result.get("type") or "risk.rule").strip()
                risk_rule_counts[rule_id] += 1
        signal_metrics = dict((report.signal_diagnostics or {}).get("metrics") or {})
        risk_metrics = dict(report.risk_diagnostics or {})
        order_metrics = dict(report.order_diagnostics or {})
        trade_diagnostics = StudioSimulationAiEvaluationService._report_extra_dict(report, "tradeDiagnostics")
        trade_metrics = dict(trade_diagnostics.get("baseline") or {}) if isinstance(trade_diagnostics.get("baseline"), Mapping) else {}
        closed_trades = int(trade_metrics.get("closedTrades") or 0)
        return {
            "signalMetrics": signal_metrics,
            "riskMetrics": risk_metrics,
            "orderMetrics": order_metrics,
            "tradeMetrics": trade_metrics,
            "issueClassification": StudioSimulationAiEvaluationService._issue_classification(report),
            "tradeAndExitPerformance": {
                "availability": {
                    "actualTradeByTradeRealizedPnl": False,
                    "closedTradePnl": closed_trades > 0,
                    "exitStateSnapshots": bool(exit_events),
                    "note": (
                        "Closed-trade PnL is available only when closedTradePnl is true and must come from "
                        "closedTradePerformance. Order simulation aggregates remain execution-quality metrics, not "
                        "strategy PnL evidence."
                    ),
                },
                "closedTradePerformance": trade_metrics if closed_trades > 0 else {},
                "orderExecutionByExperiment": StudioSimulationAiEvaluationService._order_execution_performance(order_events),
                "exitEngineByExperiment": StudioSimulationAiEvaluationService._exit_engine_performance(exit_events, group_key="experiment"),
                "exitEngineByRule": StudioSimulationAiEvaluationService._exit_engine_performance(exit_events, group_key="rule"),
            },
            "topRiskBlockReasons": [
                {"reason": reason, "count": count}
                for reason, count in risk_reason_counts.most_common(12)
            ],
            "topBlockingRules": [
                {"ruleId": rule_id, "count": count}
                for rule_id, count in risk_rule_counts.most_common(12)
            ],
            "candidateComparisons": dict(report.signal_diagnostics or {}).get("candidateComparisons") or [],
        }

    @staticmethod
    def _report_extra_dict(report: Any, key: str) -> dict[str, Any]:
        if hasattr(report, "model_dump"):
            dumped = report.model_dump(mode="json", by_alias=True)
            value = dumped.get(key)
            return dict(value) if isinstance(value, Mapping) else {}
        value = getattr(report, key, None)
        return dict(value) if isinstance(value, Mapping) else {}

    @staticmethod
    def _order_execution_performance(events: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for event in events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            experiment_id = str(payload.get("experimentId") or "unknown")
            group = groups.setdefault(
                experiment_id,
                {
                    "experimentId": experiment_id,
                    "orders": 0,
                    "simulatedOrders": 0,
                    "rejectedOrders": 0,
                    "pLossValues": [],
                    "fillProbabilityValues": [],
                    "expectedSlippageValues": [],
                },
            )
            group["orders"] += 1
            status = str(payload.get("status") or "").lower()
            if status == "simulated":
                group["simulatedOrders"] += 1
            elif status == "rejected":
                group["rejectedOrders"] += 1
            asset_sim = payload.get("assetSimulation") if isinstance(payload.get("assetSimulation"), Mapping) else {}
            summary = asset_sim.get("summary") if isinstance(asset_sim.get("summary"), Mapping) else {}
            StudioSimulationAiEvaluationService._append_number(group["pLossValues"], summary.get("p_loss"))
            StudioSimulationAiEvaluationService._append_number(group["fillProbabilityValues"], summary.get("fill_prob_30s"))
            StudioSimulationAiEvaluationService._append_number(group["expectedSlippageValues"], summary.get("expected_slippage"))
        return [StudioSimulationAiEvaluationService._finalize_order_group(group) for group in groups.values()]

    @staticmethod
    def _exit_engine_performance(events: list[Mapping[str, Any]], *, group_key: str) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for event in events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            decision = payload.get("decision") if isinstance(payload.get("decision"), Mapping) else {}
            action = decision.get("action") if isinstance(decision.get("action"), Mapping) else {}
            source = decision.get("source") if isinstance(decision.get("source"), Mapping) else {}
            explanation = decision.get("explanation") if isinstance(decision.get("explanation"), Mapping) else {}
            experiment_id = str(payload.get("experimentId") or "unknown")
            rule_id = str(source.get("ruleId") or action.get("reason") or "no_rule_triggered")
            key = experiment_id if group_key == "experiment" else rule_id
            group = groups.setdefault(
                key,
                {
                    "experimentId": experiment_id if group_key == "experiment" else None,
                    "ruleId": rule_id if group_key == "rule" else None,
                    "exitEvents": 0,
                    "actionCounts": Counter(),
                    "reasonCounts": Counter(),
                    "holdingBarsValues": [],
                    "holdingSecondsValues": [],
                },
            )
            group["exitEvents"] += 1
            action_type = str(action.get("type") or "UNKNOWN")
            reason = str(action.get("reason") or "unknown")
            group["actionCounts"][action_type] += 1
            group["reasonCounts"][reason] += 1
            StudioSimulationAiEvaluationService._append_number(group["holdingBarsValues"], explanation.get("holdingBars"))
            StudioSimulationAiEvaluationService._append_number(group["holdingSecondsValues"], explanation.get("holdingSeconds"))
        return [StudioSimulationAiEvaluationService._finalize_exit_group(group) for group in groups.values()]

    @staticmethod
    def _append_number(values: list[float], value: Any) -> None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return
        values.append(number)

    @staticmethod
    def _stats(values: list[float]) -> dict[str, float | None]:
        if not values:
            return {"avg": None, "min": None, "max": None, "total": None}
        return {
            "avg": round(sum(values) / len(values), 6),
            "min": round(min(values), 6),
            "max": round(max(values), 6),
            "total": round(sum(values), 6),
        }

    @staticmethod
    def _coerce_float(value: Any) -> float | None:
        try:
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _finalize_order_group(group: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "experimentId": group.get("experimentId"),
            "orders": group.get("orders", 0),
            "simulatedOrders": group.get("simulatedOrders", 0),
            "rejectedOrders": group.get("rejectedOrders", 0),
            "pLoss": StudioSimulationAiEvaluationService._stats(list(group.get("pLossValues") or [])),
            "fillProbability": StudioSimulationAiEvaluationService._stats(list(group.get("fillProbabilityValues") or [])),
            "expectedSlippage": StudioSimulationAiEvaluationService._stats(list(group.get("expectedSlippageValues") or [])),
        }

    @staticmethod
    def _finalize_exit_group(group: Mapping[str, Any]) -> dict[str, Any]:
        action_counts = group.get("actionCounts")
        reason_counts = group.get("reasonCounts")
        return {
            **({"experimentId": group.get("experimentId")} if group.get("experimentId") is not None else {}),
            **({"ruleId": group.get("ruleId")} if group.get("ruleId") is not None else {}),
            "exitEvents": group.get("exitEvents", 0),
            "actionCounts": dict(action_counts) if isinstance(action_counts, Counter) else {},
            "topReasons": [
                {"reason": reason, "count": count}
                for reason, count in (reason_counts.most_common(8) if isinstance(reason_counts, Counter) else [])
            ],
            "holdingBars": StudioSimulationAiEvaluationService._stats(list(group.get("holdingBarsValues") or [])),
            "holdingSeconds": StudioSimulationAiEvaluationService._stats(list(group.get("holdingSecondsValues") or [])),
        }

    @staticmethod
    def _llm_variables(summary: Mapping[str, Any]) -> dict[str, Any]:
        attachment_name = "simulation_analysis.json"
        return {
            "files": [
                {
                    "name": attachment_name,
                    "mime_type": "application/json",
                    "content": json.dumps(summary, ensure_ascii=False, separators=(",", ":"), default=str),
                }
            ],
        }

    @staticmethod
    def _candidate_design_request(report: Any) -> dict[str, Any]:
        signal_metrics = dict((report.signal_diagnostics or {}).get("metrics") or {})
        comparisons = dict(report.signal_diagnostics or {}).get("candidateComparisons")
        comparable_count = 0
        if isinstance(comparisons, list):
            comparable_count = sum(1 for item in comparisons if isinstance(item, Mapping) and bool(item.get("comparable")))
        trend_flip = StudioSimulationAiEvaluationService._coerce_float(signal_metrics.get("trendFlipRate"))
        repeat_rate = StudioSimulationAiEvaluationService._coerce_float(signal_metrics.get("sameDirectionRepeatRate"))
        avg_signals = StudioSimulationAiEvaluationService._coerce_float(signal_metrics.get("avgSignalsPerDay"))
        target_signals = StudioSimulationAiEvaluationService._coerce_float(signal_metrics.get("targetSignalsPerDay"))
        unstable_direction = trend_flip is not None and trend_flip >= 0.95 and (repeat_rate is None or repeat_rate <= 0.05)
        still_overactive = avg_signals is not None and target_signals is not None and target_signals > 0 and avg_signals > target_signals * 1.25
        needed = bool(unstable_direction or (still_overactive and comparable_count > 0))
        return {
            "needed": needed,
            "reason": (
                "Direction alternation or repeated comparable sweeps indicate that structural signal logic should be tested next."
                if needed
                else "Existing deterministic evidence does not require LLM-designed structural candidates."
            ),
            "avoid": [
                "single-parameter HMA length sweeps",
                "single-parameter ADX threshold sweeps",
                "recommendations without concrete patch JSON",
            ],
            "preferredCandidateFamilies": [
                "trend persistence or confirmation state",
                "direction-change cooldown or finite-state signal gating",
                "range/chop filter before signal emission",
                "explicit higher-timeframe trend label validation",
                "Exit Engine trigger coverage and action distribution validation",
            ],
            "requiredPatchShape": {
                "id": "structural_candidate_id",
                "description": "human-readable candidate summary",
                "rationale": "why this candidate targets the observed deterministic issue",
                "nodeOverrides": {"node_id": {"param": "value"}},
                "runtimeSpecOverrides": {"riskSpec|orderSpec|eeSpec": {}},
                "validationFocus": ["metric names this candidate is intended to improve"],
            },
        }

    @staticmethod
    def _issue_classification(report: Any) -> dict[str, Any]:
        signal_metrics = dict((report.signal_diagnostics or {}).get("metrics") or {})
        risk = dict(report.risk_diagnostics or {})
        order = dict(report.order_diagnostics or {})
        trade_diagnostics = StudioSimulationAiEvaluationService._report_extra_dict(report, "tradeDiagnostics")
        trade_metrics = dict(trade_diagnostics.get("baseline") or {}) if isinstance(trade_diagnostics.get("baseline"), Mapping) else {}
        classifications: list[dict[str, Any]] = []
        if signal_metrics.get("excessSignalRatio") is not None:
            classifications.append(
                {
                    "issue": "signal frequency above configured/backtest reference",
                    "category": "strategy_parameter_quality",
                    "codeChangeRequired": False,
                    "strategyChangeRequired": True,
                    "conclusion": "Optimize workflow parameters only when the pacing reference is explicitly configured or derived from matching backtests.",
                }
            )
        if int(order.get("orderEvents") or 0) > 0:
            classifications.append(
                {
                    "issue": "order execution metrics available",
                    "category": "simulation_execution_metrics",
                    "codeChangeRequired": False,
                    "strategyChangeRequired": None,
                    "conclusion": "Use order event count, rejects, expected slippage, fill probability, and loss probability for execution-quality review; do not infer strategy PnL from these metrics.",
                }
            )
        if int(trade_metrics.get("closedTrades") or 0) > 0:
            classifications.append(
                {
                    "issue": "closed-trade simulation performance available",
                    "category": "simulation_trade_ledger",
                    "codeChangeRequired": False,
                    "strategyChangeRequired": "review",
                    "conclusion": "Use closedTrades, totalPnl, winRate, profitFactor, drawdown, and exitReasonCounts from the simulation trade ledger for PnL/performance review.",
                }
            )
        else:
            classifications.append(
                {
                    "issue": "closed-trade simulation performance unavailable",
                    "category": "simulation_trade_ledger",
                    "codeChangeRequired": False,
                    "strategyChangeRequired": None,
                    "conclusion": "Do not evaluate strategy PnL unless the report contains closed trades from the simulation trade ledger.",
                }
            )
        if int(risk.get("blocked") or 0) > 0 and int(risk.get("allowed") or 0) > 0:
            classifications.append(
                {
                    "issue": "risk policy blocks some but not all events",
                    "category": "strategy_risk_filter_behavior",
                    "codeChangeRequired": False,
                    "strategyChangeRequired": "review",
                    "conclusion": "Risk is acting as a downstream filter; this is not the previous all-blocking simulation bug.",
                }
            )
        return {"items": classifications}

    @staticmethod
    def _normalize_manual_evaluation(run_id: str, evaluation: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(evaluation)
        if not payload:
            raise ValueError("Manual evaluation must be a JSON object")
        recommendation = payload.get("recommendation") or payload.get("recommendedAction") or payload.get("paperTestRecommendation")
        if not isinstance(recommendation, str) or not recommendation.strip():
            raise ValueError("Manual evaluation requires a non-empty recommendation")
        summary = payload.get("summary")
        if summary is not None and (not isinstance(summary, str) or not summary.strip()):
            raise ValueError("Manual evaluation summary must be a non-empty string when provided")
        raw_confidence = payload.get("confidenceScore", payload.get("confidence"))
        if raw_confidence is not None:
            try:
                confidence = float(raw_confidence)
            except (TypeError, ValueError) as exc:
                raise ValueError("Manual evaluation confidenceScore must be a number between 0 and 1") from exc
            if confidence < 0 or confidence > 1:
                raise ValueError("Manual evaluation confidenceScore must be between 0 and 1")
            payload["confidenceScore"] = confidence
        for key in ("strengths", "weaknesses", "riskWarnings", "nextActions"):
            value = payload.get(key)
            if value is None:
                continue
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError(f"Manual evaluation {key} must be an array of strings")
        payload["runId"] = run_id
        payload["source"] = "manual"
        return payload
