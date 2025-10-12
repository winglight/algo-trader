"""Proxy routes aggregating data from the Account microservice."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ..account import (
    AccountPositionsResponse,
    AccountServiceClient,
    AccountServiceResponseError,
    AccountServiceUnavailable,
    AccountSubscriptionStatus,
    AccountSummaryResponse,
)
from ..discovery import ServiceDiscovery, ServiceDiscoveryError, ServiceInstance
from ..security import AuthenticatedUser, get_current_user

router = APIRouter(prefix="/api/account", tags=["account"])


async def _resolve_account_service(
    request: Request,
) -> tuple[ServiceDiscovery | None, ServiceInstance | None]:
    discovery = getattr(request.app.state, "service_discovery", None)
    if discovery is None:
        return None, None
    try:
        instance = await discovery.get_service("account")
    except ServiceDiscoveryError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Account service discovery failed: {exc}",
        ) from exc
    return discovery, instance


async def _get_account_client(request: Request) -> AccountServiceClient:
    client = getattr(request.app.state, "account_client", None)
    if client is not None:
        return client

    discovery, instance = await _resolve_account_service(request)
    if discovery is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account service client is not configured",
        )
    if instance is None or not instance.url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account service endpoint is not registered",
        )

    settings = getattr(request.app.state, "settings", None)
    timeout = getattr(settings, "account_request_timeout", 5.0)
    client = AccountServiceClient(instance.url, timeout=timeout)
    request.app.state.account_client = client
    return client


def _handle_response_error(exc: AccountServiceResponseError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail=exc.detail or "Account service returned an error",
    )


@router.get("/summary", response_model=AccountSummaryResponse, summary="Get account summary")
async def get_account_summary(
    request: Request,
    refresh: bool = Query(False, description="Force refresh from the account service"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> AccountSummaryResponse:
    client = await _get_account_client(request)
    try:
        summary = await client.fetch_summary(refresh=refresh)
    except AccountServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except AccountServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return summary


@router.get(
    "/positions",
    response_model=AccountPositionsResponse,
    summary="Get account positions",
)
async def get_account_positions(
    request: Request,
    refresh: bool = Query(False, description="Force refresh from the account service"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> AccountPositionsResponse:
    client = await _get_account_client(request)
    try:
        positions = await client.fetch_positions(refresh=refresh)
    except AccountServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except AccountServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return positions


@router.post(
    "/subscribe",
    response_model=AccountSubscriptionStatus,
    summary="Subscribe to account updates",
)
async def subscribe_account_updates(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> AccountSubscriptionStatus:
    client = await _get_account_client(request)
    try:
        status_payload = await client.subscribe()
    except AccountServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except AccountServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return status_payload


@router.post(
    "/unsubscribe",
    response_model=AccountSubscriptionStatus,
    summary="Unsubscribe from account updates",
)
async def unsubscribe_account_updates(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> AccountSubscriptionStatus:
    client = await _get_account_client(request)
    try:
        status_payload = await client.unsubscribe()
    except AccountServiceUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except AccountServiceResponseError as exc:
        raise _handle_response_error(exc) from exc
    return status_payload
