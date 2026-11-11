"""Read the Orders-owned ledger through the discovered service client."""

from fastapi import HTTPException
from src.performance_cache import CachedPerformanceLedger

from ati_shared_sdk.common.orders_api import (
    OrderServiceResponseError,
    OrderServiceUnavailable,
)


async def load_performance_ledger(client, *, matched_reporting: bool = False):
    if client is None:
        raise HTTPException(503, detail="Orders performance service unavailable")
    try:
        if matched_reporting:
            ledger = await client.get_performance_ledger(matched_reporting=True)
        else:
            ledger = await client.get_performance_ledger()
        # Always verify the current Orders revision, including account changes.
        # Retain only the latest immutable ledger for each reporting policy.
        cache = getattr(client, "_strategy_performance_cache", None)
        if not isinstance(cache, dict):
            cache = client._strategy_performance_cache = {}
        previous = cache.get(matched_reporting)
        key = (ledger.revision, ledger.reporting_policy)
        if previous is None or previous[0] != key:
            cache[matched_reporting] = (key, CachedPerformanceLedger(ledger))
        return cache[matched_reporting][1]
    except OrderServiceResponseError as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    except OrderServiceUnavailable as exc:
        raise HTTPException(503, detail=str(exc)) from exc
