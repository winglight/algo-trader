"""Reconcile protective orders before modification and bound failed retries."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass
class StopRecovery:
    episode: tuple
    checked_at: datetime | None = None
    retry_after: datetime | None = None
    failures: int = 0
    command_id: str | None = None


def stop_lock(service, key):
    if not hasattr(service, '_protective_stop_locks'):
        service._protective_stop_locks = {}
    return service._protective_stop_locks.setdefault(key, asyncio.Lock())


def recovery_state(service, key, context):
    if not hasattr(service, '_protective_stop_recovery'):
        service._protective_stop_recovery = {}
    episode = (context.position_opened_at, context.contract_id, context.local_symbol,
               context.quantity > 0)
    state = service._protective_stop_recovery.get(key)
    if state is None or state.episode != episode:
        state = service._protective_stop_recovery[key] = StopRecovery(episode)
    return state


def defer_stop(state, now):
    state.failures += 1
    state.retry_after = max(now, datetime.now(timezone.utc)) + timedelta(
        seconds=min(30 * 2 ** min(state.failures - 1, 4), 300))


def retire_stop(service, key, state, now, order):
    tracked = service._protective_stops.pop(key, None)
    defer_stop(state, now)
    service._append_exit_log(
        symbol=order.get('symbol') or (tracked.symbol if tracked else None),
        event='exit.protection.terminal',
        level='ERROR' if order.get('status') in {'Rejected', 'Inactive'} else 'INFO',
        details={'order_id': order.get('id'), 'status': order.get('status'),
                 'reason': order.get('rejection_reason'),
                 'retry_after': state.retry_after.isoformat()},
    )


async def reconcile_stop(service, record, context, key, state, now, *, force=False):
    tracked = service._protective_stops.get(key)
    if tracked is None:
        return True
    if not force and state.checked_at is not None and (now - state.checked_at).total_seconds() < 5:
        return tracked.order_id is not None
    client = service._orders_client
    getter = getattr(client, 'get_order', None)
    if not callable(getter):
        # Older in-process clients do not expose the detail contract.
        # They retain their original tracking; never infer a missing order.
        return tracked.order_id is not None
    state.checked_at = now
    try:
        order_id = tracked.order_id
        if order_id is None:
            if not state.command_id:
                return False
            payload = await client.list_orders({'command_id': state.command_id,
                'page': 1, 'page_size': 2, 'include_deleted': True})
            items = payload.get('items') if isinstance(payload, dict) else None
            if not isinstance(items, list) or len(items) != 1:
                defer_stop(state, now)
                return False
            order_id = service._to_int(items[0].get('id'))
        order = await getter(order_id)
        if not isinstance(order, dict) or service._to_int(order.get('id')) != order_id:
            defer_stop(state, now)
            return False
    except Exception:
        defer_stop(state, now)
        service._append_exit_log(symbol=context.symbol, event='exit.protection.read_unavailable',
            level='WARN', details={'order_id': tracked.order_id,
                                  'retry_after': state.retry_after.isoformat()})
        return False
    if str(order.get('status')) in {'Filled', 'Cancelled', 'ApiCancelled', 'Inactive', 'Rejected'}:
        retire_stop(service, key, state, now, order)
        return False
    if str(order.get('status')) not in {'Submitted', 'PreSubmitted', 'PendingSubmit'}:
        defer_stop(state, now)
        return False
    if service._to_float(order.get('filled_quantity')) not in (None, 0):
        # A partial fill changes the remaining position; wait for Account and
        # the ordinary exit evaluator instead of modifying the original size.
        defer_stop(state, now)
        return False
    tracked.order_id = service._to_int(order.get('id')) or tracked.order_id
    state.retry_after = None
    state.failures = 0
    return tracked.order_id is not None
