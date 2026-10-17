"""Read the Orders-owned ledger through the discovered service client."""

from fastapi import HTTPException

from ati_shared_sdk.common.orders_api import (
    OrderServiceResponseError,
    OrderServiceUnavailable,
)


async def load_performance_ledger(client, *, matched_reporting: bool = False):
    if client is None:
        raise HTTPException(503, detail="Orders performance service unavailable")
    try:
        if matched_reporting:
            return await client.get_performance_ledger(matched_reporting=True)
        return await client.get_performance_ledger()
    except OrderServiceResponseError as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    except OrderServiceUnavailable as exc:
        raise HTTPException(503, detail=str(exc)) from exc

