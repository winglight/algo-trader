"""Input adapters for Strategy Studio Monte Carlo analyses."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from src.common.monte_carlo.schemas import MonteCarloInputSet, MonteCarloTrade

from .backtest_runner import StudioBacktestRunner
from .simulation_repository import StudioSimulationRepository


async def build_backtest_monte_carlo_input(
    *,
    runner: StudioBacktestRunner,
    run_id: str,
) -> MonteCarloInputSet:
    run = runner.get_run(run_id)
    if run.status not in {"completed", "passed"}:
        raise ValueError("Monte Carlo analysis requires a completed backtest run")
    report = await runner.get_report_summary_async(run_id)
    curves = await runner.get_curves_async(run_id)
    trades = await runner.get_trades_async(run_id)
    execution = report.execution
    request = report.request if isinstance(report.request, Mapping) else {}
    execution_request = request.get("execution") if isinstance(request.get("execution"), Mapping) else {}
    slippage = execution_request.get("slippageModel") if isinstance(execution_request.get("slippageModel"), Mapping) else {}
    tick_size = _float(slippage.get("tickSize"), 0.25)
    point_value = _float(execution.get("pointValue") or execution_request.get("pointValue"), 1.0)
    tick_value = _float(execution.get("tickValue"), tick_size * point_value)
    return MonteCarloInputSet(
        sourceType="backtest",
        sourceRunId=run_id,
        workflowId=run.workflow_id,
        workflowVersion=run.workflow_version,
        initialCash=_float(execution.get("initialCash"), 100000.0),
        endingEquity=_float(execution.get("endingEquity"), 0.0),
        currentQuantity=_float(execution_request.get("defaultQuantity"), 1.0),
        commission=_float(execution.get("commission"), 0.0),
        tickValue=tick_value if tick_value > 0 else 1.0,
        trades=[
            MonteCarloTrade(
                tradeId=trade.trade_id,
                symbol=trade.symbol,
                side=trade.side,
                quantity=trade.quantity,
                entryTime=trade.entry_time,
                exitTime=trade.exit_time,
                pnl=trade.pnl,
                mae=trade.mae,
                mfe=trade.mfe,
            )
            for trade in trades
        ],
        dailyPnl=list(curves.get("dailyPnl") or []),
        equityCurve=list(curves.get("equity") or []),
        metadata={
            "strategyName": run.strategy_name,
            "symbols": run.symbols,
            "timeframe": run.timeframe,
            "startTime": run.start_time,
            "endTime": run.end_time,
        },
    )


async def build_backtest_batch_monte_carlo_input(
    *,
    runner: StudioBacktestRunner,
    batch_id: str,
) -> MonteCarloInputSet:
    runs = [item for item in runner.list_runs() if item.batch_id == batch_id]
    if not runs:
        raise KeyError(batch_id)
    completed = [item for item in runs if item.status in {"completed", "passed"}]
    if len(completed) < 2:
        raise ValueError("Batch Monte Carlo overfit analysis requires at least two completed backtest runs")
    batch_runs: list[dict[str, Any]] = []
    workflow_id: str | None = None
    workflow_version: int | None = None
    for run in completed:
        report = await runner.get_report_summary_async(run.run_id)
        workflow = report.workflow if isinstance(report.workflow, Mapping) else {}
        window = report.window if isinstance(report.window, Mapping) else {}
        execution = report.execution if isinstance(report.execution, Mapping) else {}
        trades = report.trades if isinstance(report.trades, Mapping) else {}
        request = report.request if isinstance(report.request, Mapping) else {}
        parameters = request.get("parameters") if isinstance(request.get("parameters"), Mapping) else {}
        workflow_id = workflow_id or str(workflow.get("workflowId") or run.workflow_id or "")
        workflow_version = workflow_version or run.workflow_version
        batch_runs.append(
            {
                "runId": run.run_id,
                "batchId": batch_id,
                "workflowId": workflow.get("workflowId") or run.workflow_id,
                "workflowVersion": workflow.get("workflowVersion") or run.workflow_version,
                "strategyName": workflow.get("name") or run.strategy_name,
                "symbols": report.universe.get("symbols") if isinstance(report.universe, Mapping) else run.symbols,
                "timeframe": report.universe.get("timeframe") if isinstance(report.universe, Mapping) else run.timeframe,
                "window": {
                    "startTime": window.get("startTime"),
                    "endTime": window.get("endTime"),
                },
                "exitEngine": report.exit_engine,
                "parameters": parameters,
                "metrics": {
                    "totalPnl": _float(execution.get("totalPnl"), 0.0),
                    "totalReturn": _float(execution.get("totalReturn"), 0.0),
                    "annualizedReturn": _float(execution.get("annualizedReturn"), 0.0),
                    "maxDrawdownPct": _float(execution.get("maxDrawdownPct"), 0.0),
                    "sharpeRatio": _float(execution.get("sharpeRatio"), 0.0),
                    "calmarRatio": _float(execution.get("calmarRatio"), 0.0),
                    "profitFactor": _float(trades.get("profitFactor"), 0.0),
                    "tradeCount": int(_float(trades.get("total"), 0.0)),
                    "expectancyPerTrade": _float(trades.get("expectancyPerTrade"), 0.0),
                },
            }
        )
    return MonteCarloInputSet(
        sourceType="backtest_batch",
        sourceRunId=batch_id,
        workflowId=workflow_id,
        workflowVersion=workflow_version,
        batchRuns=batch_runs,
        metadata={
            "batchId": batch_id,
            "totalRuns": len(runs),
            "completedRuns": len(completed),
            "excludedRuns": len(runs) - len(completed),
        },
    )


async def build_studio_simulation_monte_carlo_input(
    *,
    repository: StudioSimulationRepository,
    run_id: str,
) -> MonteCarloInputSet:
    run = await repository.get_run(run_id)
    if run is None:
        raise KeyError(run_id)
    if run.status != "completed":
        raise ValueError("Monte Carlo analysis requires a completed simulation run")
    request = await repository.get_request(run_id)
    if request is None:
        raise ValueError("Simulation request is not available")
    report = await repository.get_report(run_id)
    if report is None:
        raise ValueError("Simulation report is not available")
    signal_events = await repository.get_signal_events(run_id, limit=5000)
    risk_events = await repository.get_risk_events(run_id, limit=5000)
    exit_events = await repository.get_exit_events(run_id, limit=5000)
    order_events = await repository.get_order_events(run_id, limit=5000)
    order_payloads = [
        item.get("payload")
        for item in order_events
        if isinstance(item.get("payload"), Mapping)
    ]
    return MonteCarloInputSet(
        sourceType="studio_simulation",
        sourceRunId=run_id,
        workflowId=run.workflow_id,
        workflowVersion=run.workflow_version,
        initialCash=_float(request.execution.initial_cash, 100000.0),
        currentQuantity=_float(request.execution.default_quantity, 1.0),
        commission=0.0,
        signalEvents=signal_events,
        riskEvents=risk_events,
        exitEvents=exit_events,
        orderEvents=order_events,
        simulationReport=report.model_dump(mode="json", by_alias=True),
        metadata={
            "strategyName": run.strategy_name,
            "symbols": run.symbols,
            "timeframe": run.timeframe,
            "timeframes": run.timeframes,
            "startTime": run.start_time,
            "endTime": run.end_time,
            "templateId": run.template_id,
            "commissionModel": request.execution.commission_model,
            "fillModel": request.execution.fill_model,
            "slippageTicks": request.execution.slippage_ticks,
            "orderRunnerExitProtection": _order_runner_trade_summary(order_payloads),
        },
    )


def _order_runner_trade_summary(trades: Iterable[Any]) -> dict[str, Any]:
    plans: list[Mapping[str, Any]] = []
    for trade in trades:
        plan = getattr(trade, "orderRunnerPlan", None)
        if isinstance(plan, Mapping):
            plans.append(plan)
    if not plans:
        return {"planned": 0, "filled": 0, "fallbackUsed": 0, "avgAttempts": 0.0, "avgRealizedSlippageTicks": 0.0}
    filled = [item for item in plans if bool(item.get("filled", True))]
    attempts = [_float(item.get("attempts") or item.get("attempt"), 0.0) for item in plans]
    slippage = [
        _float(item.get("realizedSlippageTicks"), 0.0)
        for item in filled
        if item.get("realizedSlippageTicks") is not None
    ]
    return {
        "planned": len(plans),
        "filled": len(filled),
        "fallbackUsed": sum(1 for item in plans if bool(item.get("fallbackUsed"))),
        "avgAttempts": sum(attempts) / len(attempts) if attempts else 0.0,
        "avgRealizedSlippageTicks": sum(slippage) / len(slippage) if slippage else 0.0,
    }


def _float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed == parsed else default
