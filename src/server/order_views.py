"""Read projections for visible order lists; execution and storage are unchanged."""
from typing import Any, Mapping

ORDER_LIST_FIELDS = frozenset({
    'id', 'order_id', 'adapter_id', 'adapter_order_id', 'adapter_order_ref', 'client_order_id',
    'symbol', 'side', 'status', 'quantity', 'filled_quantity', 'remaining_quantity',
    'order_type', 'type', 'price', 'limit_price', 'stop_price', 'avg_fill_price', 'fill_price',
    'commission', 'commission_source', 'pnl', 'pnl_estimated', 'pnl_source', 'pnl_quality',
    'realized_pnl', 'unrealized_pnl', 'broker_reported_pnl', 'created_at', 'updated_at', 'executed_at',
    'position_opened_at', 'sec_type', 'exchange', 'source', 'order_source', 'strategy', 'strategy_name',
    'parent_order_id', 'rule_id', 'deployment_id', 'package_id', 'package_version_id', 'position_group_id',
    'position_effect', 'execution_kind', 'exit_reason_semantic', 'rejection_reason',
})

def order_list_view(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key in ORDER_LIST_FIELDS and value is not None}
