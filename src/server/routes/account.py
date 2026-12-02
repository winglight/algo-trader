"""Proxy routes aggregating data from the Account microservice."""

from __future__ import annotations

from datetime import datetime, timezone
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

__all__ = ["router", "compat_router"]


from ati_shared_sdk.common.account_api import (
    AccountField,
    AccountPositionsResponse,
    AccountServiceClient,
    AccountServiceResponseError,
    AccountServiceUnavailable,
    AccountSubscriptionRequest,
    AccountSubscriptionStatus,
    AccountSummaryResponse,
)
from src.server.discovery import ServiceDiscovery, ServiceDiscoveryError, ServiceInstance
from src.server.watchlist_stream import stream_for_app
from src.server.license import require_service_license
from ati_shared_sdk.common.http_security import AuthenticatedUser, get_current_user

LOGGER = logging.getLogger(__name__)

router = APIRouter(tags=["account"])
compat_router = APIRouter(prefix="/api", tags=["account"], include_in_schema=False)


class WatchlistNamePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=191)


class WatchlistSymbolPayload(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=64)


class WatchlistReorderPayload(BaseModel):
    group_ids: list[int] = Field(default_factory=list)


class WatchlistMovePayload(BaseModel):
    item_id: int = Field(..., ge=1)
    target_group_id: int = Field(..., ge=1)
    target_index: int = Field(0, ge=0)


async def _account_watchlist_request(
    request: Request,
    method: str,
    path: str,
    body: dict[str, object] | None = None,
    *, username: str, background_tasks: BackgroundTasks | None = None,
) -> dict[str, object]:
    client, warning = await _get_account_client(request)
    if client is None:
        raise HTTPException(status_code=503, detail=warning or "Account service unavailable")
    try:
        stream = stream_for_app(request.app)
        hub = getattr(request.app.state, "websocket_hub", None)
        if background_tasks is not None:
            receipt = await stream.move_item(
                lambda: client.request_watchlist(method, path, body=body), username=username,
            )
            if receipt["success"] and hub is not None:
                background_tasks.add_task(
                    stream.publish_snapshot, lambda: client.request_watchlist("GET", "/account/watchlist"),
                    username=username, hub=hub,
                )
            return receipt
        return await stream.execute(
            lambda: client.request_watchlist(method, path, body=body),
            username=username,
            hub=hub,
            publish=method != "GET",
        )
    except AccountServiceUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except AccountServiceResponseError as exc:
        raise _handle_response_error(exc) from exc


@router.get("/account/watchlist")
async def list_account_watchlist(request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return await _account_watchlist_request(request, "GET", "/account/watchlist", username=user.username)


@router.post("/account/watchlist/groups", status_code=201)
async def create_account_watchlist_group(payload: WatchlistNamePayload, request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return await _account_watchlist_request(request, "POST", "/account/watchlist/groups", payload.model_dump(), username=user.username)


@router.patch("/account/watchlist/groups/{group_id:int}")
async def update_account_watchlist_group(group_id: int, payload: WatchlistNamePayload, request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return await _account_watchlist_request(request, "PATCH", f"/account/watchlist/groups/{group_id}", payload.model_dump(), username=user.username)


@router.delete("/account/watchlist/groups/{group_id:int}")
async def delete_account_watchlist_group(group_id: int, request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return await _account_watchlist_request(request, "DELETE", f"/account/watchlist/groups/{group_id}", username=user.username)


@router.post("/account/watchlist/groups/reorder")
async def reorder_account_watchlist_groups(payload: WatchlistReorderPayload, request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return await _account_watchlist_request(request, "POST", "/account/watchlist/groups/reorder", payload.model_dump(), username=user.username)


@router.post("/account/watchlist/groups/{group_id:int}/items", status_code=201)
async def create_account_watchlist_item(group_id: int, payload: WatchlistSymbolPayload, request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return await _account_watchlist_request(request, "POST", f"/account/watchlist/groups/{group_id}/items", payload.model_dump(), username=user.username)


@router.patch("/account/watchlist/items/{item_id:int}")
async def update_account_watchlist_item(item_id: int, payload: WatchlistSymbolPayload, request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return await _account_watchlist_request(request, "PATCH", f"/account/watchlist/items/{item_id}", payload.model_dump(), username=user.username)


@router.delete("/account/watchlist/items/{item_id:int}")
async def delete_account_watchlist_item(item_id: int, request: Request, user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return await _account_watchlist_request(request, "DELETE", f"/account/watchlist/items/{item_id}", username=user.username)


@router.post("/account/watchlist/items/move")
async def move_account_watchlist_item(
    payload: WatchlistMovePayload, request: Request, background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    return await _account_watchlist_request(
        request, "POST", "/account/watchlist/items/move", payload.model_dump(),
        username=user.username, background_tasks=background_tasks,
    )


def _record_account_service_warning(
    request: Request,
    warning: str,
    message: str,
) -> None:
    """Emit an account service warning if it has changed since the last request."""

    state = request.app.state
    last_warning = getattr(state, "account_service_last_warning", None)
    if warning == last_warning:
        return
    state.account_service_last_warning = warning
    LOGGER.warning(message, extra={"account_service.warning": warning})


def _clear_account_service_warning(request: Request) -> None:
    """Clear the stored account service warning and log the recovery once."""

    state = request.app.state
    last_warning = getattr(state, "account_service_last_warning", None)
    if last_warning is None:
        return
    state.account_service_last_warning = None
    LOGGER.warning(
        "Account service warning cleared; service is healthy",
        extra={"account_service.warning": None},
    )


async def _resolve_account_service(
    request: Request,
) -> tuple[ServiceDiscovery | None, ServiceInstance | None, str | None]:
    discovery = getattr(request.app.state, "service_discovery", None)
    if discovery is None:
        return None, None, "Account service client is not configured"
    try:
        instance = await discovery.get_service("account")
    except ServiceDiscoveryError as exc:
        return discovery, None, f"Account service discovery failed: {exc}"
    return discovery, instance, None


async def _resolve_account_service_url(
    request: Request,
) -> tuple[str | None, float, str | None]:
    state = request.app.state
    settings = getattr(state, "settings", None)
    timeout = getattr(settings, "account_request_timeout", 5.0)
    base_url = getattr(settings, "account_service_url", None)
    if base_url:
        LOGGER.info(
            "Using configured account service URL",
            extra={
                "account_service.url": base_url,
                "account_service.timeout": timeout,
            },
        )
        normalized = AccountServiceClient.normalize_base_url(base_url)
        return normalized, timeout, None

    client = getattr(state, "account_client", None)
    if client is not None:
        cached_url = getattr(client, "base_url", None)
        if cached_url:
            cached_timeout = getattr(state, "account_client_timeout", None)
            if cached_timeout is None:
                cached_timeout = getattr(client, "_timeout", timeout)
            LOGGER.info(
                "Using existing account service client",
                extra={
                    "account_service.url": cached_url,
                    "account_service.timeout": cached_timeout,
                },
            )
            return cached_url, cached_timeout or timeout, None

    discovery, instance, warning = await _resolve_account_service(request)
    if instance is None or not getattr(instance, "url", None):
        fallback_warning = warning or "Account service endpoint is not registered"
        return None, timeout, fallback_warning

    LOGGER.info(
        "Discovered account service instance",
        extra={
            "account_service.url": instance.url,
            "account_service.timeout": timeout,
        },
    )
    normalized = AccountServiceClient.normalize_base_url(instance.url)
    return normalized, timeout, warning


async def _invalidate_account_client(request: Request) -> None:
    state = request.app.state
    client = getattr(state, "account_client", None)
    if client is not None:
        try:
            await client.reset()
        except Exception:  # pragma: no cover - defensive cleanup
            LOGGER.exception("Failed to reset account service client")
    state.account_client = None
    state.account_client_url = None
    state.account_client_timeout = None


async def _get_account_client(
    request: Request,
) -> tuple[AccountServiceClient | None, str | None]:
    require_service_license(request, "account", label="account")
    state = request.app.state
    client = getattr(state, "account_client", None)
    previous_timeout = getattr(state, "account_client_timeout", None)
    resolved_url, timeout, warning = await _resolve_account_service_url(request)

    if resolved_url is None:
        await _invalidate_account_client(request)
        if warning:
            _record_account_service_warning(
                request,
                warning,
                "Account service discovery warning",
            )
        return None, warning

    state.account_client_url = resolved_url

    needs_rebuild = client is None or client.base_url != resolved_url
    needs_rebuild = needs_rebuild or previous_timeout != timeout
    if needs_rebuild:
        if client is not None:
            await client.reset()
        client = AccountServiceClient(resolved_url, timeout=timeout)
        state.account_client = client

    state.account_client_timeout = timeout

    if warning:
        _record_account_service_warning(
            request,
            warning,
            "Account service discovery warning",
        )
    else:
        _clear_account_service_warning(request)

    return client, warning


def _handle_response_error(exc: AccountServiceResponseError) -> HTTPException:
    LOGGER.error(
        "Account service responded with error",
        extra={
            "account_service.status_code": exc.status_code,
            "account_service.detail": exc.detail,
        },
    )
    return HTTPException(
        status_code=exc.status_code,
        detail=exc.detail or "Account service returned an error",
    )


def _fallback_summary_response() -> AccountSummaryResponse:
    now = datetime.now(timezone.utc)
    metrics = {
        "NetLiquidation": 0.0,
        "EquityWithLoanValue": 0.0,
        "AvailableFunds": 0.0,
        "ExcessLiquidity": 0.0,
        "TotalCashValue": 0.0,
        "CashBalance": 0.0,
        "InitialMarginRequirement": 0.0,
        "FullInitMarginReq": 0.0,
        "MaintenanceMargin": 0.0,
        "RealizedPnL": 0.0,
        "UnrealizedPnL": 0.0,
        "DailyPnL": 0.0,
    }
    fields = {
        tag: AccountField(value="0", currency="USD") for tag in metrics.keys()
    }
    return AccountSummaryResponse(
        # An unavailable upstream is not a real broker account.  Keep the
        # identity empty so multi-account clients cannot retain this degraded
        # snapshot as a second (usually Spot) account.
        account="",
        currency="USD",
        updated_at=now,
        fields=fields,
        metrics=metrics,
    )


def _fallback_positions_response() -> AccountPositionsResponse:
    now = datetime.now(timezone.utc)
    return AccountPositionsResponse(
        account="",
        currency="USD",
        updated_at=now,
        positions=[],
        count=0,
    )


def _fallback_subscription_status(status_text: str) -> AccountSubscriptionStatus:
    return AccountSubscriptionStatus(status=status_text, subscriptions=0)


def _apply_warning(response: Response, warning: str | None) -> None:
    if warning:
        response.headers["X-Account-Service-Status"] = warning


async def _subscribe_to_account_updates(
    request: Request,
    response: Response,
    *,
    payload: AccountSubscriptionRequest,
    user: AuthenticatedUser,
) -> AccountSubscriptionStatus:
    client, warning = await _get_account_client(request)
    if client is None:
        if warning:
            _record_account_service_warning(
                request,
                warning,
                "Account service client unavailable; serving fallback subscription status",
            )
        _apply_warning(response, warning)
        return _fallback_subscription_status("offline")
    try:
        status_payload = await client.subscribe(client_id=payload.client_id)
    except AccountServiceUnavailable as exc:
        LOGGER.info(
            "Account service unavailable during subscription request",
            extra={"account_service.error": str(exc)},
        )
        await _invalidate_account_client(request)
        _apply_warning(response, str(exc))
        return _fallback_subscription_status("offline")
    except AccountServiceResponseError as exc:
        if exc.status_code >= 500:
            LOGGER.error(
                "Account service error during subscription request",
                extra={
                    "account_service.status_code": exc.status_code,
                    "account_service.detail": exc.detail,
                },
            )
            await _invalidate_account_client(request)
            _apply_warning(
                response,
                exc.detail or "Account service returned an error",
            )
            return _fallback_subscription_status("offline")
        raise _handle_response_error(exc) from exc
    _apply_warning(response, warning)
    return status_payload


async def _unsubscribe_from_account_updates(
    request: Request,
    response: Response,
    *,
    payload: AccountSubscriptionRequest,
    user: AuthenticatedUser,
) -> AccountSubscriptionStatus:
    client, warning = await _get_account_client(request)
    if client is None:
        if warning:
            _record_account_service_warning(
                request,
                warning,
                "Account service client unavailable; serving fallback subscription status",
            )
        _apply_warning(response, warning)
        return _fallback_subscription_status("offline")
    try:
        status_payload = await client.unsubscribe(client_id=payload.client_id)
    except AccountServiceUnavailable as exc:
        LOGGER.info(
            "Account service unavailable during unsubscribe request",
            extra={"account_service.error": str(exc)},
        )
        await _invalidate_account_client(request)
        _apply_warning(response, str(exc))
        return _fallback_subscription_status("offline")
    except AccountServiceResponseError as exc:
        if exc.status_code >= 500:
            LOGGER.error(
                "Account service error during unsubscribe request",
                extra={
                    "account_service.status_code": exc.status_code,
                    "account_service.detail": exc.detail,
                },
            )
            await _invalidate_account_client(request)
            _apply_warning(
                response,
                exc.detail or "Account service returned an error",
            )
            return _fallback_subscription_status("offline")
        raise _handle_response_error(exc) from exc
    _apply_warning(response, warning)
    return status_payload


async def _fetch_account_summary(
    request: Request,
    response: Response,
    *,
    refresh: bool,
    user: AuthenticatedUser,
) -> AccountSummaryResponse:
    client, warning = await _get_account_client(request)
    if client is None:
        if warning:
            _record_account_service_warning(
                request,
                warning,
                "Account service client unavailable; serving fallback summary",
            )
        _apply_warning(response, warning)
        return _fallback_summary_response()
    try:
        summary = await client.fetch_summary(refresh=refresh)
    except AccountServiceUnavailable as exc:
        LOGGER.info(
            "Account service unavailable during summary fetch",
            extra={"account_service.error": str(exc)},
        )
        await _invalidate_account_client(request)
        _apply_warning(response, str(exc))
        return _fallback_summary_response()
    except AccountServiceResponseError as exc:
        if exc.status_code >= 500:
            LOGGER.error(
                "Account service error during summary fetch",
                extra={
                    "account_service.status_code": exc.status_code,
                    "account_service.detail": exc.detail,
                },
            )
            await _invalidate_account_client(request)
            _apply_warning(
                response,
                exc.detail or "Account service returned an error",
            )
            return _fallback_summary_response()
        raise _handle_response_error(exc) from exc
    _apply_warning(response, warning)
    return summary


@router.get(
    "/account/summary",
    response_model=AccountSummaryResponse,
    summary="Get account summary",
)
async def get_account_summary(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from the account service"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> AccountSummaryResponse:
    return await _fetch_account_summary(
        request,
        response,
        refresh=refresh,
        user=user,
    )


async def _fetch_account_positions(
    request: Request,
    response: Response,
    *,
    refresh: bool,
    user: AuthenticatedUser,
) -> AccountPositionsResponse:
    client, warning = await _get_account_client(request)
    if client is None:
        if warning:
            _record_account_service_warning(
                request,
                warning,
                "Account service client unavailable; serving fallback positions",
            )
        _apply_warning(response, warning)
        return _fallback_positions_response()
    try:
        positions = await client.fetch_positions(refresh=refresh)
    except AccountServiceUnavailable as exc:
        LOGGER.info(
            "Account service unavailable during positions fetch",
            extra={"account_service.error": str(exc)},
        )
        await _invalidate_account_client(request)
        _apply_warning(response, str(exc))
        return _fallback_positions_response()
    except AccountServiceResponseError as exc:
        if exc.status_code >= 500:
            LOGGER.error(
                "Account service error during positions fetch",
                extra={
                    "account_service.status_code": exc.status_code,
                    "account_service.detail": exc.detail,
                },
            )
            await _invalidate_account_client(request)
            _apply_warning(
                response,
                exc.detail or "Account service returned an error",
            )
            return _fallback_positions_response()
        raise _handle_response_error(exc) from exc
    _apply_warning(response, warning)
    # Filter the browser view, never the Account service's native evidence.
    from src.server.trading_views import trading_positions
    return AccountPositionsResponse.model_validate(
        trading_positions(positions.model_dump(mode="json"))
    )


@router.get(
    "/account/positions",
    response_model=AccountPositionsResponse,
    summary="Get account positions",
)
async def get_account_positions(
    request: Request,
    response: Response,
    refresh: bool = Query(False, description="Force refresh from the account service"),
    user: AuthenticatedUser = Depends(get_current_user),
) -> AccountPositionsResponse:
    return await _fetch_account_positions(
        request,
        response,
        refresh=refresh,
        user=user,
    )


@router.post(
    "/account/subscribe",
    response_model=AccountSubscriptionStatus,
    summary="Subscribe to account updates",
)
async def subscribe_account_updates(
    request: Request,
    response: Response,
    payload: AccountSubscriptionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> AccountSubscriptionStatus:
    return await _subscribe_to_account_updates(
        request,
        response,
        payload=payload,
        user=user,
    )


@router.post(
    "/account/unsubscribe",
    response_model=AccountSubscriptionStatus,
    summary="Unsubscribe from account updates",
)
async def unsubscribe_account_updates(
    request: Request,
    response: Response,
    payload: AccountSubscriptionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> AccountSubscriptionStatus:
    return await _unsubscribe_from_account_updates(
        request,
        response,
        payload=payload,
        user=user,
    )


compat_router.include_router(router)
