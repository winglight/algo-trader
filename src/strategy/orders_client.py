"""Async orders client and execution helpers for strategy automation."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, fields
from datetime import datetime, timezone
import inspect
import logging
import math
import os
from pathlib import Path
from threading import Lock
from logging.handlers import TimedRotatingFileHandler
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, MutableMapping, Sequence

import httpx

from src.common.orders import OrderSide
from src.common.order_submission_validation import normalize_order_submission_payload
from src.common.strategy_runtime_simulation import (
    RuntimeSimulationDecision,
    evaluate_strategy_runtime_simulation,
)
from src.common import risk_runtime
from src.orders.models import OrderSource, OrderType
from src.database import StrategyFeedbackRepository
from src.risk.engine import RiskDecision
from src.app_logging.setup import JSONFormatter
from src.server.service_client_retry import await_service_readiness, request_with_retry
from src.risk.strategy_manager import (
    ACCOUNT_POSITION_UNAVAILABLE_CODE,
    ACCOUNT_POSITION_UNAVAILABLE_MESSAGE,
    StrategyOrderRequest,
    StrategyRiskDecision,
    StrategyRiskEvaluationResult,
    StrategyRiskManager,
)
from src.redis_client.manager import RedisClientManager
from src.redis_client.pubsub import PubSubChannel
from .base import BaseStrategy
from .metrics import FillEvent, StrategyPerformanceService
from .types import StrategyIdentifier, normalize_strategy_identifier

if TYPE_CHECKING:
    from src.strategy_service.news_trade_execution_repository import (
        NewsTradeExecutionRepository,
    )
    from .repository import StrategyRepository

__all__ = [
    "OrderSubmissionRequest",
    "OrdersClientError",
    "OrdersClientResponseError",
    "OrdersClientUnavailable",
    "AsyncOrdersClient",
    "StrategyOrderExecutor",
    "OrdersEventBridge",
    "resolve_strategy_risk_log_path",
]

EXIT_COOLDOWN_CODE = "exit_cooldown_active"
EXIT_FLAT_POSITION_CODE = "exit_position_flat"
EXIT_REVERSE_MIN_HOLD_CODE = "reverse_signal_min_hold"
EXIT_COOLDOWN_MESSAGE = "Exit order suppressed within cooldown window ({cooldown:.0f}s) for {symbol}"
EXIT_FLAT_POSITION_MESSAGE = "Exit order ignored because account position is flat for {symbol}"
EXIT_REVERSE_MIN_HOLD_MESSAGE = (
    "Reverse-signal exit suppressed until minimum hold ({min_hold:.0f}s) for {symbol}"
)
EXPECTED_ORDER_REJECTION_CODES = frozenset({"risk_global_halt"})
RAW_PAYLOAD_ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {
        "symbol",
        "side",
        "quantity",
        "order_type",
        "type",
        "limit_price",
        "stop_price",
        "price",
        "tif",
        "time_in_force",
        "exchange",
        "destination",
        "currency",
        "account",
        "sec_type",
        "last_trade_date",
        "strike",
        "right",
        "underlying_symbol",
        "multiplier",
        "primary_exchange",
        "local_symbol",
        "trading_class",
        "contract_fingerprint",
        "execution_target",
        "command_id",
        "client_order_id",
        "order_source",
        "strategy",
        "strategy_name",
        "rule_id",
        "parent_order_id",
        "notes",
        "reason",
        "close_position",
        "reduce_only",
        "exit_intent",
        "invoker",
        "invoker_type",
        "invoker_price",
        "decision_trace_id",
        "sim_run_id",
        "exec_plan_id",
        "signal_id",
        "source",
    }
)


LOGGER = logging.getLogger(__name__)
_RISK_LOGGER_NAME = "strategy_service.risk_logs"
_RISK_LOG_MODULE = "strategy_risk"
_RISK_LOG_HANDLER_LOCK = Lock()


def resolve_strategy_risk_log_path() -> Path:
    base_directory = os.environ.get("LOG_DIRECTORY") or os.environ.get("LOG_DIR") or "logs"
    path = Path(base_directory) / _RISK_LOG_MODULE / f"{_RISK_LOG_MODULE}.log"
    if not path.is_absolute():
        root = Path(__file__).resolve().parents[2]
        path = root / path
    return path


def _canonical_log_path(path: Path | str) -> Path:
    return Path(path).expanduser().resolve(strict=False)


def _coerce_retention_days(raw: str | None, default: int = 7) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(value, 0)


def _ensure_risk_logger() -> logging.Logger:
    logger = logging.getLogger(_RISK_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    log_path = _canonical_log_path(resolve_strategy_risk_log_path())
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rotation = os.environ.get("LOG_ROTATION") or "midnight"
    retention_days = _coerce_retention_days(os.environ.get("LOG_RETENTION_DAYS"), default=7)

    with _RISK_LOG_HANDLER_LOCK:
        matching_handlers: list[logging.Handler] = []
        for handler in list(logger.handlers):
            filename = getattr(handler, "baseFilename", None)
            if filename and _canonical_log_path(filename) == log_path:
                matching_handlers.append(handler)
        if matching_handlers:
            for redundant in matching_handlers[1:]:
                logger.removeHandler(redundant)
                with suppress(Exception):
                    redundant.close()
            return logger
        handler = TimedRotatingFileHandler(
            log_path,
            when=rotation,
            backupCount=retention_days,
            encoding="utf-8",
        )
        handler.setLevel(logging.INFO)
        handler.setFormatter(JSONFormatter())
        logger.addHandler(handler)
    return logger


def _emit_risk_log(
    *,
    message: str,
    event: str,
    payload: Mapping[str, Any],
    level: int = logging.INFO,
    risk_log_level: str = "INFO",
) -> None:
    logger = _ensure_risk_logger()
    logger.log(
        level,
        message,
        extra={
            "event": event,
            "payload": payload,
            "risk_log_level": risk_log_level,
            "strategy_id": payload.get("strategy_id"),
        },
    )


def _should_emit_strategy_risk_log(
    strategy: BaseStrategy,
    order: Mapping[str, Any] | None = None,
) -> bool:
    runtime_mode = str(getattr(strategy, "runtime_mode", "") or "").strip().lower()
    if runtime_mode == "backtest":
        return False
    name = str(getattr(strategy, "name", "") or "")
    if name.startswith("bt_"):
        return False
    if isinstance(order, Mapping):
        source = str(order.get("order_source") or order.get("source") or "").strip().lower()
        if source == "backtest":
            return False
    return True


def _is_backtest_strategy(strategy: BaseStrategy) -> bool:
    runtime_mode = str(getattr(strategy, "runtime_mode", "") or "").strip().lower()
    if runtime_mode == "backtest":
        return True
    name = str(getattr(strategy, "name", "") or "")
    return name.startswith("bt_")


def _build_order_raw_payload(
    order: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    raw_payload: dict[str, Any] = {}
    for key in RAW_PAYLOAD_ALLOWED_TOP_LEVEL_KEYS:
        value = order.get(key)
        if value is None:
            continue
        raw_payload[key] = value
    if metadata is not None:
        raw_payload["metadata"] = dict(metadata)
    return raw_payload


class OrdersClientError(RuntimeError):
    """Base exception raised for downstream orders client failures."""


@dataclass(slots=True)
class OrdersClientResponseError(OrdersClientError):
    """Raised when the downstream orders service returns an error response."""

    status_code: int
    detail: Any = None

    def __str__(self) -> str:  # pragma: no cover - formatting helper
        if isinstance(self.detail, str) and self.detail:
            message = self.detail
        elif self.detail is None:
            message = "Orders service returned an error"
        else:
            message = str(self.detail)
        return f"{message} (status={self.status_code})"


class OrdersClientUnavailable(OrdersClientError):
    """Raised when the downstream orders service cannot be reached."""


@dataclass(slots=True)
class OrderSubmissionRequest:
    """Dataclass mirroring the orders service submission payload."""

    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType = OrderType.MARKET
    limit_price: float | None = None
    stop_price: float | None = None
    tif: str | None = None
    exchange: str | None = None
    currency: str | None = None
    account: str | None = None
    sec_type: str = "STK"
    last_trade_date: str | None = None
    strike: float | None = None
    right: str | None = None
    underlying_symbol: str | None = None
    multiplier: str | None = None
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    contract_fingerprint: str | None = None
    command_id: str | None = None
    client_order_id: str | None = None
    order_source: OrderSource = OrderSource.STRATEGY
    strategy: str | None = None
    strategy_name: str | None = None
    rule_id: str | None = None
    parent_order_id: str | None = None
    notes: str | None = None
    raw_payload: Mapping[str, Any] | None = None
    workflow_id: str | None = None
    spec_hash: str | None = None
    decision_trace_id: str | None = None
    sim_run_id: str | None = None
    exec_plan_id: str | None = None
    ib_open_close: str | None = None
    position_effect: str | None = None
    package_id: int | None = None
    package_version_id: int | None = None
    deployment_id: int | None = None
    position_group_id: int | None = None
    order_spec_id: str | None = None
    signal_node_id: str | None = None
    ee_rule_id: str | None = None
    intent_type: str | None = None
    intent_id: str | None = None
    correlation_id: str | None = None
    pricing_policy: str | None = None
    pricing_trace_json: Mapping[str, Any] | None = None
    invoker: str | None = None
    invoker_type: str | None = None
    invoker_price: float | None = None
    metrics_owner_id: StrategyIdentifier | None = None

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for field in fields(self):
            value = getattr(self, field.name)
            if value is None:
                continue
            if isinstance(value, (OrderSide, OrderType, OrderSource)):
                payload[field.name] = value.value
            elif field.name == "metrics_owner_id":
                payload[field.name] = str(value)
            else:
                payload[field.name] = value
        return payload


class AsyncOrdersClient:
    """Minimal async HTTP client targeting the orders service API."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float | httpx.Timeout = 10.0,
        headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        max_retries: int = 2,
        retry_backoff: float = 0.2,
        retry_max_backoff: float = 2.0,
        readiness_timeout: float = 1.5,
        readiness_retry_backoff: float = 0.5,
        readiness_max_wait: float = 8.0,
        readiness_cache_ttl: float = 1.0,
    ) -> None:
        self._base_url = self._normalize_base_url(base_url) or ""
        if isinstance(timeout, (int, float)):
            base = float(timeout)
            self._timeout = httpx.Timeout(
                connect=min(5.0, base),
                read=base,
                write=base,
                pool=min(5.0, base),
            )
        else:
            self._timeout = timeout
        self._headers = dict(headers or {})
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._base_url_resolver = base_url_resolver
        self._resolver_endpoint = (
            getattr(base_url_resolver, "__self__", None)
            if base_url_resolver is not None
            else None
        )
        self._base_url_lock = asyncio.Lock()
        self._client_lock = asyncio.Lock()
        self._max_retries = max(0, int(max_retries))
        self._retry_backoff = retry_backoff if retry_backoff > 0 else 0.0
        self._retry_max_backoff = max(0.0, float(retry_max_backoff))
        self._readiness_timeout = max(0.1, float(readiness_timeout))
        self._readiness_retry_backoff = max(0.1, float(readiness_retry_backoff))
        self._readiness_max_wait = max(self._readiness_timeout, float(readiness_max_wait))
        self._readiness_cache_ttl = max(0.0, float(readiness_cache_ttl))
        self._ready_until = 0.0

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        """Assign a coroutine used to refresh the downstream base URL."""

        self._base_url_resolver = resolver
        self._resolver_endpoint = (
            getattr(resolver, "__self__", None) if resolver is not None else None
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it has been created."""

        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    async def submit_order(self, submission: OrderSubmissionRequest) -> Mapping[str, Any]:
        """Submit an order and return the orders service response."""

        payload = submission.as_payload()
        try:
            payload = normalize_order_submission_payload(payload)
        except ValueError as exc:
            raise OrdersClientResponseError(400, str(exc)) from exc
        LOGGER.debug(
            "Dispatching orders service request",
            extra={
                "event": "orders_client.request",
                "payload": {k: v for k, v in payload.items() if k not in {"raw_payload"}},
            },
        )
        command_id = str(payload.get("command_id") or "").strip() or None
        try:
            response = await self._request("POST", "/orders", json=payload)
        except OrdersClientUnavailable:
            if command_id:
                recovered = await self._find_order_by_command_id(command_id)
                if recovered is not None:
                    return recovered
            raise
        record = response.get("order") if isinstance(response, Mapping) else None
        if not isinstance(record, Mapping):
            raise OrdersClientResponseError(
                502, "Orders service returned an unexpected payload",
            )
        LOGGER.debug(
            "Received orders service response",
            extra={
                "event": "orders_client.response",
                "order_id": record.get("id"),
                "status": record.get("status"),
            },
        )
        return record

    async def list_orders(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        """Fetch orders from the downstream orders service."""

        response = await self._request("GET", "/orders", params=dict(params))
        if not isinstance(response, Mapping):
            raise OrdersClientResponseError(
                502, "Orders service returned an unexpected payload",
            )
        return response

    async def cancel_order(
        self,
        *,
        id: int | None = None,
        ib_order_id: str | None = None,
        client_order_id: str | None = None,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """Cancel an order through the downstream orders service."""

        payload: dict[str, Any] = {}
        if id is not None:
            payload["id"] = id
        if ib_order_id:
            payload["ib_order_id"] = ib_order_id
        if client_order_id:
            payload["client_order_id"] = client_order_id
        if reason:
            payload["reason"] = reason
        if not any(key in payload for key in ("id", "ib_order_id", "client_order_id")):
            raise OrdersClientResponseError(400, "order identifier is required")
        response = await self._request("POST", "/orders/cancel", json=payload)
        record = response.get("order") if isinstance(response, Mapping) else None
        if isinstance(record, Mapping):
            return record
        return response

    async def cancel_matching_exit_orders(
        self,
        *,
        symbol: str,
        account: str | None = None,
        side: str | None = None,
        contract_id: int | None = None,
        local_symbol: str | None = None,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """Cancel broker-side exit orders that match a hard close request."""

        payload: dict[str, Any] = {"symbol": symbol}
        if account:
            payload["account"] = account
        if side:
            payload["side"] = side
        if contract_id is not None:
            payload["contract_id"] = int(contract_id)
        if local_symbol:
            payload["local_symbol"] = local_symbol
        if reason:
            payload["reason"] = reason
        response = await self._request(
            "POST",
            "/orders/cancel_matching_exit_orders",
            json=payload,
        )
        return response

    async def modify_stop_order(
        self,
        *,
        id: int | None = None,
        ib_order_id: str | None = None,
        client_order_id: str | None = None,
        stop_price: float,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """Modify an active stop order through the downstream orders service."""

        payload: dict[str, Any] = {"stop_price": stop_price}
        if id is not None:
            payload["id"] = id
        if ib_order_id:
            payload["ib_order_id"] = ib_order_id
        if client_order_id:
            payload["client_order_id"] = client_order_id
        if reason:
            payload["reason"] = reason
        if not any(key in payload for key in ("id", "ib_order_id", "client_order_id")):
            raise OrdersClientResponseError(400, "order identifier is required")
        response = await self._request("POST", "/orders/modify_stop", json=payload)
        record = response.get("order") if isinstance(response, Mapping) else None
        if isinstance(record, Mapping):
            return record
        return response

    async def _find_order_by_command_id(self, command_id: str) -> Mapping[str, Any] | None:
        try:
            payload = await self.list_orders(
                {
                    "command_id": command_id,
                    "page": 1,
                    "page_size": 1,
                    "include_deleted": True,
                }
            )
        except OrdersClientError:
            return None
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            return None
        record = items[0]
        return record if isinstance(record, Mapping) else None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        await self._maybe_refresh_base_url(force=False)
        await self._wait_until_ready()
        params_payload = dict(params or {})
        json_payload = dict(json or {}) if json is not None else None
        method_name = method.upper()
        retry_attempts = self._max_retries if method_name in {"GET", "HEAD"} else 0
        try:
            response = await request_with_retry(
                send_request=lambda: self._send_request(
                    method,
                    path,
                    params=params,
                    json=json,
                ),
                refresh_base_url=lambda: self._maybe_refresh_base_url(force=True),
                retry_attempts=retry_attempts,
                retry_backoff=self._retry_backoff,
                retry_max_backoff=self._retry_max_backoff,
            )
        except httpx.RequestError as exc:  # pragma: no cover - network failure path
            self._log_request_failure(
                exc,
                method,
                path,
                params_payload,
                json_payload,
                retry_attempts,
            )
            raise OrdersClientUnavailable("Orders service request failed") from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise OrdersClientResponseError(response.status_code, detail)

        try:
            data = response.json()
        except ValueError as exc:
            raise OrdersClientResponseError(
                response.status_code, "Orders service returned invalid JSON",
            ) from exc

        if not isinstance(data, Mapping):
            raise OrdersClientResponseError(
                response.status_code, "Orders service response is not a JSON object",
            )
        return data

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> Any:
        try:
            payload = response.json()
        except ValueError:
            return response.text or None
        detail = payload.get("detail") if isinstance(payload, Mapping) else None
        return detail or payload

    def _log_request_failure(
        self,
        exc: httpx.RequestError,
        method: str,
        path: str,
        params: Mapping[str, Any],
        json_payload: Mapping[str, Any] | None,
        attempt: int,
    ) -> None:
        extra = {
            "orders_client.base_url": self._base_url,
            "orders_client.method": method,
            "orders_client.path": path,
            "orders_client.params": dict(params),
            "orders_client.headers": dict(self._headers),
            "orders_client.attempt": attempt + 1,
            "orders_client.max_attempts": self._max_retries + 1,
        }
        if json_payload is not None:
            extra["orders_client.json"] = dict(json_payload)
        LOGGER.warning(
            "Orders service request failed (%s)",
            exc.__class__.__name__,
            exc_info=exc,
            extra=extra,
        )

    @staticmethod
    def _normalize_base_url(base_url: str | None) -> str | None:
        if base_url is None:
            return None
        text = base_url.strip()
        if not text:
            return None
        return text.rstrip("/")

    async def _maybe_refresh_base_url(self, *, force: bool = False) -> None:
        resolver = self._base_url_resolver
        endpoint = self._resolver_endpoint
        if resolver is None and endpoint is None:
            return
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            endpoint = self._resolver_endpoint
            if resolver is None and endpoint is None:
                return
            resolved: str | None = None
            if endpoint is not None and hasattr(endpoint, "refresh") and hasattr(endpoint, "resolve"):
                try:
                    if force:
                        resolved = await endpoint.refresh(force=True)
                    else:
                        resolved = await endpoint.resolve()
                except Exception:
                    LOGGER.exception("Orders endpoint resolver failed")
                    resolved = None
            if resolved is None and resolver is not None:
                try:
                    resolved = await resolver()
                except Exception:
                    LOGGER.exception("Orders base URL resolver failed")
                    resolved = None
            normalized = self._normalize_base_url(resolved)
            if normalized and normalized != self._base_url:
                await self.aclose()
                self._base_url = normalized
                LOGGER.info("Orders client base URL updated to %s", normalized)

    async def is_ready(self) -> bool:
        try:
            await self._maybe_refresh_base_url(force=False)
            return await self._probe_ready()
        except Exception:
            return False

    async def _wait_until_ready(self) -> None:
        self._ready_until = await await_service_readiness(
            ready_until=self._ready_until,
            refresh_base_url=lambda: self._maybe_refresh_base_url(force=True),
            probe_ready=self._probe_ready,
            readiness_max_wait=self._readiness_max_wait,
            readiness_retry_backoff=self._readiness_retry_backoff,
            readiness_cache_ttl=self._readiness_cache_ttl,
            unavailable_error_factory=lambda: OrdersClientUnavailable("Orders service is not ready"),
        )

    async def _send_request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        client = await self._ensure_client()
        return await client.request(method, path, params=params, json=json)

    async def _probe_ready(self) -> bool:
        if not self._base_url:
            return False
        timeout_value = self._readiness_timeout
        timeout = httpx.Timeout(
            connect=timeout_value,
            read=timeout_value,
            write=timeout_value,
            pool=timeout_value,
        )
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=timeout,
                transport=self._transport,
            ) as probe:
                response = await probe.get("/healthz")
        except Exception:
            return False
        if response.status_code >= 500:
            return False
        try:
            payload = response.json()
        except ValueError:
            return False
        if not isinstance(payload, Mapping):
            return False
        return str(payload.get("status") or "").strip().lower() == "ok"

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is not None:
                return self._client
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                headers=dict(self._headers),
                transport=self._transport,
            )
            return self._client


RiskEvaluator = Callable[[str, OrderSubmissionRequest], Awaitable[RiskDecision]]
PositionProvider = Callable[..., float | Awaitable[float]]
SnapshotPositionLookup = Callable[
    [StrategyIdentifier | str | None, str], float | None
]
StrategyMetadataProvider = Callable[[BaseStrategy], Mapping[str, Any]]
ManualInterventionCallback = Callable[[Mapping[str, Any]], Awaitable[None] | None]
ExitIntentRecorder = Callable[[Mapping[str, Any]], Awaitable[None] | None]
StrategyRuntimeSimulationRecorder = Callable[[Mapping[str, Any]], Awaitable[None] | None]


class StrategyOrderExecutor:
    """Translate strategy signals into order submissions."""

    def __init__(
        self,
        client: AsyncOrdersClient,
        *,
        risk_manager: StrategyRiskManager | None = None,
        risk_evaluator: RiskEvaluator | None = None,
        metadata_provider: StrategyMetadataProvider | None = None,
        position_provider: PositionProvider | None = None,
        position_snapshot_lookup: SnapshotPositionLookup | None = None,
        event_publisher: PubSubChannel | None = None,
        redis_manager: RedisClientManager | None = None,
        feedback_repository: StrategyFeedbackRepository | None = None,
        news_trade_execution_repository: NewsTradeExecutionRepository | None = None,
        exit_position_epsilon: float = 1e-4,
        exit_intent_recorder: ExitIntentRecorder | None = None,
        strategy_runtime_simulation_recorder: StrategyRuntimeSimulationRecorder | None = None,
    ) -> None:
        self._client = client
        self._risk_manager = risk_manager
        self._risk_evaluator = risk_evaluator
        self._metadata_provider = metadata_provider or (lambda strategy: {})
        self._position_provider = position_provider
        self._snapshot_position_lookup = position_snapshot_lookup
        self._logger = LOGGER.getChild("StrategyOrderExecutor")
        self._event_publisher = event_publisher
        self._redis_manager = redis_manager
        self._feedback_repository = feedback_repository
        self._news_trade_execution_repository = news_trade_execution_repository
        self._exit_cooldown_seconds = 0.0
        self._reverse_signal_exit_cooldown_seconds = 0.0
        self._reverse_signal_min_hold_seconds = 0.0
        self._exit_position_epsilon = max(0.0, float(exit_position_epsilon or 0.0))
        self._exit_cooldown_cache: dict[str, datetime] = {}
        self._entry_submission_cache: dict[str, datetime] = {}
        self._exit_intent_recorder = exit_intent_recorder
        self._strategy_runtime_simulation_recorder = strategy_runtime_simulation_recorder

    @property
    def logger(self) -> logging.Logger:
        return self._logger

    async def handle_orders(
        self, strategy: BaseStrategy, orders: list[Mapping[str, Any]]
    ) -> None:
        if strategy.is_screener:
            self.logger.info(
                "Skipping order execution for screener strategy %s", strategy.name
            )
            return

        order_count = len(orders)
        if not order_count:
            self.logger.debug(
                "Received empty order batch for strategy %s", strategy.name
            )
            return
        self.logger.info(
            "Processing %d order(s) for strategy %s", order_count, strategy.name
        )
        for index, order in enumerate(orders, start=1):
            self.logger.debug(
                "Handling order %d/%d for %s: %s",
                index,
                order_count,
                strategy.name,
                order,
            )
            telemetry = getattr(strategy, "runtime_telemetry", None)
            strategy_identifier: StrategyIdentifier | None = None
            if telemetry is not None:
                strategy_identifier = _strategy_identifier(strategy)
            submission, submission_reason = self._build_submission(strategy, order)
            if submission is None:
                self.logger.debug(
                    "Skipping order %d/%d for %s after submission build returned None",
                    index,
                    order_count,
                    strategy.name,
                )
                await self._record_execution_result(
                    strategy,
                    order=order,
                    submission=None,
                    status="rejected",
                    reason=submission_reason or "invalid_submission",
                )
                record_submission = getattr(strategy, "_telemetry_record_order_submission", None)
                if callable(record_submission):
                    try:
                        record_submission(
                            "rejected",
                            reason=submission_reason or "invalid_submission",
                            order=order,
                        )
                    except Exception:
                        strategy.logger.debug(
                            "Failed to record invalid submission telemetry for %s",
                            strategy.name,
                        )
                continue

            permitted, risk_reason = await self._passes_risk(strategy, submission, order)
            if not permitted:
                self.logger.info(
                    "Order %d/%d for %s blocked by risk checks", index, order_count, strategy.name
                )
                await self._record_execution_result(
                    strategy,
                    order=order,
                    submission=submission,
                    status="rejected",
                    reason=risk_reason or "risk_blocked",
                )
                await self._record_news_trade_execution(
                    order,
                    status="rejected",
                    order_id=None,
                    reason=risk_reason or "risk_blocked",
                )
                continue

            simulation_decision = self._apply_strategy_runtime_simulation(
                strategy,
                submission=submission,
                order=order,
            )
            await self._record_strategy_runtime_simulation(
                strategy,
                submission=submission,
                order=order,
                decision=simulation_decision,
                order_status="blocked" if simulation_decision.action == "block" else "pre_submit",
            )
            if simulation_decision.action == "block":
                self.logger.info(
                    "Order %d/%d for %s blocked by strategy runtime simulation",
                    index,
                    order_count,
                    strategy.name,
                )
                await self._record_execution_result(
                    strategy,
                    order=order,
                    submission=submission,
                    status="rejected",
                    reason=simulation_decision.reason,
                )
                await self._record_news_trade_execution(
                    order,
                    status="rejected",
                    order_id=None,
                    reason=simulation_decision.reason,
                )
                continue

            order_metadata = _ensure_mapping(order.get("metadata")) or {}
            reason_value = str(order.get("reason") or order_metadata.get("reason") or "").lower()
            notes_value = order.get("notes") or order_metadata.get("notes")
            exit_intent_value = order.get("exit_intent") or order_metadata.get("exit_intent")
            exit_intent_flag = False
            if isinstance(exit_intent_value, str):
                exit_intent_flag = bool(exit_intent_value.strip())
            elif exit_intent_value is True:
                exit_intent_flag = True
            notes_exit_flag = (
                isinstance(notes_value, str) and "strategy_exit" in notes_value
            )
            close_position_flag = bool(
                order.get("close_position") is True
                or order_metadata.get("close_position") is True
                or order.get("reduce_only") is True
                or order_metadata.get("reduce_only") is True
                or "_exit_" in reason_value
                or notes_exit_flag
                or exit_intent_flag
            )
            runtime_mode = str(getattr(strategy, "runtime_mode", "") or "").strip().lower()
            if close_position_flag:
                if self._exit_intent_recorder is None:
                    self.logger.error(
                        "Risk exit intent recorder is unavailable; rejecting direct strategy exit order",
                        extra={
                            "event": "strategy.exit_intent.unavailable",
                            "strategy": strategy.name,
                            "symbol": submission.symbol,
                            "side": submission.side.value,
                            "quantity": submission.quantity,
                            "runtime_mode": runtime_mode,
                            "fallback": "reject",
                        },
                    )
                    await self._record_execution_result(
                        strategy,
                        order=order,
                        submission=submission,
                        status="rejected",
                        reason="risk_exit_intent_unavailable",
                    )
                    await self._record_news_trade_execution(
                        order,
                        status="rejected",
                        order_id=None,
                        reason="risk_exit_intent_unavailable",
                    )
                    continue
                else:
                    delegated = await self._delegate_exit_intent(
                        strategy,
                        order=order,
                        submission=submission,
                    )
                    if delegated:
                        record_submission = getattr(strategy, "_telemetry_record_order_submission", None)
                        if callable(record_submission):
                            try:
                                record_submission(
                                    "delegated",
                                    reason="risk_exit_intent",
                                    order=submission.as_payload(),
                                )
                            except Exception:
                                strategy.logger.debug(
                                    "Failed to record delegated submission telemetry for %s",
                                    strategy.name,
                                )
                        await self._record_execution_result(
                            strategy,
                            order=order,
                            submission=submission,
                            status="delegated",
                            reason="risk_exit_intent",
                        )
                        await self._record_news_trade_execution(
                            order,
                            status="delegated",
                            order_id=None,
                            reason="risk_exit_intent",
                        )
                        continue
                    self.logger.error(
                        "Failed to delegate exit intent to risk service; rejecting direct strategy exit order",
                        extra={
                            "event": "strategy.exit_intent.delegate_fallback",
                            "strategy": strategy.name,
                            "symbol": submission.symbol,
                            "side": submission.side.value,
                            "quantity": submission.quantity,
                            "runtime_mode": runtime_mode,
                            "fallback": "reject",
                        },
                    )
                    await self._record_execution_result(
                        strategy,
                        order=order,
                        submission=submission,
                        status="rejected",
                        reason="risk_exit_intent_delegate_failed",
                    )
                    await self._record_news_trade_execution(
                        order,
                        status="rejected",
                        order_id=None,
                        reason="risk_exit_intent_delegate_failed",
                    )
                    continue

            # Ensure strategy-origin notes are informative for UI rendering
            try:
                self._annotate_submission_notes(strategy, submission, order)
            except Exception:
                self.logger.debug(
                    "Failed to annotate submission notes for %s", strategy.name,
                )

            try:
                order_extra = {
                    "event": "strategy.order.submit",
                    "strategy": strategy.name,
                    "symbol": submission.symbol,
                    "side": submission.side.value,
                    "quantity": submission.quantity,
                    "order_type": submission.order_type.value,
                    "rule_id": submission.rule_id,
                }
                strategy.logger.info(
                    "Submitting order request",
                    extra={key: value for key, value in order_extra.items() if value is not None},
                )
                response = await self._client.submit_order(submission)
                if not close_position_flag:
                    await self._record_entry_submission(
                        strategy_id=strategy_identifier,
                        symbol=submission.symbol,
                    )
                await self._record_feedback_signal(strategy, submission, order, response)
            except OrdersClientError as exc:
                expected_rejection = _is_expected_order_rejection(exc)
                reason_text = _resolve_orders_error_reason(exc) or str(exc)
                if not expected_rejection and _is_backtest_strategy(strategy):
                    reason_hint = reason_text.lower()
                    if "exceeds limit" in reason_hint or "projected position" in reason_hint:
                        expected_rejection = True
                submit_event = (
                    "strategy.order.submit_rejected"
                    if expected_rejection
                    else "strategy.order.submit_failed"
                )
                log_extra = {
                    "event": submit_event,
                    "strategy": strategy.name,
                    "symbol": submission.symbol,
                    "side": submission.side.value,
                    "quantity": submission.quantity,
                    "order_type": submission.order_type.value,
                    "rule_id": submission.rule_id,
                    "error": reason_text,
                }
                if expected_rejection:
                    strategy.logger.info(
                        "Order submission rejected for strategy %s",
                        strategy.name,
                        extra=log_extra,
                    )
                else:
                    strategy.logger.exception(
                        "Failed to submit order for strategy %s",
                        strategy.name,
                        extra=log_extra,
                    )
                record_block = getattr(strategy, "_record_order_block", None)
                if callable(record_block):
                    try:
                        record_block(
                            "submit_rejected" if expected_rejection else "submit_failed",
                            message=reason_text,
                            details={"order": submission.as_payload()},
                        )
                    except Exception:
                        strategy.logger.debug(
                            "Failed to record submit failure for strategy %s",
                            strategy.name,
                        )
                if telemetry is not None:
                    submission_payload = submission.as_payload()
                    failure_details: dict[str, Any] = {
                        "order": submission_payload,
                        "error": reason_text,
                        "exception": exc.__class__.__name__,
                    }
                    event_id = self._telemetry_event_id_from_submission(submission)
                    if event_id is not None:
                        failure_details["event_id"] = f"submit_failed:{event_id}"
                    self._log_telemetry_event(
                        strategy,
                        submit_event,
                        level="WARN",
                        tone="warning",
                        details=failure_details,
                        telemetry=telemetry,
                        strategy_id=strategy_identifier,
                    )
                publisher = getattr(self, "_event_publisher", None)
                if publisher is not None:
                    try:
                        payload = {
                            "event": submit_event,
                            "strategy": strategy.name,
                            "strategy_id": strategy_identifier,
                            "symbol": submission.symbol,
                            "side": submission.side.value,
                            "quantity": submission.quantity,
                            "order_type": submission.order_type.value,
                            "rule_id": submission.rule_id,
                            "error": reason_text,
                            "created_at": datetime.now(timezone.utc).isoformat(),
                            "order": submission.as_payload(),
                        }
                        loop = None
                        try:
                            loop = asyncio.get_running_loop()
                        except RuntimeError:
                            loop = None
                        if loop is not None:
                            loop.create_task(publisher.publish("strategy.status", payload))
                        else:
                            try:
                                asyncio.run(publisher.publish("strategy.status", payload))
                            except Exception:
                                pass
                    except Exception:
                        strategy.logger.debug(
                            "Failed to publish submit failure for strategy %s",
                            strategy.name,
                            exc_info=True,
                        )
                await self._record_execution_result(
                    strategy,
                    order=order,
                    submission=submission,
                    status="rejected" if expected_rejection else "failed",
                    reason=reason_text,
                )
                record_submission = getattr(strategy, "_telemetry_record_order_submission", None)
                if callable(record_submission):
                    try:
                        record_submission(
                            "rejected" if expected_rejection else "failed",
                            reason=reason_text,
                            order=submission.as_payload(),
                        )
                    except Exception:
                        strategy.logger.debug(
                            "Failed to record submission telemetry for %s",
                            strategy.name,
                        )
                await self._record_news_trade_execution(
                    order,
                    status="rejected" if expected_rejection else "failed",
                    order_id=None,
                    reason=reason_text,
                )
            else:
                response_extra = {
                    "event": "strategy.order.submitted",
                    "strategy": strategy.name,
                    "symbol": submission.symbol,
                    "side": submission.side.value,
                    "quantity": submission.quantity,
                    "order_type": submission.order_type.value,
                    "rule_id": submission.rule_id,
                    "order_id": response.get("id"),
                    "status": response.get("status"),
                }
                strategy.logger.info(
                    "Order submitted successfully",
                    extra={key: value for key, value in response_extra.items() if value is not None},
                )
                if telemetry is not None:
                    response_payload = dict(response)
                    submission_payload = submission.as_payload()
                    success_details: dict[str, Any] = {
                        "order": submission_payload,
                        "response": response_payload,
                    }
                    event_id = self._telemetry_event_id_from_submission(
                        submission, response_payload
                    )
                    if event_id is not None:
                        success_details["event_id"] = f"submitted:{event_id}"
                    self._log_telemetry_event(
                        strategy,
                        "strategy.order.submitted",
                        level="INFO",
                        tone="positive",
                        details=success_details,
                        telemetry=telemetry,
                        strategy_id=strategy_identifier,
                    )
                await self._record_news_trade_execution(
                    order,
                    status="submitted",
                    order_id=_coerce_optional_int(response.get("id")),
                    reason=None,
                )
                record_submission = getattr(strategy, "_telemetry_record_order_submission", None)
                if callable(record_submission):
                    try:
                        record_submission(
                            "submitted",
                            reason=None,
                            order=submission.as_payload(),
                            response=response,
                        )
                    except Exception:
                        strategy.logger.debug(
                            "Failed to record submission telemetry for %s",
                            strategy.name,
                        )

    async def _delegate_exit_intent(
        self,
        strategy: BaseStrategy,
        *,
        order: Mapping[str, Any],
        submission: OrderSubmissionRequest,
    ) -> bool:
        recorder = self._exit_intent_recorder
        if recorder is None:
            return False
        submission_payload = submission.raw_payload if isinstance(submission.raw_payload, Mapping) else {}
        submission_metadata = _ensure_mapping(submission_payload.get("metadata")) or {}
        order_metadata = _ensure_mapping(order.get("metadata")) or {}
        metadata = {
            **dict(order_metadata),
            **dict(submission_metadata),
        }
        strategy_type = getattr(strategy, "strategy_type", None)
        if isinstance(strategy_type, str) and strategy_type.strip():
            metadata.setdefault("strategy_type", strategy_type.strip())
        if isinstance(strategy.name, str) and strategy.name.strip():
            metadata.setdefault("strategy_name", strategy.name.strip())
        strategy_identifier = normalize_strategy_identifier(getattr(strategy, "identifier", None))
        owner_identifier = (
            strategy_identifier if strategy_identifier is not None else strategy.name.strip()
        )
        metadata.setdefault("origin_strategy_id", str(owner_identifier))
        metadata.setdefault("origin_strategy_name", strategy.name.strip())
        metadata.setdefault("origin_metrics_owner_id", str(owner_identifier))
        payload: dict[str, Any] = {
            "symbol": submission.symbol,
            "strategy_id": strategy_identifier if strategy_identifier is not None else strategy.name,
            "action": str(metadata.get("exit_intent") or "close_position"),
            "side": submission.side.value,
            "quantity": float(submission.quantity),
            "reason": order.get("reason"),
            "metadata": dict(metadata),
        }
        try:
            result = recorder(payload)
            if inspect.isawaitable(result):
                await result
        except Exception:
            self._logger.exception(
                "Failed to delegate exit intent to risk service; fallback to direct order",
                extra={
                    "event": "strategy.exit_intent.delegate_failed",
                    "strategy": strategy.name,
                    "symbol": submission.symbol,
                    "action": payload["action"],
                },
            )
            return False
        self._logger.info(
            "Delegated exit intent to risk service",
            extra={
                "event": "strategy.exit_intent.delegated",
                "strategy": strategy.name,
                "symbol": submission.symbol,
                "action": payload["action"],
                "quantity": submission.quantity,
            },
        )
        return True

    async def _record_feedback_signal(
        self,
        strategy: BaseStrategy,
        submission: OrderSubmissionRequest,
        order: Mapping[str, Any],
        response: Mapping[str, Any],
    ) -> None:
        repository = self._feedback_repository
        if repository is None:
            return
        metadata = _ensure_mapping(order.get("metadata")) or {}
        metadata.setdefault("execution_status", "submitted")
        prediction_probability = _coerce_float(metadata.get("probability"))
        policy_score = _coerce_float(metadata.get("policy_score"))
        news_confidence = _coerce_float(metadata.get("news_confidence"))
        model_version = metadata.get("model_version")
        if not isinstance(model_version, str):
            model_version = None
        order_id = _coerce_optional_int(response.get("id"))
        strategy_identifier = _strategy_identifier(strategy)
        resolved_strategy_id = (
            strategy_identifier if isinstance(strategy_identifier, int) else None
        )
        strategy_name = submission.strategy_name or strategy.name
        try:
            await repository.record_signal(
                strategy_id=resolved_strategy_id,
                strategy_name=str(strategy_name) if strategy_name else None,
                order_id=order_id,
                symbol=submission.symbol,
                side=submission.side.value,
                model_version=model_version,
                prediction_probability=prediction_probability,
                policy_score=policy_score,
                news_confidence=news_confidence,
                signal_payload=metadata or None,
            )
        except Exception:  # pragma: no cover - feedback is best-effort
            self._logger.debug(
                "Failed to persist strategy feedback for %s", strategy.name, exc_info=True
            )

    async def _record_execution_result(
        self,
        strategy: BaseStrategy,
        *,
        order: Mapping[str, Any],
        submission: OrderSubmissionRequest | None,
        status: str,
        reason: str | None,
    ) -> None:
        repository = self._feedback_repository
        if repository is None:
            return
        metadata = _ensure_mapping(order.get("metadata")) or {}
        metadata["execution_status"] = status
        if reason:
            metadata["execution_reason"] = reason
        side_value: str | None = None
        symbol_value: str | None = None
        if submission is not None:
            side_value = submission.side.value if submission.side is not None else None
            symbol_value = submission.symbol
        else:
            side_raw = order.get("side")
            if isinstance(side_raw, str) and side_raw.strip():
                side_value = side_raw.strip().upper()
            symbol_raw = order.get("symbol")
            if isinstance(symbol_raw, str) and symbol_raw.strip():
                symbol_value = symbol_raw.strip().upper()
        strategy_identifier = _strategy_identifier(strategy)
        resolved_strategy_id = (
            strategy_identifier if isinstance(strategy_identifier, int) else None
        )
        strategy_name = getattr(strategy, "name", None)
        try:
            await repository.record_signal(
                strategy_id=resolved_strategy_id,
                strategy_name=str(strategy_name) if strategy_name else None,
                order_id=None,
                symbol=symbol_value,
                side=side_value,
                model_version=None,
                prediction_probability=None,
                policy_score=None,
                news_confidence=None,
                signal_payload=metadata or None,
            )
        except Exception:  # pragma: no cover - feedback is best-effort
            self._logger.debug(
                "Failed to persist execution result for %s", strategy.name, exc_info=True
            )

    async def _record_news_trade_execution(
        self,
        order: Mapping[str, Any],
        *,
        status: str,
        order_id: int | None,
        reason: str | None,
    ) -> None:
        repository = self._news_trade_execution_repository
        if repository is None:
            return
        metadata = _ensure_mapping(order.get("metadata")) or {}
        signal_type = metadata.get("signal_type")
        signal_id = _extract_signal_id(metadata)
        if signal_id is None and signal_type != "news_signal":
            return
        if signal_id is None:
            self._logger.debug(
                "Skipping news trade execution record due to missing signal_id"
            )
            return
        try:
            await repository.record_execution(
                signal_id=str(signal_id),
                status=status,
                order_id=order_id,
                reason=reason,
                filled_qty=None,
                filled_price=None,
            )
        except Exception:  # pragma: no cover - best effort
            self._logger.debug(
                "Failed to persist news trade execution record", exc_info=True
            )

    def _is_exit_intent(
        self,
        order: Mapping[str, Any],
        submission: OrderSubmissionRequest,
        *,
        current_position: float,
        position_available: bool,
    ) -> bool:
        if order.get("close_position") is True:
            return True
        if _get_metadata_value(order, "close_position") is True:
            return True
        reason = order.get("reason") or _get_metadata_value(order, "reason")
        if isinstance(reason, str) and "_exit_" in reason:
            return True
        exit_intent = order.get("exit_intent") or _get_metadata_value(order, "exit_intent")
        if isinstance(exit_intent, str) and exit_intent.strip():
            return True
        if exit_intent is True:
            return True
        notes = order.get("notes") or _get_metadata_value(order, "notes")
        if isinstance(notes, str) and "strategy_exit" in notes:
            return True
        return False

    def _infer_reverse_signal_exit_intent(
        self,
        strategy: BaseStrategy,
        order: Mapping[str, Any],
        submission: OrderSubmissionRequest,
        *,
        current_position: float,
        position_available: bool,
    ) -> str | None:
        if not position_available:
            return None
        if abs(current_position) <= self._exit_position_epsilon:
            return None
        existing_intent = order.get("exit_intent") or _get_metadata_value(order, "exit_intent")
        if existing_intent:
            return None
        if order.get("close_position") is True or _get_metadata_value(order, "close_position") is True:
            return None
        strategy_type = str(getattr(strategy, "strategy_type", "") or "").strip().lower()
        signal_source = str(_get_metadata_value(order, "signal_source") or "").strip().lower()
        if strategy_type != "stage_graph_spec" and signal_source != "stage_graph_spec":
            return None
        side = submission.side
        if side == OrderSide.BUY and current_position < -self._exit_position_epsilon:
            return "reverse_signal"
        if side == OrderSide.SELL and current_position > self._exit_position_epsilon:
            return "reverse_signal"
        return None

    def _exit_cooldown_key(self, strategy_id: StrategyIdentifier | None, symbol: str) -> str:
        identifier = normalize_strategy_identifier(strategy_id)
        if identifier is None:
            identifier = str(strategy_id or "unknown")
        return f"strategy.exit.cooldown:{identifier}:{symbol}"

    def _entry_submission_key(self, strategy_id: StrategyIdentifier | None, symbol: str) -> str:
        identifier = normalize_strategy_identifier(strategy_id)
        if identifier is None:
            identifier = str(strategy_id or "unknown")
        return f"strategy.entry.last:{identifier}:{symbol}"

    async def _acquire_exit_cooldown(
        self,
        *,
        strategy_id: StrategyIdentifier | None,
        symbol: str,
        cooldown_seconds: float | None = None,
    ) -> tuple[bool, str]:
        cooldown = (
            max(0.0, float(cooldown_seconds))
            if cooldown_seconds is not None
            else self._exit_cooldown_seconds
        )
        if cooldown <= 0:
            return True, "disabled"
        key = self._exit_cooldown_key(strategy_id, symbol)
        now = datetime.now(timezone.utc)
        redis_manager = self._redis_manager
        if redis_manager is not None:
            try:
                client = await redis_manager.get_client()
                acquired = await client.set(
                    key,
                    now.isoformat(),
                    nx=True,
                    ex=int(cooldown),
                )
                if acquired:
                    return True, "redis"
                return False, "redis"
            except Exception:
                pass
        last = self._exit_cooldown_cache.get(key)
        if last is not None:
            cooldown_decision = risk_runtime.evaluate_runtime_risk_rule(
                {
                    "ruleId": "strategy.orders_client.exit_cooldown_active",
                    "type": "cooldown_after_order",
                    "params": {
                        "cooldownSeconds": cooldown,
                        "sideAware": False,
                    },
                },
                scope="order",
                signal={
                    "timestamp": now,
                    "symbol": symbol,
                },
                last_order_by_key={symbol.strip().upper(): last},
            )
            if cooldown_decision is not None and cooldown_decision.get("decision") == "block":
                return False, "memory"
        self._exit_cooldown_cache[key] = now
        return True, "memory"

    async def _record_entry_submission(
        self,
        *,
        strategy_id: StrategyIdentifier | None,
        symbol: str,
    ) -> None:
        key = self._entry_submission_key(strategy_id, symbol)
        now = datetime.now(timezone.utc)
        self._entry_submission_cache[key] = now
        redis_manager = self._redis_manager
        if redis_manager is not None:
            with suppress(Exception):
                client = await redis_manager.get_client()
                await client.set(key, now.isoformat())

    async def _seconds_since_last_entry(
        self,
        *,
        strategy_id: StrategyIdentifier | None,
        symbol: str,
    ) -> float | None:
        key = self._entry_submission_key(strategy_id, symbol)
        now = datetime.now(timezone.utc)
        redis_manager = self._redis_manager
        if redis_manager is not None:
            try:
                client = await redis_manager.get_client()
                raw = await client.get(key)
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="ignore")
                if isinstance(raw, str) and raw.strip():
                    parsed = datetime.fromisoformat(raw.strip())
                    return max(0.0, (now - parsed).total_seconds())
            except Exception:
                pass
        last = self._entry_submission_cache.get(key)
        if last is None:
            return None
        return max(0.0, (now - last).total_seconds())

    async def _passes_risk(
        self,
        strategy: BaseStrategy,
        submission: OrderSubmissionRequest,
        order: Mapping[str, Any],
    ) -> tuple[bool, str | None]:
        self.logger.info(
            "Evaluating risk for strategy %s order: %s",
            strategy.name,
            order,
        )
        permitted = True
        reason: str | None = None

        risk_manager = self._risk_manager
        state: Mapping[str, Any] | None = None
        current_position = 0.0
        realized: float | None = None
        unrealized: float | None = None
        strategy_key = _strategy_identifier(strategy)
        strategy_name = getattr(strategy, "name", None)
        strategy_risk_metadata: dict[str, Any] | None = None
        risk_engine_metadata: dict[str, Any] | None = None

        metrics_owner_identifier = normalize_strategy_identifier(
            getattr(submission, "metrics_owner_id", None)
        )
        if metrics_owner_identifier is None:
            owner_candidate = order.get("metrics_owner_id")
            if owner_candidate is None:
                owner_candidate = _get_metadata_value(order, "metrics_owner_id")
            metrics_owner_identifier = normalize_strategy_identifier(owner_candidate)

        floating_loss: float | None = None
        loss_duration: float | None = None
        position_source: str | None = None
        position_available = False
        position_unavailable = False
        fallback_position_source: str | None = None
        unavailable_details: dict[str, Any] | None = None
        risk_state_position: float | None = None

        def _is_less_conservative_than_risk_state(candidate: float) -> bool:
            if risk_state_position is None:
                return False
            state_abs = abs(float(risk_state_position))
            if state_abs <= self._exit_position_epsilon:
                return False
            return abs(float(candidate)) + self._exit_position_epsilon < state_abs

        if risk_manager is not None:
            state = risk_manager.current_state(strategy_key)
            if (
                state is None
                and metrics_owner_identifier is not None
                and metrics_owner_identifier != strategy_key
            ):
                state = risk_manager.current_state(metrics_owner_identifier)
            if state is not None:
                try:
                    current_position = float(state.get("net_position", 0.0) or 0.0)
                except (TypeError, ValueError):
                    current_position = 0.0
                realized = _coerce_float(state.get("realized_pnl"))
                unrealized = _coerce_float(state.get("unrealized_pnl"))
                floating_loss = _coerce_float(state.get("unrealized_pnl"))
                risk_state_position = current_position
                if floating_loss is not None:
                    floating_loss = min(floating_loss, 0.0)
                loss_duration = _coerce_float(state.get("loss_duration"))
                if loss_duration is None:
                    started_raw = state.get("loss_breach_started_at")
                    started_at: datetime | None = None
                    if isinstance(started_raw, str):
                        with suppress(ValueError):
                            started_at = datetime.fromisoformat(started_raw)
                    if isinstance(started_raw, datetime):
                        started_at = started_raw
                    if started_at is not None:
                        loss_duration = max(
                            (datetime.now(timezone.utc) - started_at).total_seconds(),
                            0.0,
                        )

        snapshot_lookup = self._snapshot_position_lookup
        if snapshot_lookup is not None:
            lookup_candidates: list[tuple[StrategyIdentifier | str | None, str]] = [
                (strategy_key, submission.symbol)
            ]
            if (
                metrics_owner_identifier is not None
                and metrics_owner_identifier not in {strategy_key, strategy_name}
            ):
                lookup_candidates.append((metrics_owner_identifier, submission.symbol))
            if strategy_name is not None and strategy_name != strategy_key:
                lookup_candidates.append((strategy_name, submission.symbol))
            lookup_candidates.append((None, submission.symbol))
            for candidate_key, candidate_symbol in lookup_candidates:
                try:
                    snapshot_value = snapshot_lookup(candidate_key, candidate_symbol)
                except Exception:  # pragma: no cover - defensive logging only
                    LOGGER.exception(
                        "Snapshot position lookup failed for %s on %s",
                        strategy_name or strategy_key,
                        candidate_symbol,
                    )
                    continue
                if snapshot_value is not None:
                    try:
                        snapshot_position = float(snapshot_value)
                    except (TypeError, ValueError):  # pragma: no cover - defensive logging
                        LOGGER.exception(
                            "Snapshot position lookup returned non-numeric value for %s on %s",
                            strategy_name or strategy_key,
                            candidate_symbol,
                        )
                        continue
                    if _is_less_conservative_than_risk_state(snapshot_position):
                        if not _is_backtest_strategy(strategy):
                            self.logger.warning(
                                "Ignoring account snapshot position for %s on %s because it underestimates open exposure",
                                strategy_name or strategy_key,
                                candidate_symbol,
                            )
                        continue
                    current_position = snapshot_position
                    position_source = "account_snapshot"
                    position_available = True
                    break

        provider = self._position_provider
        if provider is not None and position_source != "account_snapshot":
            async def _resolve_position(*call_args: Any) -> float:
                result = provider(*call_args)
                if inspect.isawaitable(result):
                    result = await result
                return float(result)

            try:
                provider_position = await _resolve_position(strategy_key, submission.symbol)
                if _is_less_conservative_than_risk_state(provider_position):
                    current_position = float(risk_state_position or 0.0)
                    position_source = "risk_state"
                else:
                    current_position = provider_position
                    position_source = "position_provider"
                position_available = True
            except TypeError:
                fallback_args = []
                if strategy_name is not None and strategy_name != strategy_key:
                    fallback_args.append((strategy_name, submission.symbol))
                fallback_args.append((submission.symbol,))
                for args in fallback_args:
                    try:
                        provider_position = await _resolve_position(*args)
                        if _is_less_conservative_than_risk_state(provider_position):
                            current_position = float(risk_state_position or 0.0)
                            position_source = "risk_state"
                        else:
                            current_position = provider_position
                            position_source = "position_provider"
                        position_available = True
                        break
                    except Exception:  # pragma: no cover - defensive logging only
                        LOGGER.exception(
                            "Position provider failed for %s on %s",
                            strategy_name or strategy_key,
                            submission.symbol,
                        )
            except Exception:  # pragma: no cover - defensive logging only
                        LOGGER.exception(
                            "Position provider failed for %s on %s",
                            strategy_name or strategy_key,
                            submission.symbol,
                        )

        if not position_available and state is not None:
            if state.get("net_position") is not None:
                fallback_position_source = "risk_state"

        if not position_available:
            position_unavailable = True
            position_source = "unavailable"
            unavailable_details = {
                "symbol": submission.symbol,
                "position_source": position_source,
                "current_position": current_position,
            }
            try:
                unavailable_details["quantity"] = float(submission.quantity)
            except (TypeError, ValueError):
                pass
            if fallback_position_source is not None:
                unavailable_details["fallback_position_source"] = fallback_position_source

        exit_guard_blocked = False
        exit_guard_metadata: dict[str, Any] | None = None
        inferred_exit_intent = self._infer_reverse_signal_exit_intent(
            strategy,
            order,
            submission,
            current_position=current_position,
            position_available=position_available,
        )
        if inferred_exit_intent and isinstance(order, MutableMapping):
            metadata = _ensure_mapping(order.get("metadata")) or {}
            metadata["exit_intent"] = inferred_exit_intent
            order["metadata"] = metadata
        exit_intent = self._is_exit_intent(
            order,
            submission,
            current_position=current_position,
            position_available=position_available,
        )
        requested_exit_intent = _get_metadata_value(order, "exit_intent")
        if not isinstance(requested_exit_intent, str) or not requested_exit_intent.strip():
            requested_exit_intent = order.get("reason")
        requested_exit_intent = (
            requested_exit_intent.strip().lower()
            if isinstance(requested_exit_intent, str)
            else None
        )
        if exit_intent and position_available:
            if abs(current_position) <= self._exit_position_epsilon:
                permitted = False
                reason = EXIT_FLAT_POSITION_MESSAGE.format(symbol=submission.symbol)
                exit_guard_blocked = True
                exit_guard_metadata = {
                    "permitted": False,
                    "reason": reason,
                    "evaluations": [
                        {
                            "code": EXIT_FLAT_POSITION_CODE,
                            "passed": False,
                            "message": reason,
                            "current_value": current_position,
                            "threshold": self._exit_position_epsilon,
                            "details": {
                                "symbol": submission.symbol,
                                "position_source": position_source,
                            },
                        }
                    ],
                    "violations": [
                        {
                            "code": EXIT_FLAT_POSITION_CODE,
                            "message": reason,
                        }
                    ],
                }
            else:
                cooldown_seconds = self._exit_cooldown_seconds
                if requested_exit_intent == "reverse_signal":
                    cooldown_seconds = max(
                        cooldown_seconds,
                        self._reverse_signal_exit_cooldown_seconds,
                    )
                allowed, dedup_source = await self._acquire_exit_cooldown(
                    strategy_id=strategy_key,
                    symbol=submission.symbol,
                    cooldown_seconds=cooldown_seconds,
                )
                if not allowed:
                    permitted = False
                    reason = EXIT_COOLDOWN_MESSAGE.format(
                        symbol=submission.symbol,
                        cooldown=cooldown_seconds,
                    )
                    exit_guard_blocked = True
                    exit_guard_metadata = {
                        "permitted": False,
                        "reason": reason,
                        "evaluations": [
                            {
                                "code": EXIT_COOLDOWN_CODE,
                                "passed": False,
                                "message": reason,
                                "current_value": None,
                                "threshold": cooldown_seconds,
                                "details": {
                                    "symbol": submission.symbol,
                                    "dedup": dedup_source,
                                },
                            }
                        ],
                        "violations": [
                            {
                                "code": EXIT_COOLDOWN_CODE,
                                "message": reason,
                            }
                        ],
                    }
                elif (
                    requested_exit_intent == "reverse_signal"
                    and self._reverse_signal_min_hold_seconds > 0
                ):
                    held_for_seconds = await self._seconds_since_last_entry(
                        strategy_id=strategy_key,
                        symbol=submission.symbol,
                    )
                    if (
                        held_for_seconds is not None
                        and held_for_seconds < self._reverse_signal_min_hold_seconds
                    ):
                        permitted = False
                        reason = EXIT_REVERSE_MIN_HOLD_MESSAGE.format(
                            symbol=submission.symbol,
                            min_hold=self._reverse_signal_min_hold_seconds,
                        )
                        exit_guard_blocked = True
                        exit_guard_metadata = {
                            "permitted": False,
                            "reason": reason,
                            "evaluations": [
                                {
                                    "code": EXIT_REVERSE_MIN_HOLD_CODE,
                                    "passed": False,
                                    "message": reason,
                                    "current_value": held_for_seconds,
                                    "threshold": self._reverse_signal_min_hold_seconds,
                                    "details": {
                                        "symbol": submission.symbol,
                                        "intent": requested_exit_intent,
                                    },
                                }
                            ],
                            "violations": [
                                {
                                    "code": EXIT_REVERSE_MIN_HOLD_CODE,
                                    "message": reason,
                                }
                            ],
                        }

        if exit_guard_blocked:
            strategy_risk_metadata = exit_guard_metadata

        evaluator = self._risk_evaluator

        if not exit_guard_blocked and not exit_intent and risk_manager is not None:
            request = StrategyOrderRequest(
                symbol=submission.symbol,
                side=submission.side,
                quantity=submission.quantity,
                current_position=current_position,
                realized_pnl=realized,
                unrealized_pnl=unrealized,
                floating_loss=floating_loss,
                loss_duration=loss_duration,
                position_source=position_source,
            )
            decision: StrategyRiskDecision = risk_manager.assess_order(
                strategy_key, request
            )
            strategy_risk_metadata = self._serialize_strategy_risk_decision(decision)
            if not decision.permitted:
                permitted = False
                reason = decision.reason

        if evaluator is None and not exit_guard_blocked:
            if exit_intent:
                pass
            elif risk_manager is None and position_unavailable:
                reason = (
                    ACCOUNT_POSITION_UNAVAILABLE_MESSAGE.format(symbol=submission.symbol)
                )
                permitted = False
                evaluation_payload: dict[str, Any] = {
                    "code": ACCOUNT_POSITION_UNAVAILABLE_CODE,
                    "passed": False,
                    "message": reason,
                    "current_value": None,
                    "threshold": None,
                }
                if unavailable_details:
                    evaluation_payload["details"] = dict(unavailable_details)
                strategy_risk_metadata = {
                    "permitted": False,
                    "reason": reason,
                    "evaluations": [evaluation_payload],
                    "violations": [
                        {
                            "code": ACCOUNT_POSITION_UNAVAILABLE_CODE,
                            "message": reason,
                        }
                    ],
                }
            elif risk_manager is None:
                permitted = False
                reason = "risk_evaluator_unavailable"
                strategy_risk_metadata = {
                    "permitted": False,
                    "reason": reason,
                    "evaluations": [
                        {
                            "code": "RISK_EVALUATOR_UNAVAILABLE",
                            "passed": False,
                            "message": reason,
                            "current_value": None,
                            "threshold": None,
                        }
                    ],
                    "violations": [
                        {
                            "code": "RISK_EVALUATOR_UNAVAILABLE",
                            "message": reason,
                        }
                    ],
                }

        if (
            evaluator is None
            and not exit_guard_blocked
            and not exit_intent
            and permitted
            and risk_manager is None
        ):
            permitted = False
            reason = "risk_evaluator_unavailable"
            strategy_risk_metadata = {
                "permitted": False,
                "reason": reason,
                "evaluations": [
                    {
                        "code": "RISK_EVALUATOR_UNAVAILABLE",
                        "passed": False,
                        "message": reason,
                        "current_value": None,
                        "threshold": None,
                    }
                ],
                "violations": [
                    {
                        "code": "RISK_EVALUATOR_UNAVAILABLE",
                        "message": reason,
                    }
                ],
            }

        unavailable_reason: str | None = None
        if evaluator is None and not exit_guard_blocked and position_unavailable and not exit_intent:
            unavailable_reason = ACCOUNT_POSITION_UNAVAILABLE_MESSAGE.format(
                symbol=submission.symbol
            )
            if reason is None:
                reason = unavailable_reason
        if (
            evaluator is None
            and not exit_guard_blocked
            and position_unavailable
            and permitted
            and not exit_intent
        ):
            permitted = False
            if reason is None:
                reason = unavailable_reason
            if strategy_risk_metadata is None:
                evaluation_payload = {
                    "code": ACCOUNT_POSITION_UNAVAILABLE_CODE,
                    "passed": False,
                    "message": reason,
                    "current_value": None,
                    "threshold": None,
                }
                if unavailable_details:
                    evaluation_payload["details"] = dict(unavailable_details)
                strategy_risk_metadata = {
                    "permitted": False,
                    "reason": reason,
                    "evaluations": [evaluation_payload],
                    "violations": [
                        {
                            "code": ACCOUNT_POSITION_UNAVAILABLE_CODE,
                            "message": reason,
                        }
                    ],
                }

        if evaluator is not None:
            raw_payload = submission.raw_payload
            if raw_payload is None:
                raw_payload = {}
            elif not isinstance(raw_payload, MutableMapping):
                raw_payload = dict(raw_payload)
            if inferred_exit_intent:
                raw_metadata = _ensure_mapping(raw_payload.get("metadata")) or {}
                raw_metadata["exit_intent"] = inferred_exit_intent
                raw_payload["metadata"] = raw_metadata
            if position_unavailable:
                raw_payload["current_position"] = None
            else:
                raw_payload.setdefault("current_position", current_position)
            raw_payload.setdefault("position_source", position_source)
            account_equity = order.get("account_equity") or _get_metadata_value(order, "account_equity")
            if account_equity is None:
                account_equity = getattr(strategy, "account_equity", None)
            if account_equity is not None:
                try:
                    raw_payload.setdefault("account_equity", float(account_equity))
                except (TypeError, ValueError):
                    pass
            if raw_payload is not submission.raw_payload:
                submission.raw_payload = raw_payload

        if not exit_guard_blocked and permitted and evaluator is not None:
            try:
                decision = await evaluator(str(strategy_key), submission)
            except Exception as exc:  # pragma: no cover - network/remote error path
                LOGGER.warning(
                    "Risk evaluation failed for %s: %s",
                    strategy_name or strategy_key,
                    exc,
                )
                permitted = False
                reason = "Risk service unavailable during order evaluation"
                risk_engine_metadata = {
                    "permitted": False,
                    "reason": reason,
                    "events": [],
                }
            else:
                permitted = getattr(decision, "permitted", bool(decision))
                reason = getattr(decision, "reason", reason)
                risk_engine_metadata = self._serialize_risk_engine_decision(decision)

        self.logger.info(
            "Risk evaluation result for %s: permitted=%s reason=%s position=%s",
            strategy.name,
            permitted,
            reason,
            current_position,
        )
        # Emit a structured risk evaluation event for UI risk logs
        risk_checks: dict[str, Any] = {}
        if strategy_risk_metadata is not None:
            risk_checks["strategy_risk_manager"] = strategy_risk_metadata
        if risk_engine_metadata is not None:
            risk_checks["risk_engine"] = risk_engine_metadata
        if risk_checks:
            self._attach_spec_risk_note_metadata(submission, risk_checks)
        try:
            self._log_risk_evaluation(
                strategy,
                permitted,
                reason,
                order,
                current_position,
                risk_checks,
                position_source,
            )
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to emit structured risk evaluation event for %s", strategy.name)
        record_risk_outcome = getattr(strategy, "_telemetry_record_risk_outcome", None)
        if callable(record_risk_outcome):
            try:
                record_risk_outcome(
                    permitted=permitted,
                    reason=reason,
                    order=order,
                )
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception("Failed to record risk telemetry for %s", strategy.name)
        if not permitted:
            self._log_violation(
                strategy,
                reason,
                order,
                current_position,
                risk_checks,
            )
            return False, reason
        return True, reason

    def _attach_spec_risk_note_metadata(
        self,
        submission: OrderSubmissionRequest,
        risk_checks: Mapping[str, Any],
    ) -> None:
        if not self._submission_has_spec_context(submission, risk_checks):
            return
        summary = self._build_risk_summary(risk_checks)
        if not summary or summary == "No risk evaluation metadata returned":
            return
        raw_payload = submission.raw_payload
        if raw_payload is None:
            raw_payload = {}
        elif not isinstance(raw_payload, MutableMapping):
            raw_payload = dict(raw_payload)
        metadata = _ensure_mapping(raw_payload.get("metadata")) or {}
        metadata["spec_risk_notes"] = f"Spec rules: {summary}"
        raw_payload["metadata"] = metadata
        submission.raw_payload = raw_payload

    @staticmethod
    def _submission_has_spec_context(
        submission: OrderSubmissionRequest,
        risk_checks: Mapping[str, Any],
    ) -> bool:
        if any(
            str(getattr(submission, attr, "") or "").strip()
            for attr in ("workflow_id", "spec_hash", "decision_trace_id")
        ):
            return True
        raw_payload = submission.raw_payload if isinstance(submission.raw_payload, Mapping) else {}
        metadata = _ensure_mapping(raw_payload.get("metadata")) or {}
        if any(str(metadata.get(key) or "").strip() for key in ("workflow_id", "workflowId", "spec_hash", "specHash")):
            return True
        for source_metadata in risk_checks.values():
            if not isinstance(source_metadata, Mapping):
                continue
            evaluations = source_metadata.get("evaluations")
            if not isinstance(evaluations, Sequence):
                continue
            for evaluation in evaluations:
                if not isinstance(evaluation, Mapping):
                    continue
                details = evaluation.get("details")
                if not isinstance(details, Mapping):
                    continue
                metrics = details.get("metrics")
                if isinstance(metrics, Mapping) and any(
                    str(metrics.get(key) or "").strip()
                    for key in ("workflow_id", "workflowId", "spec_hash", "specHash", "decision_trace_id", "decisionTraceId")
                ):
                    return True
        return False

    @staticmethod
    def _first_blocking_risk_evaluation(
        risk_checks: Mapping[str, Any] | None,
    ) -> Mapping[str, Any] | None:
        if not isinstance(risk_checks, Mapping):
            return None
        for metadata in risk_checks.values():
            if not isinstance(metadata, Mapping):
                continue
            evaluations = metadata.get("evaluations")
            if not isinstance(evaluations, Sequence):
                continue
            for evaluation in evaluations:
                if not isinstance(evaluation, Mapping):
                    continue
                if evaluation.get("passed") is False:
                    return evaluation
        return None

    @staticmethod
    def _build_blocked_risk_alert_payload(
        *,
        strategy_id: str,
        strategy_name: str,
        symbol: str,
        side: Any,
        quantity: float | None,
        current_position: float | None,
        message: str,
        reason: str | None,
        risk_checks: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        created_at = datetime.now(timezone.utc).isoformat()
        side_value = str(getattr(side, "value", side or "")) if side is not None else None
        projected = None
        try:
            if isinstance(current_position, (int, float)) and quantity is not None:
                projected = float(current_position)
                if (side_value or "").upper() == "BUY":
                    projected += quantity
                elif (side_value or "").upper() == "SELL":
                    projected -= quantity
        except Exception:
            projected = None

        evaluation = StrategyOrderExecutor._first_blocking_risk_evaluation(risk_checks)
        details = evaluation.get("details") if isinstance(evaluation, Mapping) else None
        details_map = details if isinstance(details, Mapping) else {}
        metrics_from_details = details_map.get("metrics")
        actions_from_details = details_map.get("actions")
        rule_id_raw = None
        if isinstance(details_map.get("rule_id"), str) and str(details_map.get("rule_id")).strip():
            rule_id_raw = str(details_map.get("rule_id")).strip()
        elif isinstance(evaluation, Mapping):
            code = evaluation.get("code")
            if isinstance(code, str) and code.strip():
                rule_id_raw = code.strip()
        if not rule_id_raw:
            rule_id_raw = (reason or "order_blocked").strip() or "order_blocked"

        alert_level = "warning"
        level_raw = details_map.get("level")
        if isinstance(level_raw, str) and level_raw.strip():
            alert_level = level_raw.strip().lower()
        elif reason == "risk_global_halt":
            alert_level = "critical"

        alert_message = message
        message_raw = evaluation.get("message") if isinstance(evaluation, Mapping) else None
        if isinstance(message_raw, str) and message_raw.strip():
            alert_message = message_raw.strip()

        alert_metrics: dict[str, Any] = {
            "strategy_id": strategy_id,
            "strategy_name": strategy_name,
            "current_position": current_position,
            "requested_quantity": quantity,
            "projected_position": projected,
            "reason": reason,
        }
        if isinstance(metrics_from_details, Mapping):
            alert_metrics.update({str(key): value for key, value in metrics_from_details.items()})
        for key, value in list(alert_metrics.items()):
            if value is None:
                del alert_metrics[key]

        alert_actions: list[dict[str, Any]] = []
        if isinstance(actions_from_details, Sequence):
            for action in actions_from_details:
                if isinstance(action, Mapping):
                    alert_actions.append(
                        {str(key): value for key, value in action.items() if value is not None}
                    )
        if not alert_actions:
            fallback_action = {
                "action": "BLOCK_ORDER",
                "symbol": symbol,
                "side": side_value,
                "quantity": quantity,
                "description": "Block order due to risk evaluation",
            }
            alert_actions.append(
                {key: value for key, value in fallback_action.items() if value is not None}
            )

        event_name = (
            "GLOBAL_TRADING_HALTED"
            if rule_id_raw.startswith("global_halt:") or reason == "risk_global_halt"
            else None
        )
        if event_name is not None:
            alert_metrics["event"] = event_name

        return {
            "id": f"{strategy_id}:{symbol}:{rule_id_raw}:{created_at}",
            "rule_id": rule_id_raw,
            "symbol": symbol,
            "message": alert_message,
            "level": alert_level,
            "created_at": created_at,
            "metrics": alert_metrics,
            "actions": alert_actions,
        }

    def _log_violation(
        self,
        strategy: BaseStrategy,
        reason: str | None,
        order: Mapping[str, Any],
        current_position: float | None = None,
        risk_checks: Mapping[str, Any] | None = None,
    ) -> None:
        message = reason or "Order blocked by risk manager"
        blocking_evaluation = self._first_blocking_risk_evaluation(risk_checks)
        evaluation_message = (
            blocking_evaluation.get("message")
            if isinstance(blocking_evaluation, Mapping)
            else None
        )
        if isinstance(evaluation_message, str) and evaluation_message.strip():
            message = evaluation_message.strip()
        identifier = _strategy_identifier(strategy)
        normalized_strategy_id = (
            normalize_strategy_identifier(identifier) or str(identifier)
        )
        strategy.logger.info(
            message,
            extra={
                "event": "strategy.order.blocked",
                "payload": {
                    "strategy_id": normalized_strategy_id,
                    "strategy_name": strategy.name,
                    "risk_action": "order_block",
                    "risk_status": "failure",
                    "reason": reason or "risk_blocked",
                    "order": dict(order),
                },
            },
        )
        if _should_emit_strategy_risk_log(strategy, order):
            _emit_risk_log(
                message=message,
                event="strategy.order.blocked",
                payload={
                    "strategy_id": normalized_strategy_id,
                    "strategy_name": strategy.name,
                    "risk_action": "order_block",
                    "risk_status": "failure",
                    "reason": reason or "risk_blocked",
                    "order": dict(order),
                },
                risk_log_level="INFO",
            )
        telemetry = getattr(strategy, "runtime_telemetry", None)
        if telemetry is not None:
            self._log_telemetry_event(
                strategy,
                message,
                level="INFO",
                tone="neutral",
                details={"order": dict(order)},
                telemetry=telemetry,
                strategy_id=identifier,
            )

        publisher = getattr(self, "_event_publisher", None)
        if (
            publisher is not None
            and "Projected position" not in message
            and message != "Add-on orders are disabled while position is open"
        ):
            try:
                symbol = str(order.get("symbol")) if order.get("symbol") is not None else strategy.name
                side = order.get("side")
                qty_raw = order.get("quantity")
                try:
                    quantity = float(qty_raw) if qty_raw is not None else None
                except Exception:
                    quantity = None
                payload = self._build_blocked_risk_alert_payload(
                    strategy_id=normalized_strategy_id,
                    strategy_name=strategy.name,
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    current_position=current_position,
                    message=message,
                    reason=reason,
                    risk_checks=risk_checks,
                )
                loop = None
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None:
                    loop.create_task(publisher.publish("risk.alert", payload))
                else:
                    try:
                        asyncio.run(publisher.publish("risk.alert", payload))
                    except Exception:
                        pass
            except Exception:
                LOGGER.debug("Failed to publish risk.alert for %s", strategy.name, exc_info=True)

    def _log_risk_evaluation(
        self,
        strategy: BaseStrategy,
        permitted: bool,
        reason: str | None,
        order: Mapping[str, Any],
        current_position: float,
        risk_checks: Mapping[str, Any] | None,
        position_source: str | None = None,
    ) -> None:
        """Emit a structured log entry for risk evaluation outcomes.

        This ensures the risk logs API can surface both blocked and permitted decisions while
        exposing a detailed breakdown of the checks applied locally and by downstream engines.
        """
        identifier = _strategy_identifier(strategy)
        normalized_strategy_id = (
            normalize_strategy_identifier(identifier) or str(identifier)
        )
        status = "permitted" if permitted else "blocked"
        risk_checks_payload = {
            key: value for key, value in (risk_checks or {}).items() if value is not None
        }
        summary = self._build_risk_summary(risk_checks_payload)
        message = f"Risk evaluation summary ({status}) - {summary}"
        # Use the strategy logger so the event field is captured by LogReader
        payload = {
            "strategy_id": normalized_strategy_id,
            "strategy_name": strategy.name,
            "risk_action": "risk_evaluate",
            "risk_status": status,
            "reason": reason,
            "position": current_position,
            "order": dict(order),
            "risk_checks": risk_checks_payload or None,
        }
        if position_source is not None:
            payload["position_source"] = position_source

        risk_log_level = "INFO"
        strategy.logger.info(
            message,
            extra={
                "event": "strategy.risk.evaluated",
                "payload": payload,
                "risk_log_level": risk_log_level,
            },
        )
        if _should_emit_strategy_risk_log(strategy, order):
            _emit_risk_log(
                message=message,
                event="strategy.risk.evaluated",
                payload=payload,
                risk_log_level=risk_log_level,
            )
        telemetry = getattr(strategy, "runtime_telemetry", None)
        if telemetry is not None:
            tone = "success" if permitted else "warning"
            self._log_telemetry_event(
                strategy,
                message,
                level=risk_log_level,
                tone=tone,
                details=payload,
                telemetry=telemetry,
                strategy_id=identifier,
            )

    @staticmethod
    def _serialize_strategy_risk_decision(
        decision: StrategyRiskDecision,
    ) -> dict[str, Any]:
        evaluations = [
            StrategyOrderExecutor._serialize_evaluation_result(result)
            for result in decision.evaluations
        ]
        metadata: dict[str, Any] = {
            "permitted": decision.permitted,
            "reason": decision.reason,
            "evaluations": evaluations,
        }
        if decision.config_snapshot is not None:
            metadata["config"] = dict(decision.config_snapshot)
        if decision.violations:
            metadata["violations"] = [
                {"code": violation.code, "message": violation.message}
                for violation in decision.violations
            ]
        return metadata

    @staticmethod
    def _serialize_evaluation_result(
        result: StrategyRiskEvaluationResult,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": result.code,
            "passed": result.passed,
            "message": result.message,
            "current_value": result.current_value,
            "threshold": result.threshold,
        }
        if result.details is not None:
            payload["details"] = {str(key): value for key, value in result.details.items()}
        return payload

    def _serialize_risk_engine_decision(self, decision: Any) -> dict[str, Any] | None:
        events = getattr(decision, "events", None)
        permitted_attr = getattr(decision, "permitted", None)
        reason = getattr(decision, "reason", None)
        if events is None and permitted_attr is None and reason is None:
            return None

        metadata: dict[str, Any] = {
            "evaluations": [],
        }
        if permitted_attr is not None:
            metadata["permitted"] = bool(permitted_attr)
        if reason is not None:
            metadata["reason"] = str(reason)
        if events:
            metadata["evaluations"] = [
                self._serialize_risk_engine_event(event) for event in events
            ]
        return metadata

    @staticmethod
    def _serialize_risk_engine_event(event: Any) -> dict[str, Any]:
        actions_payload: list[dict[str, Any]] = []
        for action in getattr(event, "actions", ()) or ():
            action_type = getattr(action, "action", None)
            if hasattr(action_type, "value"):
                action_value = action_type.value
            else:
                action_value = action_type
            side = getattr(action, "side", None)
            if hasattr(side, "value"):
                side_value: Any = side.value
            else:
                side_value = side
            action_payload = {
                "action": action_value,
                "symbol": getattr(action, "symbol", None),
                "side": side_value,
                "quantity": getattr(action, "quantity", None),
                "description": getattr(action, "description", None),
            }
            actions_payload.append(
                {key: value for key, value in action_payload.items() if value is not None}
            )

        metrics = getattr(event, "metrics", None)
        metrics_payload: dict[str, Any] | None
        if isinstance(metrics, Mapping):
            metrics_payload = {str(key): value for key, value in metrics.items()}
        else:
            metrics_payload = None

        timestamp = getattr(event, "created_at", None)
        timestamp_iso: str | None = None
        if isinstance(timestamp, datetime):
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            timestamp_iso = timestamp.astimezone(timezone.utc).isoformat()

        details = {
            "rule_id": getattr(event, "rule_id", None),
            "symbol": getattr(event, "symbol", None),
            "level": getattr(getattr(event, "level", None), "value", None),
            "timestamp": timestamp_iso,
            "metrics": metrics_payload,
            "actions": actions_payload or None,
        }
        details = {key: value for key, value in details.items() if value is not None}

        return {
            "code": getattr(event, "rule_id", "risk_engine_event"),
            "passed": False,
            "message": getattr(event, "message", ""),
            "current_value": None,
            "threshold": None,
            "details": details or None,
        }

    @staticmethod
    def _build_risk_summary(risk_checks: Mapping[str, Any]) -> str:
        summary_parts: list[str] = []
        for source, metadata in risk_checks.items():
            if not isinstance(metadata, Mapping):
                continue
            evaluations = metadata.get("evaluations")
            formatted_checks: list[str] = []
            if isinstance(evaluations, Sequence) and evaluations:
                for evaluation in evaluations:
                    if not isinstance(evaluation, Mapping):
                        continue
                    icon = "✅" if evaluation.get("passed") else "❌"
                    code = evaluation.get("code", "check")
                    current_value = evaluation.get("current_value")
                    threshold = evaluation.get("threshold")
                    value_parts: list[str] = []
                    if current_value is not None:
                        value_parts.append(
                            f"current={StrategyOrderExecutor._format_summary_value(current_value)}"
                        )
                    if threshold is not None:
                        value_parts.append(
                            f"limit={StrategyOrderExecutor._format_summary_value(threshold)}"
                        )
                    values = f" ({', '.join(value_parts)})" if value_parts else ""
                    message = str(evaluation.get("message") or "").strip()
                    message_suffix = ""
                    if message and message.lower() != str(code).strip().lower():
                        message_suffix = f" - {message}"
                    formatted_checks.append(f"{icon} {code}{values}{message_suffix}")
            if formatted_checks:
                summary_parts.append(f"{source}: {'; '.join(formatted_checks)}")
                continue
            permitted = metadata.get("permitted")
            reason = str(metadata.get("reason") or "").strip()
            if permitted is True:
                if reason:
                    summary_parts.append(f"{source}: permitted ({reason})")
                else:
                    summary_parts.append(f"{source}: permitted (no blocking events returned)")
                continue
            if permitted is False:
                if reason:
                    summary_parts.append(f"{source}: blocked ({reason})")
                else:
                    summary_parts.append(f"{source}: blocked")
        if summary_parts:
            return " | ".join(summary_parts)
        return "No risk evaluation metadata returned"

    @staticmethod
    def _format_summary_value(value: Any) -> str:
        if isinstance(value, float):
            return f"{value:.4f}"
        if isinstance(value, (int, bool)):
            return str(value)
        return str(value)

    def _build_submission(
        self, strategy: BaseStrategy, order: Mapping[str, Any]
    ) -> tuple[OrderSubmissionRequest | None, str | None]:
        side_raw = order.get("side")
        quantity_raw = order.get("quantity")
        symbol = self._resolve_symbol(strategy, order)

        try:
            side = OrderSide(str(side_raw).upper())
        except Exception:
            strategy.logger.warning("Invalid order side for strategy %s: %r", strategy.name, side_raw)
            details = {"order": dict(order)}
            event_id = self._telemetry_order_event_id(order, prefix="invalid_side")
            if event_id is not None:
                details["event_id"] = event_id
            self._log_telemetry_event(
                strategy,
                f"Invalid order side for strategy {strategy.name}: {side_raw!r}",
                level="WARN",
                tone="warning",
                details=details,
            )
            return None, "invalid_side"

        quantity = _coerce_float(quantity_raw)
        if quantity is None or quantity <= 0:
            strategy.logger.debug("Skipping non-positive quantity order for %s", strategy.name)
            details = {"order": dict(order)}
            event_id = self._telemetry_order_event_id(order, prefix="skip_quantity")
            if event_id is not None:
                details["event_id"] = event_id
            self._log_telemetry_event(
                strategy,
                f"Skipping non-positive quantity order for {strategy.name}",
                level="WARN",
                tone="warning",
                details=details,
            )
            return None, "invalid_quantity"

        if not symbol:
            strategy.logger.warning("Skipping order without symbol for strategy %s", strategy.name)
            details = {"order": dict(order)}
            event_id = self._telemetry_order_event_id(order, prefix="skip_symbol")
            if event_id is not None:
                details["event_id"] = event_id
            self._log_telemetry_event(
                strategy,
                f"Skipping order without symbol for strategy {strategy.name}",
                level="WARN",
                tone="warning",
                details=details,
            )
            return None, "missing_symbol"

        order_type = _resolve_order_type(order.get("order_type"))
        limit_price = _coerce_float(
            order.get("limit_price")
            or _get_metadata_value(order, "limit_price")
            or order.get("price")
        )
        stop_price = _coerce_float(
            order.get("stop_price") or _get_metadata_value(order, "stop_price")
        )
        notes = order.get("notes") or _get_metadata_value(order, "notes") or order.get("reason")
        metadata = _ensure_mapping(order.get("metadata"))
        rule_id = order.get("rule_id")
        if rule_id is None and metadata is not None:
            raw_rule_id = metadata.get("rule_id")
            if raw_rule_id is not None:
                rule_id = raw_rule_id
        if rule_id is None:
            rule_id = _get_metadata_value(order, "rule_id")
        raw_payload = _build_order_raw_payload(order, metadata)

        submission = OrderSubmissionRequest(
            symbol=str(symbol),
            side=side,
            quantity=float(quantity),
            order_type=order_type,
            limit_price=limit_price,
            stop_price=stop_price,
            notes=str(notes) if notes else None,
            raw_payload=raw_payload,
        )

        if rule_id is not None:
            submission.rule_id = str(rule_id)

        metadata_overrides = dict(self._metadata_provider(strategy))
        strategy_identifier = metadata_overrides.get("strategy_id")
        identifier = normalize_strategy_identifier(strategy_identifier)
        if identifier is None:
            identifier = _strategy_identifier(strategy)
        else:
            strategy.identifier = identifier
        metadata_overrides["strategy_id"] = identifier
        strategy_identifier = identifier
        owner_hint = metadata_overrides.get("metrics_owner_id")
        metrics_owner_id = self._resolve_metrics_owner(
            strategy, strategy_identifier, owner_hint
        )
        if metrics_owner_id is not None:
            submission.metrics_owner_id = metrics_owner_id
            metadata_overrides.setdefault("metrics_owner_id", metrics_owner_id)
            raw_payload["metrics_owner_id"] = metrics_owner_id
        for attr, keys in {
            "workflow_id": ("workflow_id", "workflowId"),
            "spec_hash": ("spec_hash", "specHash"),
            "decision_trace_id": ("decision_trace_id", "decisionTraceId"),
            "sim_run_id": ("sim_run_id", "simRunId"),
            "exec_plan_id": ("exec_plan_id", "execPlanId"),
            "pricing_policy": ("pricing_policy", "pricingPolicy"),
            "invoker": ("invoker",),
            "invoker_type": ("invoker_type", "invokerType"),
        }.items():
            value = _first_metadata_value(order, metadata_overrides, *keys)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                setattr(submission, attr, text)
                raw_payload[attr] = text
        invoker_price = _coerce_float(
            _first_metadata_value(order, metadata_overrides, "invoker_price", "invokerPrice")
        )
        if invoker_price is not None:
            submission.invoker_price = invoker_price
            raw_payload["invoker_price"] = invoker_price
        simulation_spec = _first_metadata_value(
            order,
            metadata_overrides,
            "simulationSpec",
            "simulation_spec",
        )
        if isinstance(simulation_spec, Mapping):
            raw_payload["simulationSpec"] = dict(simulation_spec)
        runtime_config = getattr(strategy, "runtime_config", None)
        runtime_name = getattr(runtime_config, "name", None) if runtime_config else None
        if isinstance(runtime_name, str):
            runtime_name = runtime_name.strip() or None
        else:
            runtime_name = str(runtime_name).strip() or None if runtime_name is not None else None
        fallback_name = (
            metadata_overrides.get("strategy_name")
            or getattr(strategy, "description", None)
            or strategy_identifier
        )
        strategy_name = runtime_name or fallback_name
        if metrics_owner_id is not None:
            submission.strategy = str(metrics_owner_id)
        elif strategy_identifier is not None:
            submission.strategy = str(strategy_identifier)
        elif strategy_name:
            submission.strategy = str(strategy_name)
        submission.strategy_name = str(strategy_name) if strategy_name else None
        submission.client_order_id = order.get("client_order_id") or _get_metadata_value(order, "client_order_id")
        submission.command_id = order.get("command_id") or _get_metadata_value(order, "command_id")
        submission.order_source = OrderSource.STRATEGY

        exchange = order.get("exchange") or _get_metadata_value(order, "exchange")
        if exchange:
            submission.exchange = str(exchange)
        account = order.get("account") or _get_metadata_value(order, "account")
        if account:
            submission.account = str(account)

        order_sec_type = order.get("sec_type") or _get_metadata_value(order, "sec_type")
        if order_sec_type:
            submission.sec_type = str(order_sec_type)
        execution_target = _ensure_mapping(order.get("execution_target") or _get_metadata_value(order, "execution_target"))
        option_source: Mapping[str, Any] = execution_target or {}
        if str(submission.sec_type or "").strip().upper() in {"OPT", "IOPT"}:
            target_symbol = (
                option_source.get("symbol")
                or option_source.get("underlying_symbol")
                or option_source.get("underlyingSymbol")
                or _get_metadata_value(order, "symbol")
            )
            if target_symbol:
                submission.symbol = str(target_symbol)
        for attr, keys in {
            "last_trade_date": ("last_trade_date", "lastTradeDateOrContractMonth", "expiry"),
            "strike": ("strike",),
            "right": ("right",),
            "underlying_symbol": ("underlying_symbol", "underlyingSymbol"),
            "multiplier": ("multiplier",),
            "primary_exchange": ("primary_exchange", "primaryExchange"),
            "local_symbol": ("local_symbol", "localSymbol"),
            "trading_class": ("trading_class", "tradingClass"),
            "contract_fingerprint": ("contract_fingerprint", "contractFingerprint"),
        }.items():
            value = order.get(attr)
            if value is None:
                value = _get_metadata_value(order, attr)
            if value is None:
                for key in keys:
                    if key in option_source:
                        value = option_source.get(key)
                        break
            if value is None:
                continue
            if attr == "strike":
                value = _coerce_float(value)
                if value is None:
                    continue
            else:
                value = str(value)
            setattr(submission, attr, value)

        return submission, None

    def _annotate_submission_notes(
        self,
        strategy: BaseStrategy,
        submission: OrderSubmissionRequest,
        order: Mapping[str, Any],
    ) -> None:
        # Preserve existing notes if provided by the strategy
        existing = submission.notes
        base = str(existing).strip() if isinstance(existing, str) else ""
        metadata = _ensure_mapping(order.get("metadata")) or {}
        reason = order.get("reason") or metadata.get("reason")
        reason_text = str(reason).strip().lower() if isinstance(reason, str) else ""
        notes_value = order.get("notes") or metadata.get("notes")
        exit_intent_value = order.get("exit_intent") or metadata.get("exit_intent")
        close_position_flag = bool(
            order.get("close_position") is True
            or metadata.get("close_position") is True
            or order.get("reduce_only") is True
            or metadata.get("reduce_only") is True
            or (isinstance(exit_intent_value, str) and exit_intent_value.strip())
            or exit_intent_value is True
            or (isinstance(notes_value, str) and "strategy_exit" in notes_value)
        )

        # Prefer explicit strategy intent flags to avoid stale-position mislabeling.
        action = "strategy_exit" if close_position_flag or "_exit_" in reason_text else "strategy_entry"

        # Prefer account snapshot state for annotation because in-memory risk state
        # can be empty after a strategy-service restart while the account still carries exposure.
        current_position = self._resolve_annotation_position(
            strategy,
            submission=submission,
            order=order,
        )

        side = submission.side
        if not close_position_flag and "_exit_" not in reason_text and side is not None:
            if current_position > 0 and side == OrderSide.SELL:
                action = "strategy_exit"
            elif current_position < 0 and side == OrderSide.BUY:
                action = "strategy_exit"
            elif (current_position > 0 and side == OrderSide.BUY) or (
                current_position < 0 and side == OrderSide.SELL
            ):
                action = "strategy_entry"

        # Include rule code when present
        rule_id = submission.rule_id or order.get("rule_id") or _get_metadata_value(order, "rule_id")
        parts: list[str] = [action]
        if rule_id:
            parts.append(f"rule={str(rule_id)}")
        annotations = " | ".join(parts)

        final_notes = annotations if not base else f"{base} | {annotations}"
        raw_payload = submission.raw_payload if isinstance(submission.raw_payload, Mapping) else {}
        raw_metadata = _ensure_mapping(raw_payload.get("metadata")) or {}
        spec_risk_notes = raw_metadata.get("spec_risk_notes")
        if isinstance(spec_risk_notes, str) and spec_risk_notes.strip() and spec_risk_notes.strip() not in final_notes:
            final_notes = f"{final_notes} | {spec_risk_notes.strip()}"
        submission.notes = final_notes[:1024]

    def _apply_strategy_runtime_simulation(
        self,
        strategy: BaseStrategy,
        *,
        submission: OrderSubmissionRequest,
        order: Mapping[str, Any],
    ) -> RuntimeSimulationDecision:
        simulation_spec = self._resolve_strategy_simulation_spec(
            strategy,
            submission=submission,
            order=order,
        )
        decision = evaluate_strategy_runtime_simulation(
            simulation_spec=simulation_spec,
            order=order,
            symbol=submission.symbol,
            side=submission.side.value,
            quantity=submission.quantity,
            order_type=submission.order_type.value,
            limit_price=submission.limit_price,
            stop_price=submission.stop_price,
            invoker_price=submission.invoker_price,
        )
        if decision.trace.get("enabled") is True:
            submission.pricing_policy = "strategy_runtime_simulation"
            submission.pricing_trace_json = decision.trace
            exec_plan = (
                decision.trace.get("estimate", {})
                .get("recommendations", {})
                .get("suggested_exec_plan")
            )
            if isinstance(exec_plan, Mapping) and submission.exec_plan_id is None:
                trace_id = str(decision.trace.get("traceId") or "")
                if trace_id:
                    submission.exec_plan_id = f"{trace_id}:exec_plan"
            if submission.sim_run_id is None:
                trace_id = str(decision.trace.get("traceId") or "")
                if trace_id:
                    submission.sim_run_id = trace_id

        if decision.action == "degrade":
            if decision.adjusted_quantity is not None:
                submission.quantity = decision.adjusted_quantity
            if decision.adjusted_order_type:
                try:
                    submission.order_type = OrderType(decision.adjusted_order_type.upper())
                except ValueError:
                    self.logger.warning(
                        "Strategy runtime simulation suggested unsupported order type %s",
                        decision.adjusted_order_type,
                    )
            submission.limit_price = decision.adjusted_limit_price

        if decision.status not in {"disabled"}:
            self._log_telemetry_event(
                strategy,
                f"Strategy runtime simulation {decision.status}: {decision.reason}",
                level="WARN" if decision.action == "block" else "INFO",
                tone="warning" if decision.action in {"block", "degrade"} else "neutral",
                details=decision.trace,
            )
        return decision

    def _resolve_strategy_simulation_spec(
        self,
        strategy: BaseStrategy,
        *,
        submission: OrderSubmissionRequest,
        order: Mapping[str, Any],
    ) -> Mapping[str, Any] | None:
        for value in (
            order.get("simulationSpec"),
            order.get("simulation_spec"),
            _get_metadata_value(order, "simulationSpec"),
            _get_metadata_value(order, "simulation_spec"),
        ):
            if isinstance(value, Mapping):
                return value
        raw_payload = submission.raw_payload
        if isinstance(raw_payload, Mapping):
            for key in ("simulationSpec", "simulation_spec"):
                value = raw_payload.get(key)
                if isinstance(value, Mapping):
                    return value
            metadata = raw_payload.get("metadata")
            if isinstance(metadata, Mapping):
                for key in ("simulationSpec", "simulation_spec"):
                    value = metadata.get(key)
                    if isinstance(value, Mapping):
                        return value
        for attr in ("simulation_spec", "simulationSpec"):
            value = getattr(strategy, attr, None)
            if isinstance(value, Mapping):
                return value
            model_dump = getattr(value, "model_dump", None)
            if callable(model_dump):
                try:
                    dumped = model_dump(by_alias=True, exclude_none=True, mode="json")
                except TypeError:
                    dumped = model_dump()
                if isinstance(dumped, Mapping):
                    return dumped
        return None

    async def _record_strategy_runtime_simulation(
        self,
        strategy: BaseStrategy,
        *,
        submission: OrderSubmissionRequest,
        order: Mapping[str, Any],
        decision: RuntimeSimulationDecision,
        order_status: str | None,
    ) -> None:
        recorder = self._strategy_runtime_simulation_recorder
        if recorder is None or decision.trace.get("enabled") is not True:
            return
        payload = {
            "strategy_id": str(getattr(submission, "strategy", None) or getattr(strategy, "identifier", None) or getattr(strategy, "name", "")),
            "strategy_name": getattr(submission, "strategy_name", None) or getattr(strategy, "name", None),
            "order": submission.as_payload(),
            "raw_order": dict(order),
            "order_status": order_status,
            "decision": {
                "status": decision.status,
                "action": decision.action,
                "reason": decision.reason,
                "enforcement_mode": decision.enforcement_mode,
                "trace": decision.trace,
                "sim_run_id": submission.sim_run_id,
                "exec_plan_id": submission.exec_plan_id,
                "decision_trace_id": submission.decision_trace_id,
                "workflow_id": submission.workflow_id,
                "spec_hash": submission.spec_hash,
            },
        }
        try:
            result = recorder(payload)
            if inspect.isawaitable(result):
                await result
        except Exception:
            self.logger.exception(
                "Failed to persist strategy runtime simulation decision",
                extra={
                    "event": "strategy.runtime_simulation.persist_failed",
                    "strategy": getattr(strategy, "name", None),
                    "symbol": submission.symbol,
                    "trace_id": decision.trace.get("traceId"),
                },
            )

    def _resolve_annotation_position(
        self,
        strategy: BaseStrategy,
        *,
        submission: OrderSubmissionRequest,
        order: Mapping[str, Any],
    ) -> float:
        strategy_key = _strategy_identifier(strategy)
        strategy_name = getattr(strategy, "name", None)
        metrics_owner_identifier = normalize_strategy_identifier(
            submission.metrics_owner_id
        )
        if metrics_owner_identifier is None:
            owner_candidate = order.get("metrics_owner_id")
            if owner_candidate is None:
                owner_candidate = _get_metadata_value(order, "metrics_owner_id")
            metrics_owner_identifier = normalize_strategy_identifier(owner_candidate)

        snapshot_lookup = self._snapshot_position_lookup
        if snapshot_lookup is not None:
            lookup_candidates: list[tuple[StrategyIdentifier | str | None, str]] = [
                (strategy_key, submission.symbol)
            ]
            if (
                metrics_owner_identifier is not None
                and metrics_owner_identifier not in {strategy_key, strategy_name}
            ):
                lookup_candidates.append((metrics_owner_identifier, submission.symbol))
            if strategy_name is not None and strategy_name != strategy_key:
                lookup_candidates.append((strategy_name, submission.symbol))
            lookup_candidates.append((None, submission.symbol))
            for candidate_key, candidate_symbol in lookup_candidates:
                try:
                    snapshot_value = snapshot_lookup(candidate_key, candidate_symbol)
                except Exception:
                    LOGGER.debug(
                        "Snapshot position lookup failed during note annotation for %s on %s",
                        strategy_name or strategy_key,
                        candidate_symbol,
                        exc_info=True,
                    )
                    continue
                if snapshot_value is None:
                    continue
                try:
                    return float(snapshot_value)
                except (TypeError, ValueError):
                    LOGGER.debug(
                        "Snapshot position lookup returned non-numeric value during note annotation for %s on %s",
                        strategy_name or strategy_key,
                        candidate_symbol,
                    )

        if self._risk_manager is not None:
            state = self._risk_manager.current_state(strategy_key)
            if (
                state is None
                and metrics_owner_identifier is not None
                and metrics_owner_identifier != strategy_key
            ):
                state = self._risk_manager.current_state(metrics_owner_identifier)
            if state is not None:
                try:
                    return float(state.get("net_position", 0.0) or 0.0)
                except (TypeError, ValueError):
                    return 0.0
        return 0.0

    def _log_telemetry_event(
        self,
        strategy: BaseStrategy,
        message: str,
        *,
        level: str = "INFO",
        tone: str = "neutral",
        details: Mapping[str, Any] | None = None,
        telemetry: Any | None = None,
        strategy_id: StrategyIdentifier | None = None,
    ) -> None:
        telemetry_service = telemetry or getattr(strategy, "runtime_telemetry", None)
        if telemetry_service is None:
            return
        candidates = _telemetry_strategy_candidates(strategy, primary=strategy_id)
        if not candidates:
            return
        details_payload = dict(details or {})
        if not details_payload:
            details_payload = {}
        last_key_error: KeyError | None = None
        for candidate in candidates:
            try:
                telemetry_service.log_event(
                    candidate,
                    message,
                    level=level,
                    tone=tone,
                    details=details_payload or None,
                )
            except KeyError as exc:
                last_key_error = exc
                continue
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception("Failed to record telemetry event for %s", strategy.name)
                return
            else:
                return
        if last_key_error is not None:
            LOGGER.debug(
                "Telemetry session not found for identifiers %s while recording event %s",
                candidates,
                message,
            )

    def _telemetry_event_id_from_submission(
        self,
        submission: OrderSubmissionRequest,
        response: Mapping[str, Any] | None = None,
    ) -> str | None:
        for attr in ("client_order_id", "command_id", "rule_id"):
            value = getattr(submission, attr, None)
            if value:
                return str(value)
        if response is not None:
            order_id = response.get("id")
            if order_id:
                return str(order_id)
        return None

    def _telemetry_order_event_id(
        self, order: Mapping[str, Any], *, prefix: str | None = None
    ) -> str | None:
        event_id = self._telemetry_event_id_from_mapping(order)
        if event_id is None:
            return None
        if prefix:
            return f"{prefix}:{event_id}"
        return event_id

    def _telemetry_event_id_from_mapping(self, order: Mapping[str, Any]) -> str | None:
        for key in ("client_order_id", "command_id", "rule_id", "id"):
            value = order.get(key)
            if value:
                return str(value)
        metadata = order.get("metadata")
        if isinstance(metadata, Mapping):
            for key in ("client_order_id", "command_id", "rule_id"):
                value = metadata.get(key)
                if value:
                    return str(value)
        return None

    def _resolve_metrics_owner(
        self,
        strategy: BaseStrategy,
        strategy_identifier: StrategyIdentifier | None,
        owner_hint: StrategyIdentifier | None = None,
    ) -> StrategyIdentifier | None:
        owner_hint = owner_hint or getattr(strategy, "metrics_owner_id", None)
        resolved_hint = normalize_strategy_identifier(owner_hint)
        if resolved_hint is not None:
            return resolved_hint
        return normalize_strategy_identifier(strategy_identifier)

    def _resolve_symbol(self, strategy: BaseStrategy, order: Mapping[str, Any]) -> str | None:
        symbol = order.get("symbol")
        if isinstance(symbol, str) and symbol.strip():
            return symbol.strip().upper()
        metadata_symbol = _get_metadata_value(order, "symbol")
        if isinstance(metadata_symbol, str) and metadata_symbol.strip():
            return metadata_symbol.strip().upper()
        strategy_symbol = getattr(strategy, "symbol", None)
        if isinstance(strategy_symbol, str) and strategy_symbol.strip():
            return strategy_symbol.strip().upper()
        runtime_config = getattr(strategy, "runtime_config", None)
        runtime_symbol = getattr(runtime_config, "primary_symbol", None)
        if isinstance(runtime_symbol, str) and runtime_symbol.strip():
            return runtime_symbol.strip().upper()
        return None


class OrdersEventBridge:
    """Subscribe to downstream order events and propagate fills to metrics."""

    def __init__(
        self,
        pubsub: PubSubChannel,
        performance_service: StrategyPerformanceService,
        *,
        status_channel: str,
        fill_channel: str,
        channel_prefix: str = "",
        risk_manager: StrategyRiskManager | None = None,
        strategy_repository: "StrategyRepository" | None = None,
        feedback_repository: StrategyFeedbackRepository | None = None,
        news_trade_execution_repository: NewsTradeExecutionRepository | None = None,
        manual_intervention_callback: ManualInterventionCallback | None = None,
        manual_detection_enabled: bool = True,
    ) -> None:
        self._pubsub = pubsub
        self._performance = performance_service
        self._status_channel = status_channel
        self._fill_channel = fill_channel
        self._channel_prefix = channel_prefix or ""
        self._risk_manager = risk_manager
        self._strategy_repository = strategy_repository
        self._feedback_repository = feedback_repository
        self._news_trade_execution_repository = news_trade_execution_repository
        self._manual_intervention_callback = manual_intervention_callback
        self._manual_detection_enabled = bool(manual_detection_enabled)
        self._tasks: list[asyncio.Task[None]] = []
        self._orders_by_id: dict[str, dict[str, Any]] = {}
        self._orders_by_ib: dict[str, dict[str, Any]] = {}
        self._positions: dict[str, float] = {}
        self._avg_entry_prices: dict[str, float] = {}

    async def start(self) -> None:
        if self._tasks:
            return
        self._tasks = [
            asyncio.create_task(self._consume_status(), name="orders-status-listener"),
            asyncio.create_task(self._consume_fills(), name="orders-fill-listener"),
        ]

    async def stop(self) -> None:
        if not self._tasks:
            return
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()

    async def _consume_status(self) -> None:
        channel = self._channel(self._status_channel)
        iterator = await self._pubsub.listen(channel)
        try:
            async for message in iterator:
                await self._handle_status(message)
        except asyncio.CancelledError:  # pragma: no cover - cooperative cancel path
            raise
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Orders status listener crashed")

    async def _consume_fills(self) -> None:
        channel = self._channel(self._fill_channel)
        iterator = await self._pubsub.listen(channel)
        try:
            async for message in iterator:
                await self._handle_fill(message)
        except asyncio.CancelledError:  # pragma: no cover - cooperative cancel path
            raise
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Orders fill listener crashed")

    async def _handle_status(self, message: Any) -> None:
        payload = _ensure_mapping(message)
        if payload is None:
            return
        order_id = _normalise_key(payload.get("id"))
        if not order_id:
            return
        info = self._orders_by_id.setdefault(order_id, {})
        info["order_id"] = order_id
        strategy_field = payload.get("strategy")
        identifier = normalize_strategy_identifier(payload.get("strategy_id"))
        record_identifier: int | None = identifier if isinstance(identifier, int) else None
        strategy_name = _normalise_key(payload.get("strategy_name"))
        if isinstance(strategy_field, Mapping):
            if identifier is None:
                candidate = normalize_strategy_identifier(strategy_field.get("id"))
                if candidate is not None:
                    identifier = candidate
                    if isinstance(candidate, int):
                        record_identifier = candidate
            strategy_name = strategy_name or _normalise_key(
                strategy_field.get("name") or strategy_field.get("slug")
            )
        elif strategy_field is not None:
            candidate = normalize_strategy_identifier(strategy_field)
            if isinstance(candidate, int):
                identifier = candidate
                record_identifier = candidate
            strategy_name = strategy_name or _normalise_key(strategy_field)
        normalized_name = (
            normalize_strategy_identifier(strategy_name) if strategy_name is not None else None
        )
        if identifier is not None:
            info["strategy_id"] = identifier
            if isinstance(identifier, int):
                record_identifier = identifier
        elif normalized_name is not None:
            existing_identifier = info.get("strategy_id")
            if isinstance(normalized_name, int) or not isinstance(existing_identifier, int):
                info["strategy_id"] = normalized_name
            if isinstance(normalized_name, int):
                record_identifier = normalized_name
        if record_identifier is not None:
            info["strategy_record_id"] = record_identifier
        if strategy_name is not None:
            info["strategy_name"] = strategy_name
        if payload.get("side"):
            info["side"] = str(payload.get("side"))
        if payload.get("symbol"):
            info["symbol"] = str(payload.get("symbol"))
        if payload.get("order_source"):
            info["order_source"] = str(payload.get("order_source"))
        rule_id_value = payload.get("rule_id")
        if rule_id_value is None:
            rule_id_value = _get_metadata_value(payload, "rule_id")
        if rule_id_value is not None:
            info["rule_id"] = str(rule_id_value)
        invoker_type = payload.get("invoker_type")
        if invoker_type is None:
            invoker_type = _get_metadata_value(payload, "invoker_type")
        if invoker_type is not None:
            info["invoker_type"] = str(invoker_type)
        metrics_owner = payload.get("metrics_owner_id")
        if metrics_owner is None:
            metrics_owner = _get_metadata_value(payload, "metrics_owner_id")
        if metrics_owner is not None:
            info["metrics_owner_id"] = metrics_owner
        signal_id = _extract_signal_id(payload)
        metadata = _ensure_mapping(payload.get("metadata"))
        if signal_id is None and metadata is not None:
            signal_id = _extract_signal_id(metadata)
        if signal_id is not None:
            info["signal_id"] = signal_id
        ib_id = _normalise_key(payload.get("ib_order_id"))
        if ib_id:
            self._orders_by_ib[ib_id] = info

        status_token = str(payload.get("status") or "").strip().lower()
        rejection_reason = payload.get("rejection_reason")
        if rejection_reason or status_token in {"rejected", "inactive", "cancelled"}:
            try:
                source_value = payload.get("order_source")
                if source_value is None:
                    source_value = info.get("order_source")
                if source_value is None:
                    source_value = _get_metadata_value(payload, "order_source")
                source_token = (
                    str(source_value).strip().lower()
                    if isinstance(source_value, str)
                    else None
                )
                rule_id = payload.get("rule_id")
                if rule_id is None:
                    rule_id = info.get("rule_id")
                if rule_id is None:
                    rule_id = _get_metadata_value(payload, "rule_id")
                event_channel = (
                    "risk.status"
                    if source_token == OrderSource.RISK.value
                    else "strategy.status"
                )
                strategy_ref = (
                    record_identifier
                    or identifier
                    or normalized_name
                    or strategy_name
                )
                failure_payload = {
                    "event": (
                        "risk.order.status"
                        if event_channel == "risk.status"
                        else "strategy.order.status"
                    ),
                    "symbol": payload.get("symbol"),
                    "side": payload.get("side"),
                    "order_id": payload.get("id"),
                    "ib_order_id": payload.get("ib_order_id"),
                    "signal_id": signal_id,
                    "status": payload.get("status"),
                    "rejection_reason": rejection_reason,
                    "order_source": source_token,
                    "rule_id": rule_id,
                    "timestamp": payload.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                }
                if event_channel == "strategy.status":
                    failure_payload["strategy"] = strategy_name
                    failure_payload["strategy_id"] = strategy_ref
                await self._pubsub.publish(self._channel(event_channel), failure_payload)
            except Exception:
                LOGGER.debug("Failed to publish order status update", exc_info=True)
            await self._record_news_trade_execution_status(
                signal_id=signal_id,
                status=str(payload.get("status") or ""),
                order_id=_coerce_optional_int(payload.get("id")),
                reason=_resolve_status_reason(rejection_reason, payload.get("event")),
            )

    async def _handle_fill(self, message: Any) -> None:
        payload = _ensure_mapping(message)
        if payload is None:
            return
        order_id = _normalise_key(payload.get("id"))
        ib_id = _normalise_key(payload.get("ib_order_id"))
        info = None
        info_source: str | None = None
        if order_id and order_id in self._orders_by_id:
            info = self._orders_by_id[order_id]
            info_source = "order_id"
        elif ib_id and ib_id in self._orders_by_ib:
            info = self._orders_by_ib[ib_id]
            info_source = "ib_order_id"

        is_manual_fill = self._is_manual_fill(payload)
        info_order_id = _normalise_key(info.get("order_id")) if info is not None else None
        ib_mapping_mismatch = (
            info is not None
            and info_source == "ib_order_id"
            and order_id is not None
            and info_order_id is not None
            and info_order_id != order_id
        )
        if info is not None and not is_manual_fill and not ib_mapping_mismatch:
            is_manual_fill = self._is_manual_fill(payload, info)
        if ib_mapping_mismatch:
            LOGGER.warning(
                "Detected fill mapping mismatch; skipping info-based manual detection",
                extra={
                    "orders.fill.order_id": order_id,
                    "orders.fill.info_order_id": info_order_id,
                    "orders.fill.ib_order_id": ib_id,
                },
            )
        quantity = _coerce_float(payload.get("fill_delta"))
        if quantity is None or abs(quantity) < 1e-9:
            return
        timestamp = _parse_timestamp(payload.get("timestamp"))
        if is_manual_fill:
            await self._emit_manual_intervention(
                payload=payload,
                info=info,
                quantity=quantity,
                timestamp=timestamp,
            )
        if not info:
            return
        strategy_name = info.get("strategy_name")
        strategy_key: StrategyIdentifier | None = normalize_strategy_identifier(
            info.get("strategy_record_id")
        )
        if strategy_key is None:
            strategy_key = normalize_strategy_identifier(info.get("strategy_id"))
        if strategy_key is None:
            strategy_key = normalize_strategy_identifier(strategy_name)
        strategy_identifier = strategy_key
        metrics_owner_hint = normalize_strategy_identifier(info.get("metrics_owner_id"))
        symbol = info.get("symbol")
        if metrics_owner_hint is not None:
            info["metrics_owner_id"] = metrics_owner_hint
        owner_identifier = metrics_owner_hint or strategy_key or normalize_strategy_identifier(strategy_name)
        if owner_identifier is None:
            return
        side = info.get("side")
        if not side:
            side = "SELL" if quantity < 0 else "BUY"
        price = (
            _coerce_float(payload.get("fill_price"))
            or _coerce_float(payload.get("last_fill_price"))
            or _coerce_float(payload.get("avg_fill_price"))
            or 0.0
        )
        metadata: dict[str, Any] = {
            "order_id": payload.get("id"),
            "ib_order_id": payload.get("ib_order_id"),
            "status": payload.get("status"),
        }
        if symbol:
            metadata["symbol"] = symbol
        metadata["metrics_owner_id"] = owner_identifier
        if strategy_name:
            metadata["strategy_name"] = strategy_name
        if price and math.isfinite(float(price)):
            metadata["avg_fill_price"] = float(price)
        if isinstance(timestamp, datetime):
            metadata["filled_at"] = timestamp.astimezone(timezone.utc).isoformat()
        realized_pnl = _extract_pnl_metric(
            payload,
            ("realized_pnl", "realizedPnl", "realizedPNL", "pnl"),
        )
        fill_event = FillEvent(
            strategy_id=str(owner_identifier),
            timestamp=timestamp or datetime.now(timezone.utc),
            quantity=abs(float(quantity)),
            price=float(price or 0.0),
            side=str(side or "").upper() or ("SELL" if quantity < 0 else "BUY"),
            pnl=float(realized_pnl or 0.0),
            order_id=str(payload.get("id")) if payload.get("id") is not None else None,
            metadata=metadata or None,
            strategy_name=strategy_name,
        )
        if self._strategy_repository:
            # Check if strategy is screener
            try:
                # owner_identifier is usually int (strategy_id)
                if isinstance(owner_identifier, int):
                    strategy = await self._strategy_repository.get(owner_identifier)
                    if strategy and strategy.strategy_type == "screener":
                        return
            except Exception:
                # If we can't determine, proceed safely or log? 
                # For now, if repository lookup fails, we assume it's safe to proceed 
                # or we might skip to avoid crashing. 
                # Given the requirement "block all", maybe better to log and skip if uncertain?
                # But blocking valid strategies on error is bad.
                # Let's just log and proceed if error, but here we just pass.
                pass

        await self._performance.update_on_fill(owner_identifier, fill_event)
        await self._publish_metrics_update(
            owner_identifier,
            symbol=str(symbol) if symbol else None,
            strategy_name=strategy_name,
        )
        feedback_repository = self._feedback_repository
        if feedback_repository is not None:
            try:
                await feedback_repository.record_fill(
                    order_id=payload.get("id"),
                    fill_price=float(price) if price is not None else None,
                    fill_quantity=abs(float(quantity)),
                    realized_pnl=float(realized_pnl) if realized_pnl is not None else None,
                    filled_at=timestamp,
                )
            except Exception:  # pragma: no cover - feedback persistence is best-effort
                LOGGER.debug("Failed to update strategy feedback for fill event", exc_info=True)
        risk_manager = self._risk_manager
        if risk_manager is not None and symbol:
            side_norm = str(side).upper()
            signed = abs(quantity) if side_norm == "BUY" else -abs(quantity)
            updated_positions: dict[StrategyIdentifier, float] = {}
            updated_entry_prices: dict[StrategyIdentifier, float | None] = {}

            def _update_position(identifier: StrategyIdentifier) -> None:
                position_key = _strategy_position_key(identifier)
                previous = self._positions.get(position_key, 0.0)
                net_value = previous + signed
                if abs(net_value) < 1e-9:
                    self._positions.pop(position_key, None)
                    self._avg_entry_prices.pop(position_key, None)
                else:
                    self._positions[position_key] = net_value
                if price and math.isfinite(float(price)):
                    updated_avg = _update_average_entry(
                        previous,
                        self._avg_entry_prices.get(position_key),
                        signed,
                        float(price),
                    )
                    if updated_avg is None:
                        self._avg_entry_prices.pop(position_key, None)
                    else:
                        self._avg_entry_prices[position_key] = updated_avg
                updated_entry_prices[identifier] = self._avg_entry_prices.get(position_key)
                updated_positions[identifier] = net_value

            _update_position(owner_identifier)
            if (
                strategy_identifier is not None
                and strategy_identifier != owner_identifier
            ):
                _update_position(strategy_identifier)
            realized_pnl = _extract_pnl_metric(
                payload,
                (
                    "realized_pnl",
                    "realizedPnl",
                    "realizedPNL",
                    "pnl",
                ),
            )
            unrealized_pnl = _extract_pnl_metric(
                payload,
                (
                    "unrealized_pnl",
                    "unrealizedPnl",
                    "unrealizedPNL",
                ),
            )
            identifiers_to_record: list[StrategyIdentifier] = [owner_identifier]
            if (
                strategy_identifier is not None
                and strategy_identifier != owner_identifier
            ):
                identifiers_to_record.append(strategy_identifier)
            for target_identifier in identifiers_to_record:
                net_position = updated_positions.get(target_identifier)
                if net_position is None:
                    continue
                try:
                    await risk_manager.record_execution(
                        target_identifier,
                        symbol=str(symbol),
                        net_position=net_position,
                        realized_pnl=realized_pnl,
                        unrealized_pnl=unrealized_pnl,
                        avg_entry_price=updated_entry_prices.get(target_identifier),
                    )
                except Exception:  # pragma: no cover - defensive logging
                    identifier_label = (
                        strategy_name
                        if (
                            strategy_name
                            and target_identifier == strategy_identifier
                        )
                        else target_identifier
                    )
                    LOGGER.exception(
                        "Failed to record execution for strategy %s",
                    identifier_label,
                    )

    def _is_manual_fill(
        self,
        payload: Mapping[str, Any],
        info: Mapping[str, Any] | None = None,
    ) -> bool:
        if not self._manual_detection_enabled:
            return False
        source = payload.get("order_source")
        if source is None and info is not None:
            source = info.get("order_source")
        if source is None:
            source = _get_metadata_value(payload, "order_source")
        if isinstance(source, str):
            source_token = source.strip().upper()
            if source_token and source_token != OrderSource.STRATEGY.value:
                return True
        invoker_type = payload.get("invoker_type")
        if invoker_type is None and info is not None:
            invoker_type = info.get("invoker_type")
        if invoker_type is None:
            invoker_type = _get_metadata_value(payload, "invoker_type")
        if isinstance(invoker_type, str):
            token = invoker_type.strip().lower()
            if token in {"user", "ui", "manual", "operator"}:
                return True
        return False

    async def _emit_manual_intervention(
        self,
        *,
        payload: Mapping[str, Any],
        info: Mapping[str, Any] | None,
        quantity: float,
        timestamp: datetime,
    ) -> None:
        if not self._manual_detection_enabled:
            return
        strategy_id = normalize_strategy_identifier(payload.get("strategy_id"))
        strategy_name: str | None = None
        symbol = payload.get("symbol")
        if info is not None:
            strategy_name = _normalise_key(info.get("strategy_name")) or strategy_name
            if strategy_id is None:
                strategy_id = normalize_strategy_identifier(
                    info.get("strategy_record_id")
                ) or normalize_strategy_identifier(info.get("strategy_id"))
            if symbol is None:
                symbol = info.get("symbol")
        if strategy_name is None:
            strategy_name = _normalise_key(payload.get("strategy_name"))
        if not isinstance(symbol, str) or not symbol.strip():
            symbol = None
        event = {
            "event": "strategy.intent.manual_intervention_detected",
            "strategy_id": strategy_id,
            "strategy_name": strategy_name,
            "symbol": symbol,
            "fill_delta": float(quantity),
            "timestamp": timestamp.astimezone(timezone.utc).isoformat(),
            "order_source": payload.get("order_source"),
            "invoker_type": payload.get("invoker_type"),
        }
        callback = self._manual_intervention_callback
        if callback is not None:
            try:
                result = callback(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                LOGGER.debug("Failed to process manual intervention callback", exc_info=True)
        try:
            await self._pubsub.publish(self._channel("strategy.status"), event)
        except Exception:
            LOGGER.debug("Failed to publish manual intervention event", exc_info=True)

    async def _publish_metrics_update(
        self,
        strategy_id: StrategyIdentifier,
        *,
        symbol: str | None = None,
        strategy_name: str | None = None,
    ) -> None:
        try:
            latest_metrics = await self._performance.get_realtime_metrics(strategy_id)
        except Exception:
            LOGGER.debug(
                "Failed to collect realtime metrics for strategy %s",
                strategy_id,
                exc_info=True,
            )
            return

        metrics_payload = (
            dict(latest_metrics) if isinstance(latest_metrics, Mapping) else {}
        )
        updated_at = datetime.now(timezone.utc).isoformat()
        payload: dict[str, Any] = {
            "event": "strategy.metric",
            "id": strategy_id,
            "strategy_id": strategy_id,
            "period": "day",
            "metrics": metrics_payload,
            "summary": metrics_payload,
            "performance": {
                "period": "day",
                "summary": metrics_payload,
            },
            "updated_at": updated_at,
        }
        if symbol:
            payload["symbol"] = symbol
        if strategy_name:
            payload["name"] = strategy_name

        try:
            await self._pubsub.publish(self._channel("strategy.metric"), payload)
        except Exception:
            LOGGER.debug(
                "Failed to publish strategy metrics update for strategy %s",
                strategy_id,
                exc_info=True,
            )

    async def _record_news_trade_execution_status(
        self,
        *,
        signal_id: str | None,
        status: str,
        order_id: int | None,
        reason: str | None,
    ) -> None:
        repository = self._news_trade_execution_repository
        if repository is None:
            return
        if signal_id is None or order_id is None:
            return
        try:
            await repository.record_execution(
                signal_id=str(signal_id),
                status=status,
                order_id=order_id,
                reason=reason,
                filled_qty=None,
                filled_price=None,
            )
        except Exception:  # pragma: no cover - best effort persistence
            LOGGER.debug(
                "Failed to persist news trade execution status update", exc_info=True
            )

    def _channel(self, name: str) -> str:
        if self._channel_prefix:
            return f"{self._channel_prefix}{name}"
        return name


def _ensure_mapping(value: Any) -> MutableMapping[str, Any] | None:
    if isinstance(value, MutableMapping):
        return value
    if isinstance(value, Mapping):
        return dict(value)
    return None


def _get_metadata_value(order: Mapping[str, Any], key: str) -> Any:
    metadata = order.get("metadata")
    if isinstance(metadata, Mapping):
        return metadata.get(key)
    return None


def _first_metadata_value(
    order: Mapping[str, Any],
    overrides: Mapping[str, Any] | None,
    *keys: str,
) -> Any:
    for key in keys:
        if key in order:
            return order.get(key)
    metadata = order.get("metadata")
    if isinstance(metadata, Mapping):
        for key in keys:
            if key in metadata:
                return metadata.get(key)
    if isinstance(overrides, Mapping):
        for key in keys:
            if key in overrides:
                return overrides.get(key)
    return None


def _extract_signal_id(metadata: Mapping[str, Any]) -> str | None:
    for key in ("signal_id", "signalId", "signalID", "signal-id"):
        value = metadata.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            value = value.strip()
            if value:
                return value
            continue
        return str(value)
    return None


def _resolve_order_type(value: Any) -> OrderType:
    if isinstance(value, OrderType):
        return value
    if isinstance(value, str) and value:
        try:
            return OrderType(value.upper())
        except ValueError:
            pass
    return OrderType.MARKET


def _coerce_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_pnl_metric(
    payload: Mapping[str, Any], keys: Sequence[str]
) -> float | None:
    for key in keys:
        if key not in payload:
            continue
        value = payload.get(key)
        result = _coerce_float(value)
        if result is not None:
            return result
    return None


def _resolve_status_reason(rejection_reason: Any, event_payload: Any) -> str | None:
    if rejection_reason is not None:
        if isinstance(rejection_reason, str):
            text = rejection_reason.strip()
            if text:
                return text
        else:
            return str(rejection_reason)
    if isinstance(event_payload, Mapping):
        for key in ("reason", "message", "error", "detail"):
            value = event_payload.get(key)
            if value is None:
                continue
            if isinstance(value, str):
                text = value.strip()
                if text:
                    return text
            else:
                return str(value)
    return None


def _is_expected_order_rejection(exc: OrdersClientError) -> bool:
    if not isinstance(exc, OrdersClientResponseError):
        return False
    if int(getattr(exc, "status_code", 0)) != 400:
        return False
    code = _extract_orders_error_code(getattr(exc, "detail", None))
    if code is None:
        return False
    return code in EXPECTED_ORDER_REJECTION_CODES


def _resolve_orders_error_reason(exc: OrdersClientError) -> str | None:
    if isinstance(exc, OrdersClientResponseError):
        detail = getattr(exc, "detail", None)
        reason = _extract_orders_error_text(detail)
        if reason is not None:
            return reason
    text = str(exc).strip()
    return text or None


def _extract_orders_error_code(detail: Any) -> str | None:
    if isinstance(detail, str):
        token = detail.strip().lower()
        return token or None
    if isinstance(detail, Mapping):
        for key in ("code", "error_code", "reason_code"):
            value = detail.get(key)
            if isinstance(value, str):
                token = value.strip().lower()
                if token:
                    return token
        for key in ("detail", "error", "reason"):
            value = detail.get(key)
            if isinstance(value, str):
                token = value.strip().lower()
                if token:
                    return token
    return None


def _extract_orders_error_text(detail: Any) -> str | None:
    if isinstance(detail, str):
        text = detail.strip()
        return text or None
    if isinstance(detail, Mapping):
        for key in ("detail", "message", "error", "reason"):
            value = detail.get(key)
            if isinstance(value, str):
                text = value.strip()
                if text:
                    return text
        return str(dict(detail))
    return None


def _coerce_optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text or not text.isdigit():
            return None
        return int(text)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _strategy_identifier(strategy: BaseStrategy) -> StrategyIdentifier:
    identifier = normalize_strategy_identifier(getattr(strategy, "identifier", None))
    if identifier is not None:
        strategy.identifier = identifier
        return identifier
    slug = normalize_strategy_identifier(strategy.name)
    if slug is not None:
        return slug
    return strategy.name


def _telemetry_strategy_candidates(
    strategy: BaseStrategy,
    *,
    primary: StrategyIdentifier | None = None,
) -> tuple[StrategyIdentifier, ...]:
    candidates: list[StrategyIdentifier] = []

    def _add(value: Any) -> None:
        normalized = normalize_strategy_identifier(value)
        if normalized is None:
            return
        if normalized not in candidates:
            candidates.append(normalized)

    _add(primary)
    _add(getattr(strategy, "identifier", None))
    _add(strategy.name)
    symbol = getattr(strategy, "symbol", None)
    interval = getattr(strategy, "interval", None)
    symbol_text = symbol.strip().upper() if isinstance(symbol, str) else None
    interval_text = interval.strip() if isinstance(interval, str) else None
    if symbol_text and interval_text:
        _add(f"{strategy.name}:{symbol_text}:{interval_text}")
    return tuple(candidates)


def _normalise_key(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, str) and value:
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            timestamp = datetime.now(timezone.utc)
    else:
        timestamp = datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    else:
        timestamp = timestamp.astimezone(timezone.utc)
    return timestamp


def _strategy_position_key(identifier: StrategyIdentifier | None) -> str:
    if isinstance(identifier, int):
        return f"id:{identifier}"
    if isinstance(identifier, str) and identifier:
        return f"name:{identifier}"
    return "unknown"


def _update_average_entry(
    previous_position: float,
    previous_average: float | None,
    fill_delta: float,
    fill_price: float,
) -> float | None:
    try:
        prev_pos = float(previous_position)
        delta = float(fill_delta)
        price = float(fill_price)
    except (TypeError, ValueError):
        return previous_average

    new_position = prev_pos + delta
    if abs(new_position) < 1e-9:
        return None

    if abs(prev_pos) < 1e-9 or previous_average is None:
        return price

    if prev_pos > 0 > new_position or prev_pos < 0 < new_position:
        return price

    weight_prev = abs(prev_pos)
    weight_fill = abs(delta)
    if weight_prev + weight_fill < 1e-9:
        return previous_average

    try:
        return (float(previous_average) * weight_prev + price * weight_fill) / (
            weight_prev + weight_fill
        )
    except Exception:
        return previous_average
