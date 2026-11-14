"""Classify delivery evidence; never authorize an unknown external resend."""

from collections.abc import Mapping


async def classify_generated_signal(
    repository, orders_client, *, signal_id, intent_id, receipts=None
):
    async def event(name, kind="order_intent", key=None):
        return await repository.runtime_event_exists(
            trace_type=kind, trace_id=key or intent_id, event_name=name
        )

    if await event("signal.effects_applied", "signal", signal_id):
        return "terminal"
    if not await event("signal.generated", "signal", signal_id):
        return "new"
    if await event("order.submit_blocked") or await event("order.submit_skipped"):
        return "terminal"
    attempted = await event("order.intent.submitted")
    failed = await event("order.submit_failed")
    if attempted or failed:
        if orders_client is None:
            return "unknown"
        try:
            response = await orders_client.list_orders(
                {
                    "command_id": intent_id,
                    "page": 1,
                    "page_size": 2,
                    "include_deleted": True,
                    "include_child_orders": True,
                }
            )
            items = (
                response.get("items")
                if isinstance(response, Mapping)
                else response.items
            )
            matches = []
            for row in items:
                command_id = (
                    (row.get("command_id") or row.get("commandId"))
                    if isinstance(row, Mapping)
                    else row.command_id
                )
                if command_id == intent_id:
                    matches.append(row)
            if len(matches) == 1:
                if receipts is not None:
                    receipts["order"] = matches[0]
                return "recorded"
            return "unknown"
        except Exception:
            return "unknown"
    return "retry_before_submit"


async def reconcile_recorded_signal(
    service,
    receipt,
    *,
    deployment,
    group,
    signal,
    intent_id,
    signal_id,
    signal_node_id,
    side,
    cooldown_seconds,
):
    """Apply existing local projection code, never submit an order.

    A bare command-id hit is insufficient. Missing receipt evidence stays pending.
    Existing per-order cumulative-fill bookkeeping prevents repeated quantity changes.
    """
    from datetime import datetime

    row = (
        dict(receipt)
        if isinstance(receipt, Mapping)
        else receipt.model_dump(mode="json")
    )
    order_id = row.get("id")
    filled = row.get("filled_quantity")
    stamp = row.get("created_at")
    if (
        type(order_id) is not int
        or order_id <= 0
        or not row.get("status")
        or row.get("symbol") != signal.get("symbol")
        or filled is None
        or (row.get("command_id") or row.get("commandId") or row.get("intent_id"))
        != intent_id
    ):
        return None
    try:
        import math

        filled = float(filled)
        if not math.isfinite(filled) or filled < 0:
            return None
        created = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if created.tzinfo is None:
            return None
    except (TypeError, ValueError):
        return None
    groups = await service.repository.list_position_groups(
        deployment_id=int(deployment["deployment_id"]), limit=200
    )
    target_group_id = group.get("position_group_id")
    group = next(
        (g for g in groups if g.get("position_group_id") == target_group_id), None
    )
    if group is None:
        return None
    kind = str(signal.get("intentType") or "ENTRY").strip().upper()
    payload = {
        "orderId": order_id,
        "filledQuantity": filled,
        "status": row["status"],
        "intentType": kind,
        "positionEffect": str(
            signal.get("positionEffect") or ("CLOSE" if kind == "EXIT" else "OPEN")
        )
        .strip()
        .upper(),
        "side": side,
        "routeKey": signal.get("routeKey"),
        "routeEpisodeId": signal.get("routeEpisodeId"),
        "producerNodeId": signal.get("producerNodeId"),
        "realizedPnl": row.get("realized_pnl"),
        "unrealizedPnl": row.get("unrealized_pnl"),
    }
    group = await service._reconcile_position_group_order_fill(group, payload)
    metadata = dict(group.get("metadata") or {})
    metadata["lastIntentId"] = intent_id
    metadata["signalNodeId"] = signal_node_id
    if kind != "EXIT":
        if filled > 1e-9:
            metadata.update(
                entrySide="long" if side == "BUY" else "short",
                ownerRouteKey=signal.get("routeKey"),
                entryRouteEpisodeId=signal.get("routeEpisodeId"),
                entryProducerNodeId=signal.get("producerNodeId"),
                pendingOwnerRouteKey=None,
                pendingRouteEpisodeId=None,
                pendingProducerNodeId=None,
            )
        elif str(row["status"]).lower() not in {
            "rejected",
            "cancelled",
            "apicancelled",
            "inactive",
        }:
            metadata.update(
                pendingOwnerRouteKey=signal.get("routeKey"),
                pendingRouteEpisodeId=signal.get("routeEpisodeId"),
                pendingProducerNodeId=signal.get("producerNodeId"),
            )
    await service.repository.update_position_group_snapshot(
        int(group["position_group_id"]),
        status=group.get("status") or "pending",
        net_quantity=group.get("net_quantity") or 0,
        realized_pnl=group.get("realized_pnl") or 0,
        unrealized_pnl=group.get("unrealized_pnl") or 0,
        entry_order_id=group.get("entry_order_id") if kind == "EXIT" else order_id,
        exit_order_id=order_id if kind == "EXIT" else group.get("exit_order_id"),
        metadata=metadata,
    )
    if kind != "EXIT":
        previous_cooldown = (
            (deployment.get("runtime_state") or {}).get("entryCooldowns") or {}
        ).get(signal["symbol"]) or {}
        previous_started = None
        try:
            previous_started = datetime.fromisoformat(
                str(previous_cooldown.get("startedAt")).replace("Z", "+00:00")
            )
            if previous_started.tzinfo is None:
                previous_started = None
        except (ValueError, TypeError):
            pass
        # Normal success may already have persisted its cooldown before crashing.
        # Never rewind that effect or a later entry's guard during reconciliation.
        if previous_started is None or previous_started < created:
            deployment = await service._record_entry_cooldown_state(
                deployment,
                symbol=signal["symbol"],
                started_at=created,
                cooldown_seconds=cooldown_seconds,
            )
    await service.repository.record_event(
        package_id=int(deployment["package_id"]),
        version_id=int(deployment["version_id"]),
        deployment_id=int(deployment["deployment_id"]),
        run_id=deployment.get("run_id"),
        event_scope="runtime",
        event_type="signal",
        event_name="signal.effects_applied",
        trace_type="signal",
        trace_id=signal_id,
        node_id=signal_node_id,
        severity="info",
        payload={"intentId": intent_id, "orderId": order_id},
    )
    return deployment
