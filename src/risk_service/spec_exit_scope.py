"""Verified expected scope on the existing redacted Orders detail API."""
from __future__ import annotations

import json
from typing import Any, Mapping


def expected_scope(record: Any, position: Any, *, opened_at: Any = None,
                   adapter_id: str | None = None) -> dict[str, Any]:
    value = {"expected_account": position.account,
             "expected_contract_id": position.contract_id,
             "expected_local_symbol": position.local_symbol,
             "expected_deployment_id": record.metadata.get("deploymentId"),
             "expected_workflow_id": record.workflow_id,
             "expected_spec_hash": record.spec_hash}
    if record.metadata.get('kind') in {'copilot_order_protection','screener_binding'}:
        value.pop('expected_deployment_id')
        value['expected_metrics_owner_id'] = record.metadata['metricsOwnerId']
    if opened_at is not None:
        value["expected_opened_at"] = opened_at.isoformat()
    if adapter_id:
        value["expected_adapter_id"] = adapter_id
    return {key: item for key, item in value.items() if item is not None}


async def verified_detail(service: Any, record: Any, position: Any, item: Mapping[str, Any],
                          *, opened_at: Any = None) -> Mapping[str, Any] | None:
    getter = getattr(service._orders_client, "get_order_for_spec_exit", None)
    order_id = service._to_int(item.get("id"))
    if getter is None or order_id is None:
        raise RuntimeError("strategy_signal_attribution_read_unavailable")
    scope = expected_scope(record, position, opened_at=opened_at, adapter_id=getattr(position, "adapter_id", None))
    try:
        detail = await getter(order_id, scope)
    except Exception as exc:
        if getattr(exc, "status_code", None) == 404:
            return None
        raise RuntimeError("strategy_signal_attribution_read_unavailable") from exc
    if not isinstance(detail, Mapping) or detail.get("scopeVerified") != "spec-exit.v1":
        raise RuntimeError("strategy_signal_attribution_read_unavailable")
    # No account is exposed by Orders. The explicit server verification proves
    # the caller's already-known Account scope before Risk can cancel anything.
    result = dict(detail)
    result["account"] = position.account
    result["contract_id"] = position.contract_id
    return result


async def scoped_orders(service: Any, record: Any, position: Any,
                        *, opened_at: Any = None) -> list[Mapping[str, Any]]:
    client = service._orders_client
    if client is None:
        raise RuntimeError("strategy_signal_attribution_read_unavailable")
    page = 1
    seen = set()
    result = []
    while True:
        payload = await client.list_orders({"symbol": position.symbol, "page": page,
                                           "page_size": 100, "include_deleted": False})
        items = payload.get("items") if isinstance(payload, Mapping) else None
        if not isinstance(items, list):
            raise RuntimeError("strategy_signal_attribution_read_unavailable")
        signature = json.dumps(items, sort_keys=True, default=str)
        if items and signature in seen:
            raise RuntimeError("strategy_signal_attribution_read_unavailable")
        seen.add(signature)
        for item in items:
            if not isinstance(item, Mapping):
                continue
            filled = service._to_float(item.get("filled_quantity"))
            if filled is None or filled <= 0:
                continue
            detail = await verified_detail(service, record, position, item, opened_at=opened_at)
            if detail is not None:
                result.append(detail)
        if len(items) < 100:
            return result
        page += 1
