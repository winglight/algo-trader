"""HTTP client and response models for the Account service aggregation layer."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
from datetime import datetime
import logging
from typing import Any, Mapping, Sequence, Callable, Awaitable

import httpx
from pydantic import BaseModel, ConfigDict, Field
try:
    from app_logging.context import ContextRequestIdManager
except Exception:  # pragma: no cover
    from src.app_logging.context import ContextRequestIdManager

LOGGER = logging.getLogger(__name__)

__all__ = [
    "AccountField",
    "AccountPosition",
    "AccountPositionsResponse",
    "AccountMarketSubscriptionRecord",
    "AccountMarketSubscriptionsResponse",
    "AccountServiceClient",
    "AccountServiceError",
    "AccountServiceResponseError",
    "AccountServiceUnavailable",
    "AccountSubscriptionStatus",
    "AccountSummaryResponse",
]


class AccountField(BaseModel):
    """Representation of a single account summary field."""

    value: str | None = Field(None, description="Raw value reported by IB")
    currency: str | None = Field(None, description="Currency associated with the value")


class AccountSummaryResponse(BaseModel):
    """Parsed payload for the account summary endpoint."""

    model_config = ConfigDict(extra="ignore")

    account: str = Field(..., description="Account identifier")
    currency: str | None = Field(None, description="Base currency for the account")
    updated_at: datetime = Field(..., description="Timestamp of the snapshot")
    fields: dict[str, AccountField] = Field(
        default_factory=dict, description="Raw account fields keyed by IB tag"
    )
    metrics: dict[str, float] = Field(
        default_factory=dict,
        description="Numeric metrics mapped from the raw account fields",
    )


class AccountPosition(BaseModel):
    """Representation of a single position snapshot."""

    model_config = ConfigDict(extra="ignore")

    account: str = Field(..., description="Account identifier")
    contract_id: int | None = Field(None, description="IB contract identifier")
    symbol: str | None = Field(None, description="Contract symbol")
    sec_type: str | None = Field(None, description="Security type (STK, FUT, etc.)")
    exchange: str | None = Field(None, description="Primary exchange")
    currency: str | None = Field(None, description="Position currency")
    position: float = Field(..., description="Net position size")
    avg_cost: float = Field(..., description="Average fill cost")
    price_scale: float = Field(1.0, description="Scaling factor applied to avg_cost")
    price_scale_source: str | None = Field(
        None, description="Origin of the price normalisation rule"
    )
    market_price: float | None = Field(
        None,
        description="Latest normalised market price for the position",
    )
    mark_price: float | None = Field(
        None,
        description="Latest normalised mark price for the position",
    )
    unrealized_pnl: float | None = Field(
        None,
        description="Latest computed unrealized PnL for the position",
    )
    loss_started_at: datetime | None = Field(
        None,
        description="Timestamp when unrealized PnL most recently turned negative",
    )
    loss_duration: float | None = Field(
        None,
        description="Continuous duration in seconds that unrealized PnL has been negative",
    )


class AccountPositionsResponse(BaseModel):
    """Parsed payload for the account positions endpoint."""

    model_config = ConfigDict(extra="ignore")

    account: str = Field(..., description="Account identifier")
    currency: str | None = Field(None, description="Base currency for the account")
    updated_at: datetime = Field(..., description="Timestamp of the snapshot")
    positions: list[AccountPosition] = Field(
        default_factory=list, description="Collection of position entries"
    )
    count: int = Field(..., description="Number of positions in the snapshot")


class AccountMarketSubscriptionRecord(BaseModel):
    """Subscription snapshot returned by the account service."""

    model_config = ConfigDict(extra="ignore")

    subscription_id: str | None = Field(
        None, description="Downstream market data subscription identifier"
    )
    symbol: str = Field(..., description="Requested market data symbol")
    owner_id: str | None = Field(
        None, description="Owner identifier used when provisioning the stream"
    )
    streams: Sequence[str | Mapping[str, Any]] | Mapping[str, Any] = Field(
        default_factory=list,
        description="Collection of requested downstream stream types",
    )
    metadata: dict[str, Any] | None = Field(
        None, description="Additional metadata supplied by the account service"
    )
    requested_at: datetime | None = Field(
        None, description="Timestamp when the account service last refreshed the entry"
    )
    source: str | None = Field(
        None, description="Origin identifier recorded by the account service"
    )


class AccountMarketSubscriptionsResponse(BaseModel):
    """Wrapper response for account service market data subscriptions."""

    model_config = ConfigDict(extra="ignore")

    owner_id: str | None = Field(
        None, description="Owner identifier configured for market data requests"
    )
    count: int = Field(0, description="Number of tracked subscription entries")
    updated_at: datetime = Field(
        ..., description="Timestamp when the snapshot was generated"
    )
    items: list[AccountMarketSubscriptionRecord] = Field(
        default_factory=list,
        description="Tracked market data subscription entries",
    )


class AccountSubscriptionStatus(BaseModel):
    """Payload returned by the subscription control endpoints."""

    model_config = ConfigDict(extra="ignore")

    status: str = Field(..., description="Subscription state")
    subscriptions: int = Field(..., description="Active subscription count")


class AccountServiceError(RuntimeError):
    """Base exception for account aggregation failures."""


@dataclass(slots=True)
class AccountServiceResponseError(AccountServiceError):
    """Raised when the downstream service responds with a non-success status."""

    status_code: int
    detail: str | None = None

    def __str__(self) -> str:  # pragma: no cover - trivial string repr
        message = self.detail or "Account service returned an error"
        return f"{message} (status={self.status_code})"


class AccountServiceUnavailable(AccountServiceError):
    """Raised when the downstream account service cannot be reached."""


class AccountServiceClient:
    """Thin HTTP client used by the main service to reach the account microservice."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
    ) -> None:
        self._base_url = self.normalize_base_url(base_url)
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._base_url_resolver = base_url_resolver
        self._base_url_lock = asyncio.Lock()
        self._request_id_manager = ContextRequestIdManager()

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it was created."""

        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def base_url(self) -> str:
        """Return the normalized base URL for the downstream service."""

        return self._base_url

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        self._base_url_resolver = resolver

    async def reset(self) -> None:
        """Close the cached client and transport so the instance can be reused."""

        await self.aclose()
        self._transport = None

    async def fetch_summary(self, *, refresh: bool = False) -> AccountSummaryResponse:
        """Fetch the latest account summary snapshot."""

        params = {"refresh": "true"} if refresh else None
        payload = await self._request("GET", "/account/summary", params=params)
        return AccountSummaryResponse.model_validate(payload)

    async def fetch_positions(self, *, refresh: bool = False) -> AccountPositionsResponse:
        """Fetch the latest positions snapshot."""

        params = {"refresh": "true"} if refresh else None
        payload = await self._request("GET", "positions", params=params)
        return AccountPositionsResponse.model_validate(payload)

    async def fetch_market_subscriptions(self) -> AccountMarketSubscriptionsResponse:
        """Fetch market data subscriptions tracked by the account service."""

        payload = await self._request("GET", "/market/subscriptions")
        return AccountMarketSubscriptionsResponse.model_validate(payload)

    async def subscribe(self) -> AccountSubscriptionStatus:
        """Request the downstream service to start publishing account updates."""

        payload = await self._request("POST", "/account/subscribe")
        return AccountSubscriptionStatus.model_validate(payload)

    async def unsubscribe(self) -> AccountSubscriptionStatus:
        """Request the downstream service to stop publishing account updates."""

        payload = await self._request("POST", "/account/unsubscribe")
        return AccountSubscriptionStatus.model_validate(payload)

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        await self._maybe_refresh_base_url()
        client = await self._ensure_client()
        request_headers: dict[str, str] = {}
        request_id = self._request_id_manager.get_request_id()
        if request_id:
            request_headers["X-Request-ID"] = request_id
        try:
            response = await client.request(
                method,
                path,
                params=params,
                json=json,
                headers=request_headers or None,
            )
        except httpx.RequestError as exc:
            LOGGER.warning(
                "Account service request failed",
                exc_info=exc,
                extra={
                    "account_service.base_url": self._base_url,
                    "account_service.method": method,
                    "account_service.path": path,
                    "account_service.params": params or {},
                },
            )
            raise AccountServiceUnavailable("Account service request failed") from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            LOGGER.warning(
                "Account service returned error response",
                extra={
                    "account_service.base_url": self._base_url,
                    "account_service.method": method,
                    "account_service.path": path,
                    "account_service.params": params or {},
                    "account_service.status_code": response.status_code,
                    "account_service.detail": detail,
                    "account_service.url": str(response.request.url),
                },
            )
            raise AccountServiceResponseError(response.status_code, detail)

        try:
            data = response.json()
        except ValueError as exc:
            raise AccountServiceResponseError(
                response.status_code,
                "Account service returned invalid JSON",
            ) from exc

        if not isinstance(data, dict):
            raise AccountServiceResponseError(
                response.status_code,
                "Account service returned an unexpected payload",
            )

        return data

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str | None:
        detail: str | None = None
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if isinstance(payload, dict):
            error_detail = payload.get("detail")
            if isinstance(error_detail, str):
                detail = error_detail
        if detail is None:
            detail = response.text or None
        if detail is None:
            detail = f"Account service responded with status {response.status_code}"
        return detail

    @staticmethod
    def normalize_base_url(base_url: str) -> str:
        normalized = base_url.rstrip("/")
        if normalized.lower().endswith("/account"):
            normalized = normalized[: -len("/account")]
        return normalized or "/"

    async def _maybe_refresh_base_url(self) -> None:
        resolver = self._base_url_resolver
        if resolver is None:
            return
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            if resolver is None:
                return
            try:
                resolved = await resolver()
            except Exception:
                LOGGER.exception("Account base URL resolver failed")
                return
            if not isinstance(resolved, str):
                return
            normalized = self.normalize_base_url(resolved)
            if normalized and normalized != self._base_url:
                await self.aclose()
                self._base_url = normalized
                try:
                    LOGGER.info("Account client base URL updated to %s", normalized)
                except Exception:
                    pass
