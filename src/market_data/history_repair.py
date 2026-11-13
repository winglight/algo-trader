"""Bounded, broker-sourced cache repair, independent of live subscriptions."""

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta

from .history_cache import _parse_timestamp, _timeframe_interval, normalize_timeframe

LOGGER = logging.getLogger(__name__)


async def schedule_history_repair(manager, *, symbol, timeframes, start, end):
    symbol = symbol.strip().upper()
    timeframes = {normalize_timeframe(tf) for tf in timeframes}
    if (
        not symbol
        or not timeframes
        or None in timeframes
        or len(timeframes) > 6
        or start.tzinfo is None
        or end.tzinfo is None
        or end <= start
        or end > datetime.now(UTC)
        or end - start > timedelta(hours=1)
        or any(_timeframe_interval(tf) >= timedelta(days=1) for tf in timeframes)
    ):
        raise ValueError(
            "Repair requires a closed, timezone-aware intraday range of at most one hour."
        )
    timeframes = sorted(timeframes)
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    client = await manager._redis_client()
    if client is None or manager._fetcher is None:
        raise RuntimeError("Historical repair provider unavailable")
    identity = json.dumps([symbol, timeframes, start.isoformat(), end.isoformat()])
    digest = hashlib.sha256(identity.encode()).hexdigest()
    claim = "market:history_cache:repair:claim:" + digest
    receipt = "market:history_cache:repair:receipt:" + digest
    # Redis NX persists the retry budget across consumers and service restarts.
    if not await client.set(claim, "pending", nx=True, ex=90):
        return {"status": "cooldown", "repairId": digest}
    lock = getattr(manager, "_repair_lock", None)
    if lock is None:
        manager._repair_lock = lock = asyncio.Lock()

    async def repair():
        result = {
            "repairId": digest,
            "symbol": symbol,
            "timeframes": timeframes,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "source": "broker_direct",
        }
        try:
            async with asyncio.timeout(45), lock:
                packets = {}
                for tf in timeframes:
                    # Do not consult the Redis cache being repaired, aggregate
                    # replacement bars, or accept a degraded provider response.
                    rows = await manager._fetcher(
                        symbol,
                        timeframe=tf,
                        start=start,
                        end=end,
                        use_rth=False,
                        require_complete=True,
                    )
                    interval = _timeframe_interval(tf)
                    packets[tf] = [
                        dict(row)
                        for row in rows
                        if (stamp := _parse_timestamp(row.get("timestamp") or row.get("time")))
                        is not None
                        and start <= stamp
                        and stamp + interval <= end
                    ]
                    if not packets[tf]:
                        raise RuntimeError("Historical provider returned no closed bars for " + tf)
                # Fetch all counterpart packets successfully before changing any
                # cache. The native workflow still enforces exact coverage and
                # its saved volume tolerance after these committed revisions.
                async with manager._write_lock:
                    for tf, rows in packets.items():
                        await manager._write_bars_locked(
                            client, symbol=symbol, timeframe=tf, incoming=rows
                        )
                result.update(
                    status="committed",
                    rowCounts={tf: len(rows) for tf, rows in packets.items()},
                    packetHashes={
                        tf: hashlib.sha256(
                            json.dumps(rows, sort_keys=True, default=str).encode()
                        ).hexdigest()
                        for tf, rows in packets.items()
                    },
                )
        except asyncio.CancelledError:
            result.update(status="interrupted")
            raise
        except Exception as exc:
            result.update(status="failed", error=str(exc))
            LOGGER.warning(
                "Bounded history repair failed: %s",
                exc,
                extra={"repair_id": digest, "symbol": symbol},
            )
        finally:
            result["completedAt"] = datetime.now(UTC).isoformat()
            await client.set(receipt, json.dumps(result), ex=3600)
            await client.expire(claim, 60)
            if manager.signals is not None:
                manager.signals.notify("market.history.repair", digest)

    task = asyncio.create_task(repair(), name="history-repair-" + digest[:12])
    manager._tasks.add(task)
    task.add_done_callback(manager._tasks.discard)
    return {"status": "queued", "repairId": digest}
