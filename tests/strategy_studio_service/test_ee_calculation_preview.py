from __future__ import annotations

import inspect
from typing import get_type_hints

from src.strategy_studio_service import api
from src.strategy_studio_service.schemas import StrategyStudioEECalculationPreviewRequest, default_workflow_definitions
from src.strategy_studio_service.service import StrategyStudioService


def test_preview_routes_use_their_matching_request_models() -> None:
    assert get_type_hints(api.preview_effective_runtime)["payload"] is api.StrategyStudioEffectiveRuntimePreviewRequest
    assert get_type_hints(api.preview_ee_calculations)["payload"] is api.StrategyStudioEECalculationPreviewRequest


def test_ee_calculation_preview_uses_only_ee_distance_units() -> None:
    service = StrategyStudioService(
        signal_channel="strategy_studio.trade_signals",
        stage_job_channel="strategy_studio.job",
        market_data_service_url=None,
    )
    workflow = default_workflow_definitions()[0]
    workflow.execution_profile.symbol = "MNQ"
    workflow.execution_profile.timeframe = "5m"
    workflow.runtime_specs.ee_spec = service._build_intraday_trend_atr_exit_engine_spec(
        workflow_id=workflow.workflow_id,
        strategy_id=workflow.workflow_id,
        symbols=["MNQ"],
        timeframe="5m",
    )
    service._find_workflow = lambda _workflow_id: (None, workflow)  # type: ignore[method-assign]

    preview = service.preview_ee_calculations(
        StrategyStudioEECalculationPreviewRequest(
            workflowId=workflow.workflow_id,
            eeSpec=workflow.runtime_specs.ee_spec,
        )
    )

    assert preview.available is True
    assert preview.runtime["symbol"] == "MNQ"
    assert preview.hard_stop is not None
    assert preview.take_profit_rr is not None
    assert preview.trailing_atr is not None
    assert preview.hard_stop["distance"]["atrMultiple"] == 2.0
    assert preview.take_profit_rr["distance"]["atrMultiple"] == 4.0
    assert preview.trailing_atr["activationFromEntry"]["distance"]["atrMultiple"] == 3.0
    assert preview.trailing_atr["fromLatestPrice"]["trailingTakeProfitDistance"]["atrMultiple"] == 2.0
