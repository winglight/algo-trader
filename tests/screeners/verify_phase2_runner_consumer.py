"""Phase 2 live probe using only Broker Runner REST and Redis pub/sub."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections import defaultdict
from typing import Any, Awaitable, Callable

import httpx
from redis.asyncio import Redis


def _has_numeric_price(payload: Any) -> bool:
    return isinstance(payload, dict) and any(
        payload.get(field) is not None for field in ("bid", "ask", "last", "close")
    )


async def _read_data_events(
    redis: Redis,
    handles: dict[str, dict[str, Any]],
    *,
    required: dict[str, int],
    timeout_seconds: float,
    activate: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    channel_to_kind = {str(handle["channel"]): kind for kind, handle in handles.items()}
    pubsub = redis.pubsub()
    events: dict[str, list[dict[str, Any]]] = defaultdict(list)
    await pubsub.subscribe(*channel_to_kind)
    try:
        if activate is not None:
            await activate()
        async with asyncio.timeout(timeout_seconds):
            while any(len(events[kind]) < count for kind, count in required.items()):
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if not message:
                    continue
                raw_channel = message.get("channel")
                channel = (
                    raw_channel.decode("utf-8")
                    if isinstance(raw_channel, bytes)
                    else str(raw_channel)
                )
                raw_data = message.get("data")
                if isinstance(raw_data, bytes):
                    raw_data = raw_data.decode("utf-8")
                envelope = json.loads(str(raw_data))
                kind = channel_to_kind[channel]
                if envelope.get("event_kind") == "status":
                    status_payload = envelope.get("payload") or {}
                    if status_payload.get("status") == "ERROR":
                        error = status_payload.get("error") or {}
                        raise RuntimeError(
                            f"{kind} failed: {error.get('code') or 'broker_stream_error'}"
                        )
                    continue
                if envelope.get("event_kind", "data") == "data":
                    if kind == "realtime_price" and not _has_numeric_price(
                        envelope.get("payload")
                    ):
                        continue
                    events[kind].append(envelope)
    finally:
        await pubsub.aclose()
    return dict(events)


async def run_probe(
    *,
    runner_url: str,
    redis_url: str,
    timeout_seconds: float = 45.0,
    include_realtime_price: bool = True,
) -> dict[str, Any]:
    owner_id = "phase2-independent-consumer"
    redis = Redis.from_url(redis_url, decode_responses=False)
    handles: dict[str, dict[str, Any]] = {}
    async with httpx.AsyncClient(base_url=runner_url, timeout=20.0) as client:
        scanner_response = await client.post(
            "/broker/streams/scanner",
            json={
                "owner_id": owner_id,
                "heartbeat_timeout_seconds": max(timeout_seconds + 15.0, 60.0),
                "request": {
                    "source_key": "TOP_PERC_GAIN",
                    "instrument": "STK",
                    "location_code": "STK.US.MAJOR",
                    "max_rows": 50,
                    "parameters": {"priceAbove": 1},
                },
            },
        )
        scanner_response.raise_for_status()
        handles["scanner"] = scanner_response.json()

        if include_realtime_price:
            price_response = await client.post(
                "/broker/streams/realtime-price",
                json={
                    "contract": {
                        "symbol": "AAPL",
                        "secType": "STK",
                        "exchange": "SMART",
                        "currency": "USD",
                    },
                    "snapshot": False,
                },
            )
            price_response.raise_for_status()
            handles["realtime_price"] = price_response.json()

        async def activate_scanner() -> None:
            heartbeat = await client.post(
                f"/broker/streams/{handles['scanner']['stream_id']}/heartbeat",
                json={"owner_id": owner_id},
            )
            heartbeat.raise_for_status()

        try:
            events = await _read_data_events(
                redis,
                handles,
                required=(
                    {"scanner": 2, "realtime_price": 1}
                    if include_realtime_price
                    else {"scanner": 2}
                ),
                timeout_seconds=timeout_seconds,
                activate=activate_scanner,
            )
        finally:
            for handle in handles.values():
                await client.delete(f"/broker/streams/{handle['stream_id']}")
            await redis.aclose()

    scanner_sequences = [int(item["sequence"]) for item in events["scanner"]]
    if scanner_sequences != sorted(scanner_sequences) or len(set(scanner_sequences)) != 2:
        raise RuntimeError("scanner sequence is not strictly monotonic")
    price_events = events.get("realtime_price", [])
    if include_realtime_price:
        price_payloads = [item.get("payload") or {} for item in price_events]
        if not any(_has_numeric_price(payload) for payload in price_payloads):
            raise RuntimeError("Runner produced no numeric realtime price")
    return {
        "scannerSnapshots": len(events["scanner"]),
        "scannerSequences": scanner_sequences,
        "realtimePrices": len(price_events),
        "vendorImports": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runner-url", required=True)
    parser.add_argument("--redis-url", default=os.environ.get("REDIS_URL"))
    parser.add_argument("--timeout-seconds", type=float, default=45.0)
    parser.add_argument("--scanner-only", action="store_true")
    args = parser.parse_args()
    if not args.redis_url:
        parser.error("--redis-url or REDIS_URL is required")
    result = asyncio.run(
        run_probe(
            runner_url=args.runner_url,
            redis_url=args.redis_url,
            timeout_seconds=args.timeout_seconds,
            include_realtime_price=not args.scanner_only,
        )
    )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
