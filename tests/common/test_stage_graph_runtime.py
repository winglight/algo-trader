import pytest

from ati_shared_sdk.common.schemas.strategy_spec import StageGraphNodeSpec, StageGraphSpec
from ati_shared_sdk.common.stage_graph_runtime import StageGraphExecutionContext, StageGraphRuntime


def test_stage_graph_warmup_filters_node_contract_live_output_types() -> None:
    runtime = StageGraphRuntime(
        StageGraphSpec(
            nodes=[
                StageGraphNodeSpec(
                    nodeId="features",
                    type="feature.indicator_pack",
                    title="Features",
                    outputObjectType="feature_set",
                ),
                StageGraphNodeSpec(
                    nodeId="signals",
                    type="execution.trade_signal_batch",
                    title="Signals",
                    outputObjectType="trade_signal_batch",
                ),
                StageGraphNodeSpec(
                    nodeId="exit",
                    type="exit.ee_rule",
                    title="Exit",
                    outputObjectType="exit_decision",
                ),
            ],
            outputNodeId="signals",
        )
    )

    warmup_plans = runtime.iter_dispatchable_nodes(StageGraphExecutionContext(mode="warmup"))

    assert [item.node_id for item in warmup_plans] == ["features"]


def test_stage_graph_rejects_unregistered_node_types() -> None:
    runtime = StageGraphRuntime(
        StageGraphSpec(
            nodes=[
                StageGraphNodeSpec(
                    nodeId="custom",
                    type="runner.only.magic_node",
                    title="Runner Only",
                    outputObjectType="trade_signal",
                )
            ],
            outputNodeId="custom",
        )
    )

    assert runtime.validate() == ["unsupported node type: custom (runner.only.magic_node)"]
    with pytest.raises(ValueError, match="unsupported node type"):
        runtime.iter_dispatchable_nodes(StageGraphExecutionContext(mode="realtime"))


def test_stage_graph_rejects_unknown_output_node_id() -> None:
    runtime = StageGraphRuntime(
        StageGraphSpec(
            nodes=[
                StageGraphNodeSpec(
                    nodeId="features",
                    type="feature.indicator_pack",
                    title="Features",
                    outputObjectType="feature_set",
                )
            ],
            outputNodeId="missing",
        )
    )

    assert runtime.validate() == ["outputNodeId references unknown node: missing"]
