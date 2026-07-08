from src.strategy_studio_service.schemas import StrategyStudioWorkflowDefinition
from src.strategy_studio_service.service import StrategyStudioService


def _multi_timeframe_workflow(primary_timeframe: str = "5m") -> StrategyStudioWorkflowDefinition:
    return StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "wf-multi-timeframe",
            "name": "Multi Timeframe",
            "executionProfile": {
                "symbol": "MNQ",
                "timeframe": primary_timeframe,
            },
            "universeSpec": {"symbols": ["MNQ"], "primaryTimeframe": primary_timeframe},
            "dataSubscriptionSpec": {
                "subscriptions": [
                    {
                        "subscriptionId": "mnq_5m_bars",
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "5m",
                    },
                    {
                        "subscriptionId": "mnq_1h_bars",
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "1h",
                    },
                    {
                        "subscriptionId": "mnq_1d_bars",
                        "symbol": "MNQ",
                        "stream": "bars",
                        "timeframe": "1d",
                    },
                ]
            },
            "nodes": [
                {
                    "nodeId": "mnq_5m_bars",
                    "type": "source.market_bars",
                    "title": "MNQ 5m",
                    "config": {"symbol": "MNQ", "timeframe": "5m"},
                },
                {
                    "nodeId": "mnq_1h_bars",
                    "type": "source.market_bars",
                    "title": "MNQ 1h",
                    "config": {"symbol": "MNQ", "timeframe": "1h"},
                },
                {
                    "nodeId": "mnq_1d_bars",
                    "type": "source.market_bars",
                    "title": "MNQ 1d",
                    "config": {"symbol": "MNQ", "timeframe": "1d"},
                },
            ],
        }
    )


def test_multi_timeframe_market_bars_are_valid_when_primary_matches_smallest() -> None:
    workflow = _multi_timeframe_workflow()

    issues = StrategyStudioService._workflow_timeframe_consistency_issues(workflow)
    normalized = StrategyStudioService._normalize_workflow_definition(workflow)

    assert issues == []
    assert normalized.execution_profile.timeframe == "5m"
    assert normalized.universe_spec.primary_timeframe == "5m"
    assert [node.config["timeframe"] for node in normalized.nodes] == ["5m", "1h", "1d"]
    assert [item.timeframe for item in normalized.data_subscription_spec.subscriptions] == ["5m", "1h", "1d"]


def test_multi_timeframe_market_bars_require_primary_to_match_smallest() -> None:
    workflow = _multi_timeframe_workflow(primary_timeframe="1h")

    issues = StrategyStudioService._workflow_timeframe_consistency_issues(workflow)

    assert len(issues) == 1
    assert issues[0].severity == "error"
    assert "smallest market bars timeframe 5m" in issues[0].message
    assert "executionProfile.timeframe=1h" in issues[0].message
