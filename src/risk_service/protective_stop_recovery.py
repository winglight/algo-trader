"""Serialize the handoff from an existing broker stop to a triggered exit."""

import asyncio


def stop_lock(service, key):
    if not hasattr(service, "_protective_stop_locks"):
        service._protective_stop_locks = {}
    return service._protective_stop_locks.setdefault(key, asyncio.Lock())
