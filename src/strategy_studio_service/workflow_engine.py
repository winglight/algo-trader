"""Compatibility exports for the canonical Strategy Studio workflow runtime.

The implementation lives in src.common.workflow_runtime.workflow_engine. Keep
this module thin so Strategy Studio does not grow a second runtime copy.
"""

from typing import Any

from src.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine as _CommonStrategyStudioWorkflowEngine,
    WorkflowExecutionContext,
    WorkflowExecutor,
    _adx_series,
    _atr_series,
    _bar_timestamp,
    _bars_are_current_for_realtime,
    _coded_signal_import,
    _extract_runtime_signal_rows,
    _extract_signal_rows,
    _hma_series,
    _infer_interval_seconds_from_timestamps,
    _percentile_linear,
    _rsi_series,
)
from src.strategy_studio_service.schemas import (
    StrategyStudioNodeDefinition,
    StrategyStudioWorkflowRunState,
    StrategyStudioWorkflowValidationIssue,
)
from src.strategy_studio_service.market_data_query_client import (
    StudioMarketDataQueryClient,
)


class StrategyStudioWorkflowEngine(_CommonStrategyStudioWorkflowEngine):
    """Strategy Studio schema adapter for the canonical common runtime."""

    def __init__(
        self,
        *,
        market_data_query_client: StudioMarketDataQueryClient | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._market_data_query_client = market_data_query_client

    def update_market_data_query_client(
        self,
        client: StudioMarketDataQueryClient | None,
    ) -> None:
        self._market_data_query_client = client

    async def _load_bars_from_api(
        self,
        *,
        symbol: str | None,
        timeframe: str,
        start: Any,
        end: Any,
        source: str | None = "cache",
    ) -> list[dict[str, Any]]:
        del source
        return await self._load_cloud_bars(symbol, timeframe, start, end)

    async def _load_bars_from_local_cache(
        self,
        *,
        symbol: str | None,
        timeframe: str,
        start: Any,
        end: Any,
        use_latest_cached_history: bool = False,
    ) -> list[dict[str, Any]]:
        del use_latest_cached_history
        return await self._load_cloud_bars(symbol, timeframe, start, end)

    async def _load_cloud_bars(
        self,
        symbol: str | None,
        timeframe: str,
        start: Any,
        end: Any,
    ) -> list[dict[str, Any]]:
        client = self._market_data_query_client
        if client is None or not symbol:
            return []
        return await client.fetch_bars(
            symbol,
            timeframe,
            start=start,
            end=end,
            adjustment_view="qfq_split",
            require_complete_coverage=True,
        )

    def validate(self, workflow: Any) -> list[StrategyStudioWorkflowValidationIssue]:
        if getattr(self, "_return_common_validation_issues", False):
            return super().validate(workflow)  # type: ignore[return-value]
        return [
            StrategyStudioWorkflowValidationIssue.model_validate(_model_payload(issue))
            for issue in super().validate(workflow)
        ]

    async def run(
        self,
        workflow: Any,
        *,
        inputs: Any | None = None,
        variables: Any | None = None,
        run_id: str | None = None,
    ) -> StrategyStudioWorkflowRunState:
        self._return_common_validation_issues = True
        try:
            run = await super().run(workflow, inputs=inputs, variables=variables, run_id=run_id)
        finally:
            self._return_common_validation_issues = False
        return StrategyStudioWorkflowRunState.model_validate(_model_payload(run))

    def list_node_definitions(self) -> list[StrategyStudioNodeDefinition]:
        return [
            StrategyStudioNodeDefinition.model_validate(_model_payload(definition))
            for definition in super().list_node_definitions()
        ]

    def get_node_definition(self, node_type: str) -> StrategyStudioNodeDefinition:
        return StrategyStudioNodeDefinition.model_validate(_model_payload(super().get_node_definition(node_type)))


def _model_payload(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(by_alias=True)
    return value

__all__ = [
    "StrategyStudioWorkflowEngine",
    "WorkflowExecutionContext",
    "WorkflowExecutor",
    "_adx_series",
    "_atr_series",
    "_bar_timestamp",
    "_bars_are_current_for_realtime",
    "_coded_signal_import",
    "_extract_runtime_signal_rows",
    "_extract_signal_rows",
    "_hma_series",
    "_infer_interval_seconds_from_timestamps",
    "_percentile_linear",
    "_rsi_series",
]
