"""Resource container for the strategy service."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import inspect
import logging
import re
import time
import threading
import math
import httpx
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import (
    Any,
    Awaitable,
    Callable,
    FrozenSet,
    Iterable,
    Mapping,
    Sequence,
    TYPE_CHECKING,
)
from concurrent.futures import CancelledError as _ThreadCancelledError
from concurrent.futures import Future as _ThreadFuture
from zoneinfo import ZoneInfo

from .discovery import discover_strategy_templates
from .metrics import (
    InMemoryMetricsStore,
    StrategyMetricsScheduler,
    StrategyPerformanceService,
)
from .metrics_store import RedisMetricsStore
from .performance_repository import (
    FillQueryResult,
    OrderPageResult,
    StrategyPerformanceRepository,
)
from .runtime import DomRuntimeTelemetryService
from .runtime_simulation_repository import StrategyRuntimeSimulationRepository
from .dom_service import RedisDomService
from .registry import StrategyConfigModel, StrategyRegistry
from .repository import (
    StrategyRepository,
    StrategyRiskSettingsRecord,
    StrategyRiskSettingsRepository,
)
from .runner import StrategyRunner
from .guardrails import StrategyGuardrails, StrategyGuardrailsConfig
from .base import BaseStrategy, StrategyError, StrategyManager, StrategyRegistrationError
from .orders_client import (
    AsyncOrdersClient,
    OrderSubmissionRequest,
    PositionProvider,
    StrategyOrderExecutor,
)
from .types import StrategyIdentifier, normalize_strategy_identifier

from ati_shared_sdk.app_logging.config import LoggingConfig
from ati_shared_sdk.data_layer import (
    DataSourceManagerProtocol,
    RedisDataLayerManager,
    is_unified_mode,
    reset_data_source_manager,
    set_data_source_manager,
)
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.database import StrategyFeedbackRepository
from ati_shared_sdk.common.audit import AuditEventReporter
from ati_shared_sdk.common.broker.asset_capability import normalize_asset_class
from ati_shared_sdk.common.market_hours import is_market_open, next_market_open
from ati_shared_sdk.common.predictive_runtime import FusionConfig
from ati_shared_sdk.common.market_data.bootstrap import (
    MarketDataSubscriptionBootstrapper,
    SubscriptionEnsureResult,
    _compose_metadata_payload,
    RetryPolicy,
)
from ati_shared_sdk.common.market_data.metrics import SubscriptionHealthMetrics
from ati_shared_sdk.common.market_data.api import (
    MarketDataHistoryCacheSyncRequest,
    MarketDataHistoryCacheTarget,
    MarketDataServiceClient,
    MarketDataServiceUnavailable,
    MarketDataServiceResponseError,
)
from ati_shared_sdk.common.market_data.timeframes import coerce_supported_bar_timeframe as _coerce_supported_bar_timeframe
from ati_shared_sdk.common.account_api import (
    AccountServiceClient,
    AccountServiceResponseError,
    AccountServiceUnavailable,
)
from ati_shared_sdk.common.risk_api import (
    ExitIntentPayload,
    RiskServiceClient,
)
from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.risk.strategy_manager import (
    StopHandler,
    StrategyRiskConfig,
    StrategyRiskManager,
)
from ati_shared_sdk.common.strategy_schedule import StrategySchedule

from src.strategy_service.live_strategy_runner import PredictiveLiveStrategyRunner
from src.strategy_service.monitoring import StrategyServiceMonitor
from ati_shared_sdk.shared.service_config import ServiceConfigResolver

if TYPE_CHECKING:
    from src.strategy_service.config import StrategyServiceSettings
    from src.strategy_service.news_trade_execution_repository import (
        NewsTradeExecutionRepository,
    )


__all__ = [
    "StrategyServiceResources",
    "ProtectiveStopHandler",
    "StrategySubscriptionDemand",
]


LOGGER = logging.getLogger(__name__)

_PUBLIC_TEMPLATE_SEED_ORIGIN = "public_template"
_PUBLIC_TEMPLATE_BASE_CLASS_NAMES = {
    "BaseStrategy",
    "CandleSubscriptionStrategy",
    "StrategyTemplate",
}


def _json_safe_public_template_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {
            str(key): _json_safe_public_template_value(item)
            for key, item in value.items()
            if isinstance(key, (str, int, float, bool))
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_safe_public_template_value(item) for item in value]
    return str(value)


def _public_template_default_parameters(instance: BaseStrategy) -> dict[str, Any]:
    defaults: dict[str, Any] = {}
    raw_defaults = getattr(instance, "default_parameters", None)
    if isinstance(raw_defaults, Mapping):
        defaults.update(
            {
                str(key): _json_safe_public_template_value(value)
                for key, value in raw_defaults.items()
                if isinstance(key, str)
            }
        )
    try:
        definitions = instance.get_parameter_definitions()
    except Exception:
        definitions = {}
    if isinstance(definitions, Mapping):
        for key, metadata in definitions.items():
            if not isinstance(key, str) or key in defaults:
                continue
            if isinstance(metadata, Mapping) and "default" in metadata:
                defaults[key] = _json_safe_public_template_value(metadata.get("default"))
                continue
            if hasattr(instance, key):
                defaults[key] = _json_safe_public_template_value(getattr(instance, key))
    return defaults


def _build_public_template_seed_config(
    identifier: str,
    template_cls: type[BaseStrategy],
) -> StrategyConfigModel | None:
    class_name = getattr(template_cls, "__name__", "")
    if class_name in _PUBLIC_TEMPLATE_BASE_CLASS_NAMES:
        return None
    try:
        instance = template_cls(name=identifier)
    except Exception:
        LOGGER.exception("Failed to instantiate public strategy template '%s'", identifier)
        return None
    file_path = str(getattr(instance, "file_path", "") or "").strip()
    if not file_path:
        return None
    parameters = _public_template_default_parameters(instance)
    primary_symbol = None
    symbol = parameters.get("symbol")
    if isinstance(symbol, str) and symbol.strip():
        primary_symbol = symbol.strip().upper()
    return StrategyConfigModel(
        strategy_type=identifier,
        strategy_origin=_PUBLIC_TEMPLATE_SEED_ORIGIN,
        title=str(getattr(instance, "name", "") or identifier).strip() or identifier,
        description=str(getattr(instance, "description", "") or "").strip() or None,
        enabled=False,
        parameters=parameters,
        file_path=file_path,
        primary_symbol=primary_symbol,
    )


def _strategy_seed_asset_class(
    instance: BaseStrategy,
    *,
    symbol: str,
    parameters: Mapping[str, Any],
) -> str | None:
    for key in (
        "primary_sec_type",
        "sec_type",
        "sectype",
        "secType",
        "asset_class",
        "assetClass",
    ):
        asset_class = normalize_asset_class(parameters.get(key))
        if asset_class:
            return asset_class
    symbol_text = str(symbol or "").strip().upper()
    if not symbol_text:
        return None
    if _extract_future_root(symbol_text) in _INDEX_FUTURE_METADATA:
        return "FUT"
    if symbol_text.endswith(("USDT", "USDC")):
        return "CRYPTO"
    resolver = getattr(instance, "_resolve_instrument", None)
    if callable(resolver):
        try:
            _exchange, sec_type = resolver(symbol_text)
        except Exception:
            sec_type = None
        asset_class = normalize_asset_class(sec_type)
        if asset_class:
            return asset_class
    return "STK"


def _adapt_public_template_seed_config(
    config: StrategyConfigModel,
    *,
    instance: BaseStrategy,
    broker_manifest: Mapping[str, Any],
) -> StrategyConfigModel:
    capabilities = broker_manifest.get("capabilities")
    if not isinstance(capabilities, Mapping):
        raise ValueError(
            "broker manifest capabilities are required for strategy template import"
        )
    environment = str(capabilities.get("environment") or "").strip().upper()
    if environment == "SIMULATED":
        return config
    supported_assets = {
        normalize_asset_class(asset_class)
        for asset_class in capabilities.get("asset_classes", ())
        if normalize_asset_class(asset_class)
    }
    parameters = dict(config.parameters)
    symbol = str(parameters.get("symbol") or config.primary_symbol or "").strip().upper()
    asset_class = _strategy_seed_asset_class(
        instance,
        symbol=symbol,
        parameters=parameters,
    )
    if not asset_class or asset_class in supported_assets:
        return config

    default_asset_class = normalize_asset_class(capabilities.get("default_asset_class"))
    raw_examples = capabilities.get("symbol_examples")
    examples = raw_examples if isinstance(raw_examples, Mapping) else {}
    raw_symbols = examples.get(default_asset_class)
    recommended_symbols = (
        [
            str(item).strip().upper()
            for item in raw_symbols
            if str(item).strip()
        ]
        if isinstance(raw_symbols, Sequence)
        and not isinstance(raw_symbols, (str, bytes, bytearray))
        else []
    )
    if default_asset_class not in supported_assets or not recommended_symbols:
        raise ValueError(
            f"active broker does not support {asset_class} and provides no configured replacement symbols"
        )
    selection_index = int(
        hashlib.sha1(config.strategy_type.encode("utf-8")).hexdigest()[:8],
        16,
    ) % len(recommended_symbols)
    replacement_symbol = recommended_symbols[selection_index]
    parameters["symbol"] = replacement_symbol
    parameters["sec_type"] = default_asset_class
    return config.model_copy(
        update={
            "parameters": parameters,
            "primary_symbol": replacement_symbol,
        }
    )


_MARKET_DATA_OWNER_ID = "strategy-service"
_MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP = 20.0
_MARKET_DATA_COORDINATOR_CALL_TIMEOUT_CAP = 20.0

_FUTURE_MONTH_CODES = "FGHJKMNQUVXZ"


def _market_data_health_payload_ready(payload: Mapping[str, Any]) -> tuple[bool, str | None]:
    status = str(payload.get("status") or "").strip().lower()
    stream_status = str(payload.get("stream_status") or "").strip().lower()
    dependencies = payload.get("dependencies")
    if not isinstance(dependencies, Mapping):
        if status == "ok":
            return True, None
        if stream_status == "degraded":
            return True, None
        return False, f"market_data_{status or 'unknown'}"

    provider_ready = bool(dependencies.get("provider"))
    indexer_ready = bool(dependencies.get("indexer"))
    upstream = payload.get("upstream")
    ib_connection_required = True
    if isinstance(upstream, Mapping):
        ib_connection_required = bool(upstream.get("ib_connection_required", True))
    ib_ready = True if not ib_connection_required else bool(dependencies.get("ib"))

    if provider_ready and indexer_ready and ib_ready:
        return True, None
    return False, f"market_data_{status or 'unknown'}"


@dataclass(slots=True)
class ThresholdModelHttpClient:
    endpoint: str
    timeout: float = 0.25
    auth_token: str | None = None

    def __post_init__(self) -> None:
        self.endpoint = self.endpoint.strip()
        self.timeout = max(0.0, float(self.timeout))
        if self.auth_token is not None:
            token = self.auth_token.strip()
            self.auth_token = token or None

    def predict_thresholds(self, features: Mapping[str, float]) -> Mapping[str, float]:
        if not self.endpoint:
            return {}
        headers: dict[str, str] = {}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        timeout = self.timeout or None
        payload = {"features": dict(features)}
        with httpx.Client(timeout=timeout) as client:
            response = client.post(self.endpoint, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, Mapping):
            return {}
        candidate = data.get("thresholds") if "thresholds" in data else data
        if not isinstance(candidate, Mapping):
            return {}
        result: dict[str, float] = {}
        for key, value in candidate.items():
            if not isinstance(key, str):
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(numeric):
                result[key] = numeric
        return result
_MONTH_TO_CODE: dict[int, str] = {
    1: "F",
    2: "G",
    3: "H",
    4: "J",
    5: "K",
    6: "M",
    7: "N",
    8: "Q",
    9: "U",
    10: "V",
    11: "X",
    12: "Z",
}
_CODE_TO_MONTH: dict[str, int] = {code: month for month, code in _MONTH_TO_CODE.items()}

_INDEX_FUTURE_METADATA: Mapping[str, Mapping[str, str]] = {
    "ES": {"exchange": "CME", "multiplier": "50", "tradingClass": "ES"},
    "MES": {"exchange": "CME", "multiplier": "5", "tradingClass": "MES"},
    "NQ": {"exchange": "CME", "multiplier": "20", "tradingClass": "NQ"},
    "MNQ": {"exchange": "CME", "multiplier": "2", "tradingClass": "MNQ"},
    "YM": {"exchange": "CBOT", "multiplier": "5", "tradingClass": "YM"},
    "MYM": {"exchange": "CBOT", "multiplier": "0.5", "tradingClass": "MYM"},
    "RTY": {"exchange": "CME", "multiplier": "50", "tradingClass": "RTY"},
    "M2K": {"exchange": "CME", "multiplier": "5", "tradingClass": "M2K"},
}


def _resolve_market_data_subscription_timeout(value: Any) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        timeout = _MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP
    if timeout <= 0:
        timeout = _MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP
    return min(timeout, _MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP)


def _build_market_data_subscription_retry_policy() -> RetryPolicy:
    # Market-data subscription can temporarily stall while IB reconnects.
    # Use a small bounded retry window instead of failing on the first timeout.
    return RetryPolicy(
        max_attempts=3,
        initial_delay=0.5,
        backoff_multiplier=2.0,
        max_delay=2.0,
    )


def _handle_threadsafe_result(future: _ThreadFuture[Any], *, context: str) -> None:
    try:
        future.result()
    except _ThreadCancelledError:
        LOGGER.debug("%s (cancelled)", context)
    except Exception:
        LOGGER.exception(context)


 


class _CrossLoopAsyncLock:
    """Loop-agnostic async lock backed by a thread lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    async def acquire(self) -> None:
        while True:
            if self._lock.acquire(blocking=False):
                return
            await asyncio.sleep(0.001)

    def release(self) -> None:
        self._lock.release()

    async def __aenter__(self) -> "_CrossLoopAsyncLock":
        await self.acquire()
        return self

    async def __aexit__(self, *_: object) -> None:
        self.release()


class _EmptyPerformanceRepository:
    """Fallback repository used when no database is configured."""

    async def fetch_fills(
        self,
        strategy_id: int | str,
        *,
        start: datetime | None = None,
    ) -> FillQueryResult:
        if LOGGER.isEnabledFor(logging.INFO):
            LOGGER.info(
                "Performance repository unavailable; returning empty fills for strategy=%s (start=%s)",
                strategy_id,
                start.isoformat() if start else None,
            )
        return FillQueryResult(fills=[], last_fill_at=None)

    async def fetch_orders_page(
        self,
        strategy_id: int | str,
        *,
        start: datetime | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> OrderPageResult:
        return OrderPageResult(
            items=[],
            total=0,
            page=page,
            page_size=page_size,
            last_fill_at=None,
        )

    async def latest_fill_timestamp(
        self,
        strategy_id: int | str,
        *,
        start: datetime | None = None,
    ) -> datetime | None:
        return None


def _normalise_symbol(symbol: str | None) -> str | None:
    if symbol is None:
        return None
    cleaned = symbol.strip().upper()
    return cleaned or None


def _normalise_timeframe(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned.startswith("bar_"):
        return cleaned
    if cleaned[0].isdigit():
        return f"bar_{cleaned}"
    return cleaned


def _infer_timeframe_from_subscription_payload(config: Any, symbol: str) -> str | None:
    timeframe_value = getattr(config, "timeframe", None)
    if timeframe_value is not None:
        timeframe_text = str(timeframe_value).strip()
        if timeframe_text:
            return _normalise_timeframe(timeframe_text)

    metadata_value = getattr(config, "metadata", None)
    if isinstance(metadata_value, Mapping):
        candidate = metadata_value.get("timeframe") or metadata_value.get("bar_timeframe")
        if candidate is not None:
            candidate_text = str(candidate).strip()
            if candidate_text:
                normalised = _normalise_timeframe(candidate_text)
                if normalised:
                    return normalised

    def _subscriber_timeframe(entries: Any) -> str | None:
        if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
            return None
        for entry in entries:
            if isinstance(entry, Mapping):
                payload = entry
            else:
                model_dump = getattr(entry, "model_dump", None)
                if callable(model_dump):
                    payload = model_dump(mode="python", exclude_none=True)
                else:
                    payload = None
            if not isinstance(payload, Mapping):
                continue
            for candidate in (
                payload.get("timeframe"),
                payload.get("bar_timeframe"),
            ):
                if candidate is None:
                    continue
                candidate_text = str(candidate).strip()
                if candidate_text:
                    normalised = _normalise_timeframe(candidate_text)
                    if normalised:
                        return normalised
            metadata = payload.get("metadata")
            if isinstance(metadata, Mapping):
                for candidate in (
                    metadata.get("timeframe"),
                    metadata.get("bar_timeframe"),
                ):
                    if candidate is None:
                        continue
                    candidate_text = str(candidate).strip()
                    if candidate_text:
                        normalised = _normalise_timeframe(candidate_text)
                        if normalised:
                            return normalised
            attachments = payload.get("attachments")
            if isinstance(attachments, Sequence) and not isinstance(
                attachments, (str, bytes)
            ):
                for attachment in attachments:
                    if not isinstance(attachment, Mapping):
                        continue
                    for candidate in (
                        attachment.get("timeframe"),
                        attachment.get("bar_timeframe"),
                    ):
                        if candidate is None:
                            continue
                        candidate_text = str(candidate).strip()
                        if candidate_text:
                            normalised = _normalise_timeframe(candidate_text)
                            if normalised:
                                return normalised
                    attachment_metadata = attachment.get("metadata")
                    if not isinstance(attachment_metadata, Mapping):
                        continue
                    for candidate in (
                        attachment_metadata.get("timeframe"),
                        attachment_metadata.get("bar_timeframe"),
                    ):
                        if candidate is None:
                            continue
                        candidate_text = str(candidate).strip()
                        if candidate_text:
                            normalised = _normalise_timeframe(candidate_text)
                            if normalised:
                                return normalised
        return None

    subscriber_timeframe = _subscriber_timeframe(
        getattr(config, "bar_subscribers", None)
    ) or _subscriber_timeframe(getattr(config, "subscribers", None))
    if subscriber_timeframe:
        return subscriber_timeframe

    subscription_id = getattr(config, "subscription_id", None)
    if isinstance(subscription_id, str):
        subscription_token = subscription_id.strip()
        if "|" in subscription_token:
            for candidate in reversed(
                [part.strip() for part in subscription_token.split("|") if part.strip()]
            ):
                normalised = _normalise_timeframe(candidate)
                if normalised:
                    return normalised

    channels_value = getattr(config, "channels", None)
    if isinstance(channels_value, Sequence) and not isinstance(channels_value, (str, bytes)):
        symbol_upper = symbol.strip().upper()
        bar_prefix = f"market.bar-{symbol_upper}-"
        for item in channels_value:
            channel_text = str(item or "").strip()
            if not channel_text:
                continue
            lowered = channel_text.lower()
            if lowered.startswith(bar_prefix.lower()):
                interval = channel_text[len(bar_prefix) :].strip()
                normalised = _normalise_timeframe(interval)
                if normalised:
                    return normalised

    streams_value = getattr(config, "streams", None)
    if isinstance(streams_value, Mapping):
        bars_value = streams_value.get("bars")
        if isinstance(bars_value, Mapping):
            for candidate in (
                bars_value.get("timeframe"),
                bars_value.get("bar_timeframe"),
                bars_value.get("event_pattern"),
                bars_value.get("channel"),
                bars_value.get("subscription_channel"),
            ):
                if not isinstance(candidate, str):
                    continue
                candidate_text = candidate.strip()
                if not candidate_text:
                    continue
                symbol_upper = symbol.strip().upper()
                bar_prefix = f"market.bar-{symbol_upper}-"
                if candidate_text.lower().startswith(bar_prefix.lower()):
                    interval = candidate_text[len(bar_prefix) :].strip()
                    normalised = _normalise_timeframe(interval)
                else:
                    normalised = _normalise_timeframe(candidate_text)
                if normalised:
                    return normalised
    return None


def _canonical_stream_name(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if not cleaned:
            return None
        if cleaned in {"bars", "bar", "candle", "candles"}:
            return "bar"
        if cleaned in {"dom", "depth", "order_book", "book"}:
            return "dom"
        if cleaned in {"latest_price", "latest-price", "price", "quote", "quotes"}:
            return "latest_price"
        if cleaned in {"ticker", "tick", "ticks"}:
            return "latest_price"
        return cleaned
    return None


def _parse_timestamp(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


def _coerce_float(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_future_root(symbol: str | None) -> str:
    if symbol is None:
        return ""
    token = str(symbol).strip().upper()
    if token.startswith("FUT:"):
        token = token[4:]
    if not token:
        return ""
    known_roots = tuple(sorted(_INDEX_FUTURE_METADATA.keys(), key=len, reverse=True))
    for root in known_roots:
        if token.startswith(root):
            return root
    letters = "".join(ch for ch in token if ch.isalpha())
    has_digits = any(ch.isdigit() for ch in token)
    if has_digits and letters:
        month_code = letters[-1]
        if month_code in _FUTURE_MONTH_CODES and len(letters) > 1:
            return letters[:-1]
    return letters


def _metadata_keys(metadata: Mapping[str, Any]) -> set[str]:
    return {str(key).lower() for key in metadata.keys()}


def _metadata_value(metadata: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        if key in metadata:
            value = metadata[key]
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
        lowered = key.lower()
        for candidate_key, candidate_value in metadata.items():
            if str(candidate_key).lower() != lowered:
                continue
            if candidate_value is None:
                continue
            text = str(candidate_value).strip()
            if text:
                return text
    return None


def _third_friday(year: int, month: int) -> date:
    first_day = date(year, month, 1)
    days_until_friday = (4 - first_day.weekday()) % 7
    first_friday = first_day + timedelta(days=days_until_friday)
    return first_friday + timedelta(days=14)


_NEW_YORK_TZ = ZoneInfo("America/New_York")


def _current_new_york_date() -> date:
    return datetime.now(_NEW_YORK_TZ).date()


def _quarterly_rollover_date(expiry: date) -> date:
    return expiry - timedelta(days=4)


def _resolve_year_from_suffix(year_code: str, *, today: date | None = None) -> int | None:
    if not year_code or not year_code.isdigit():
        return None
    if today is None:
        today = _current_new_york_date()
    digits = len(year_code)
    suffix = int(year_code)
    if digits >= 4:
        return suffix
    current_year = today.year
    base = current_year - (current_year % (10**digits))
    year = base + suffix
    while year < current_year - 1:
        year += 10**digits
    return year


def _nearest_quarterly_expiry(*, today: date | None = None, offset: int = 0) -> date:
    if today is None:
        today = _current_new_york_date()
    quarter_offset = max(0, int(offset))
    year = today.year
    while True:
        for month in (3, 6, 9, 12):
            expiry = _third_friday(year, month)
            if today >= _quarterly_rollover_date(expiry):
                continue
            if quarter_offset:
                quarter_offset -= 1
                continue
            return expiry
        year += 1


def _contract_from_symbol(symbol: str, *, today: date | None = None) -> tuple[date, str] | None:
    token = str(symbol).strip().upper()
    if token.startswith("FUT:"):
        token = token[4:]
    if not token:
        return None
    match = re.match(r"^[A-Z]{1,5}([FGHJKMNQUVXZ])(\d{1,4})$", token)
    if not match:
        return None
    month_code, year_code = match.groups()
    month = _CODE_TO_MONTH.get(month_code)
    if month is None:
        return None
    year = _resolve_year_from_suffix(year_code, today=today)
    if year is None:
        return None
    expiry = _third_friday(year, month)
    return expiry, month_code


def _infer_future_contract_details(
    symbol: str,
    metadata: Mapping[str, Any],
    *,
    today: date | None = None,
    root: str | None = None,
) -> tuple[str, str, str] | None:
    expiry_info = _contract_from_symbol(symbol, today=today)
    if expiry_info is None:
        offset_value = _metadata_value(metadata, "expiry_offset", "front_month_offset")
        try:
            offset = int(offset_value) if offset_value is not None else 0
        except (TypeError, ValueError):
            offset = 0
        expiry_date = _nearest_quarterly_expiry(today=today, offset=offset)
        month_code = _MONTH_TO_CODE.get(expiry_date.month)
        if month_code is None:
            return None
        year_suffix = str(expiry_date.year)[-1]
        local_symbol = f"{root or _extract_future_root(symbol)}{month_code}{year_suffix}"
        contract_month = expiry_date.strftime("%Y%m")
        return expiry_date.strftime("%Y%m%d"), contract_month, local_symbol

    expiry_date, month_code = expiry_info
    year_suffix_value = symbol.strip().upper()
    year_suffix_match = re.search(r"(\d{1,4})$", year_suffix_value)
    if year_suffix_match:
        year_suffix = year_suffix_match.group(1)[-1]
    else:
        year_suffix = str(expiry_date.year)[-1]
    local_symbol = f"{root or _extract_future_root(symbol)}{month_code}{year_suffix}"
    contract_month = expiry_date.strftime("%Y%m")
    return expiry_date.strftime("%Y%m%d"), contract_month, local_symbol


def _resolve_future_contract_metadata(
    symbol: str,
    metadata: Mapping[str, Any],
) -> dict[str, str]:
    sec_type = _metadata_value(metadata, "sec_type", "sectype", "secType")
    root = _extract_future_root(symbol)
    if not root:
        trading_class = _metadata_value(metadata, "trading_class", "tradingClass")
        if trading_class:
            root = trading_class.upper()
    is_future = sec_type == "FUT" or root in _INDEX_FUTURE_METADATA
    if not is_future:
        return {}

    details = _INDEX_FUTURE_METADATA.get(root, {})
    lower_keys = _metadata_keys(metadata)
    resolved: dict[str, str] = {}

    if "sec_type" not in lower_keys and "sectype" not in lower_keys:
        resolved["sec_type"] = "FUT"

    exchange = _metadata_value(metadata, "exchange")
    if not exchange and details.get("exchange") and "exchange" not in lower_keys:
        resolved["exchange"] = details["exchange"]

    trading_class = _metadata_value(metadata, "trading_class", "tradingClass")
    if not trading_class:
        trading_class = details.get("tradingClass") or root
    if trading_class and "tradingclass" not in lower_keys:
        resolved["tradingClass"] = trading_class.upper()

    multiplier = _metadata_value(metadata, "multiplier")
    if not multiplier:
        multiplier = details.get("multiplier")
    if multiplier and "multiplier" not in lower_keys:
        resolved["multiplier"] = str(multiplier)

    has_expiry = any(
        key in lower_keys
        for key in (
            "lasttradedateorcontractmonth",
            "contractmonth",
            "expiry",
        )
    )
    if not has_expiry:
        inferred = _infer_future_contract_details(symbol, metadata, root=root)
        if inferred is not None:
            expiry, contract_month, local_symbol = inferred
            resolved["lastTradeDateOrContractMonth"] = expiry
            resolved.setdefault("contractMonth", contract_month)
            if "localsymbol" not in lower_keys:
                resolved["localSymbol"] = local_symbol
        elif "localsymbol" not in lower_keys:
            local_symbol = _metadata_value(metadata, "local_symbol", "localSymbol")
            if local_symbol:
                resolved["localSymbol"] = local_symbol

    return resolved


class ProtectiveStopHandler:
    """Stop handler that delegates protective exits to the risk exit engine."""

    def __init__(
        self,
        risk_manager: StrategyRiskManager,
        orders_client: AsyncOrdersClient,
        *,
        metadata_provider: Callable[[StrategyIdentifier], Mapping[str, Any]] | None = None,
        logger: logging.Logger | None = None,
        redis_manager: RedisClientManager | None = None,
        position_provider: PositionProvider | None = None,
        exit_intent_recorder: Callable[[Mapping[str, Any]], Awaitable[None] | None] | None = None,
        exit_cooldown_seconds: float = 60.0,
        exit_position_epsilon: float = 1e-4,
    ) -> None:
        self._risk_manager = risk_manager
        self._orders_client = orders_client
        self._metadata_provider = metadata_provider
        self._logger = logger or LOGGER.getChild("ProtectiveStopHandler")
        self._redis_manager = redis_manager
        self._recent_submissions: dict[str, datetime] = {}
        self._position_provider = position_provider
        self._exit_intent_recorder = exit_intent_recorder
        self._exit_cooldown_seconds = max(0.0, float(exit_cooldown_seconds or 0.0))
        self._exit_position_epsilon = max(0.0, float(exit_position_epsilon or 0.0))
        self._exit_cooldown_cache: dict[str, datetime] = {}

    async def trigger_stop(
        self, strategy_id: StrategyIdentifier, symbol: str, reason: str
    ) -> None:
        state = self._risk_manager.current_state(strategy_id)
        if not state:
            self._logger.info(
                "Skipping protective stop for %s; no tracked state", strategy_id
            )
            return
        # Proceed even if strategy is suspended to ensure protective exit
        try:
            net_position = float(state.get("net_position", 0.0) or 0.0)
        except (TypeError, ValueError):
            net_position = 0.0
        if abs(net_position) < 1e-9:
            self._logger.info(
                "Protective stop for %s ignored because position is flat", strategy_id
            )
            return

        account_position = await self._resolve_account_position(strategy_id, symbol)
        if account_position is None:
            self._logger.warning(
                "Protective stop for %s skipped; account position unavailable",
                strategy_id,
            )
            return
        if abs(account_position) <= self._exit_position_epsilon:
            self._logger.info(
                "Protective stop for %s ignored because account position is flat",
                strategy_id,
            )
            return
        net_position = account_position

        side = OrderSide.SELL if net_position > 0 else OrderSide.BUY
        quantity = abs(net_position)
        normalized_strategy_id = (
            normalize_strategy_identifier(strategy_id) or str(strategy_id)
        )
        allowed, dedup_source = await self._acquire_exit_cooldown(
            strategy_id=normalized_strategy_id,
            symbol=symbol,
        )
        if not allowed:
            self._logger.warning(
                "Suppressing protective stop for %s on %s due to cooldown",
                strategy_id,
                symbol,
                extra={
                    "event": "strategy.protective_stop.suppressed",
                    "payload": {
                        "strategy_id": normalized_strategy_id,
                        "symbol": symbol,
                        "reason": reason,
                        "dedup": dedup_source,
                    },
                },
            )
            return
        metadata = self._contract_metadata(strategy_id, symbol)
        strategy_name = (
            _metadata_value(metadata, "strategy_name", "strategyName")
            if metadata
            else None
        )
        recorder = self._exit_intent_recorder
        if recorder is None:
            self._logger.error(
                "Protective stop for %s rejected because risk exit intent recorder is unavailable",
                strategy_id,
                extra={
                    "event": "strategy.protective_stop.failed",
                    "payload": {
                        "strategy_id": normalized_strategy_id,
                        "symbol": symbol,
                        "side": side.value,
                        "quantity": quantity,
                        "reason": reason,
                        "error": "risk_exit_intent_unavailable",
                    },
                },
            )
            return

        # Deduplicate protective stops across strategies for the same symbol
        try:
            now = datetime.now(timezone.utc)
            lock_key = f"strategy:protective_stop:lock:{symbol}"
            lock_val = f"{normalized_strategy_id}:{side.value}:{quantity}:{int(now.timestamp())}"
            acquired: bool | None = None
            if self._redis_manager is not None:
                try:
                    client = await self._redis_manager.get_client()
                    acquired = bool(await client.set(lock_key, lock_val, nx=True, ex=30))
                except Exception:
                    acquired = None

            if acquired is True:
                self._recent_submissions[symbol] = now
            elif acquired is False:
                self._logger.warning(
                    "Suppressing duplicate protective stop for %s on %s (redis lock)",
                    strategy_id,
                    symbol,
                    extra={
                        "event": "strategy.protective_stop.suppressed",
                        "payload": {
                            "strategy_id": normalized_strategy_id,
                            "symbol": symbol,
                            "side": side.value,
                            "quantity": quantity,
                            "reason": reason,
                            "dedup": "redis",
                        },
                    },
                )
                return
            else:
                # Fallback in-memory 30s TTL
                last = self._recent_submissions.get(symbol)
                if last is not None and (now - last).total_seconds() < 30.0:
                    self._logger.warning(
                        "Suppressing duplicate protective stop for %s on %s within TTL",
                        strategy_id,
                        symbol,
                        extra={
                            "event": "strategy.protective_stop.suppressed",
                            "payload": {
                                "strategy_id": normalized_strategy_id,
                                "symbol": symbol,
                                "side": side.value,
                                "quantity": quantity,
                                "reason": reason,
                                "dedup": "memory",
                            },
                        },
                    )
                    return
                self._recent_submissions[symbol] = now
        except Exception:
            # Defensive: failure to dedup should not prevent stop submission
            pass

        self._logger.warning(
            "Triggering protective stop for %s on %s (side=%s, qty=%.4f, reason=%s)",
            strategy_id,
            symbol,
            side.value,
            quantity,
            reason,
            extra={
                "event": "strategy.protective_stop.triggered",
                "payload": {
                    "strategy_id": normalized_strategy_id,
                    "symbol": symbol,
                    "side": side.value,
                    "quantity": quantity,
                    "reason": reason,
                },
            },
        )

        payload: dict[str, Any] = {
            "symbol": symbol,
            "strategy_id": str(strategy_id),
            "action": "close_position",
            "side": side.value,
            "quantity": float(quantity),
            "reason": "protective_stop",
            "metadata": {
                **dict(metadata),
                "close_position": True,
                "exit_intent": "close_position",
                "protective_stop_reason": reason,
                "origin_strategy_id": normalized_strategy_id,
                "origin_strategy_name": strategy_name or normalized_strategy_id,
                "origin_metrics_owner_id": normalized_strategy_id,
                "notes": self._build_stop_notes(strategy_id, reason, state),
            },
        }

        try:
            result = recorder(payload)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # pragma: no cover - downstream failure path
            self._logger.exception(
                "Protective stop exit intent submission failed for %s", strategy_id,
                extra={
                    "event": "strategy.protective_stop.failed",
                    "payload": {
                        "strategy_id": normalized_strategy_id,
                        "symbol": symbol,
                        "side": side.value,
                        "quantity": quantity,
                        "reason": reason,
                        "error": str(exc),
                        "exception_type": type(exc).__name__,
                    },
                },
            )
        else:
            self._logger.warning(
                "Protective stop delegated to risk exit engine for %s", strategy_id,
                extra={
                    "event": "strategy.protective_stop.completed",
                    "payload": {
                        "strategy_id": normalized_strategy_id,
                        "symbol": symbol,
                        "side": side.value,
                        "quantity": quantity,
                        "reason": reason,
                        "delegated": True,
                    },
                },
            )

    def _contract_metadata(
        self, strategy_id: StrategyIdentifier, symbol: str
    ) -> Mapping[str, str]:
        metadata: dict[str, str] = {}
        provider = self._metadata_provider
        if provider is not None:
            try:
                provided = provider(str(strategy_id))
            except Exception:  # pragma: no cover - defensive guard
                self._logger.exception(
                    "Failed to fetch metadata for protective stop on %s", strategy_id
                )
            else:
                if isinstance(provided, Mapping):
                    for key, value in provided.items():
                        if value is None:
                            continue
                        metadata[str(key)] = str(value)
        resolved = _resolve_future_contract_metadata(symbol, metadata)
        if resolved:
            for key, value in resolved.items():
                if value is None:
                    continue
                metadata[str(key)] = str(value)
        return metadata

    async def _resolve_account_position(
        self,
        strategy_id: StrategyIdentifier,
        symbol: str,
    ) -> float | None:
        provider = self._position_provider
        if provider is None:
            return None

        async def _resolve(*call_args: Any) -> float:
            result = provider(*call_args)
            if inspect.isawaitable(result):
                result = await result
            return float(result)

        try:
            return await _resolve(strategy_id, symbol)
        except TypeError:
            try:
                return await _resolve(symbol)
            except Exception:
                self._logger.exception(
                    "Failed to resolve account position for %s on %s",
                    strategy_id,
                    symbol,
                )
                return None
        except Exception:
            self._logger.exception(
                "Failed to resolve account position for %s on %s",
                strategy_id,
                symbol,
            )
            return None

    def _exit_cooldown_key(self, strategy_id: StrategyIdentifier | str, symbol: str) -> str:
        normalized = normalize_strategy_identifier(strategy_id)
        if normalized is None:
            normalized = str(strategy_id or "unknown")
        return f"strategy.exit.cooldown:{normalized}:{symbol}"

    async def _acquire_exit_cooldown(
        self,
        *,
        strategy_id: StrategyIdentifier | str,
        symbol: str,
    ) -> tuple[bool, str]:
        cooldown = self._exit_cooldown_seconds
        if cooldown <= 0:
            return True, "disabled"
        key = self._exit_cooldown_key(strategy_id, symbol)
        now = datetime.now(timezone.utc)
        if self._redis_manager is not None:
            try:
                client = await self._redis_manager.get_client()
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
        if last is not None and (now - last).total_seconds() < cooldown:
            return False, "memory"
        self._exit_cooldown_cache[key] = now
        return True, "memory"

    def _build_stop_notes(
        self,
        strategy_id: StrategyIdentifier,
        reason: str,
        state: Mapping[str, object] | None,
    ) -> str:
        normalized_id = normalize_strategy_identifier(strategy_id) or str(strategy_id)
        rule_label = {
            "loss_breach": "risk.unrealized_loss_threshold",
            "loss_duration_breach": "risk.unrealized_loss_duration_threshold",
        }.get(reason, f"risk.{reason}")

        unrealized = None
        loss_duration_seconds = None
        if isinstance(state, Mapping):
            try:
                unrealized = float(state.get("unrealized_pnl"))
            except Exception:
                unrealized = None
            try:
                loss_duration_seconds = float(state.get("loss_duration"))
            except Exception:
                loss_duration_seconds = None

        configs = getattr(self._risk_manager, "_configs", {})
        threshold = None
        duration_threshold_seconds = None
        try:
            config = configs.get(normalized_id)
            if config is not None:
                threshold = getattr(config, "max_unrealized_loss", None)
                duration_threshold_seconds = getattr(config, "stop_timeout", None)
        except Exception:
            pass

        parts: list[str] = ["strategy_exit", rule_label]
        if unrealized is not None:
            parts.append(f"unrealized={unrealized:.4f}")
        if threshold is not None:
            parts.append(f"threshold={float(threshold):.4f}")
        if loss_duration_seconds is not None:
            parts.append(f"duration={loss_duration_seconds/60.0:.2f}m")
        if duration_threshold_seconds is not None:
            parts.append(f"limit={float(duration_threshold_seconds)/60.0:.2f}m")
        return " | ".join(parts)

    def _apply_contract_metadata(
        self,
        strategy_id: StrategyIdentifier,
        symbol: str,
        submission: OrderSubmissionRequest,
        *,
        metadata: Mapping[str, str] | None = None,
    ) -> None:
        if metadata is None:
            metadata = self._contract_metadata(strategy_id, symbol)
        if not metadata:
            return

        exchange = _metadata_value(metadata, "exchange")
        if exchange:
            submission.exchange = exchange

        currency = _metadata_value(metadata, "currency")
        if currency:
            submission.currency = currency

        sec_type = _metadata_value(metadata, "sec_type", "sectype", "secType")
        if sec_type:
            submission.sec_type = sec_type

        trading_class = _metadata_value(metadata, "trading_class", "tradingClass")
        if trading_class:
            submission.trading_class = trading_class

        local_symbol = _metadata_value(metadata, "local_symbol", "localSymbol")
        if local_symbol:
            submission.local_symbol = local_symbol

        multiplier = _metadata_value(metadata, "multiplier")
        if multiplier:
            submission.multiplier = multiplier

        expiry = (
            _metadata_value(metadata, "lastTradeDateOrContractMonth")
            or _metadata_value(metadata, "contractMonth")
            or _metadata_value(metadata, "expiry")
        )
        if expiry:
            submission.last_trade_date = expiry

        strategy_name = _metadata_value(metadata, "strategy_name", "strategyName")
        if strategy_name:
            submission.strategy_name = strategy_name


class StrategyMarketDataCoordinator:
    """Track strategy lifecycles and manage shared market data subscriptions."""

    @dataclass(slots=True)
    class EnsureOutcome:
        success: bool
        cause_code: str | None = None
        message: str | None = None
        subscription_id: str | None = None

    @dataclass(slots=True)
    class _SubscriberInfo:
        streams: FrozenSet[str] = field(default_factory=frozenset)
        metadata: dict[str, Any] = field(default_factory=dict)

    @dataclass(slots=True)
    class _SubscriptionState:
        total: int = 0
        stream_counts: Counter[str] = field(default_factory=Counter)
        active_streams: FrozenSet[str] = field(default_factory=frozenset)
        disabled_streams: set[str] = field(default_factory=set)
        channels: dict[str, str] = field(default_factory=dict)
        subscribers: dict[str, "StrategyMarketDataCoordinator._SubscriberInfo"] = field(
            default_factory=dict
        )
        subscription_id: str | None = None
        started_at: datetime | None = None
        symbol_state: Mapping[str, Any] | None = None
        dom_subscribers: list[dict[str, Any]] = field(default_factory=list)
        ticker_subscribers: list[dict[str, Any]] = field(default_factory=list)
        latest_price_subscribers: list[dict[str, Any]] = field(default_factory=list)
        bar_subscribers: list[dict[str, Any]] = field(default_factory=list)

    @dataclass(slots=True)
    class _StrategyHealth:
        missing_streams: set[str] = field(default_factory=set)
        last_reconcile_at: datetime | None = None
        last_refresh_at: datetime | None = None
        last_retry_at: datetime | None = None
        last_failure_at: datetime | None = None
        last_success_at: datetime | None = None
        last_failure_reason: str | None = None

    def __init__(
        self,
        bootstrapper: MarketDataSubscriptionBootstrapper,
        *,
        owner_id: str,
        throttles: Mapping[str, float | None],
        metrics: SubscriptionHealthMetrics | None = None,
        on_state_change: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        self._bootstrapper = bootstrapper
        self._owner_id = owner_id
        self._throttles = _normalise_subscription_throttles(throttles)
        self._external_call_timeout_seconds = self._resolve_external_call_timeout(
            bootstrapper
        )
        self._strategy_targets: dict[
            str, dict[tuple[str, str | None], StrategySubscriptionDemand]
        ] = {}
        self._subscription_counts: dict[
            tuple[str, str | None], StrategyMarketDataCoordinator._SubscriptionState
        ] = {}
        self._lock = _CrossLoopAsyncLock()
        self._metrics = metrics or SubscriptionHealthMetrics()
        self._strategy_health: dict[str, StrategyMarketDataCoordinator._StrategyHealth] = {}
        self._last_retry_at: datetime | None = None
        self._last_failure_at: datetime | None = None
        self._reconciliation_task: asyncio.Task[None] | None = None
        self._reconciliation_interval: float = 30.0
        self._reconciliation_client: MarketDataServiceClient | None = None
        self._reconciliation_enabled = False
        self._market_data_health_checked_at: float | None = None
        self._market_data_health_ready: bool | None = None
        self._market_data_health_reason: str | None = None
        self._health_facade = SimpleNamespace(
            get_subscription_health=self.get_subscription_health,
            refresh_subscription=self.refresh_subscription,
            ensure_stream_active=self.ensure_stream_active,
            is_strategy_registered=self.is_strategy_registered,
            market_data_ready=self.market_data_ready,
            ensure_bar_subscription=self.ensure_bar_subscription,
        )
        self._on_state_change = on_state_change
        self._subscription_status_callback: Callable[
            [str, str | None, str | None, datetime | None, datetime | None], None
        ] | None = None
        self._data_issue_callback: Callable[
            [
                str,
                str | None,
                str | None,
                str,
                str,
                datetime | None,
                Mapping[str, Any] | None,
            ],
            None,
        ] | None = None
        self._event_loop: asyncio.AbstractEventLoop | None = None
        self._event_loop_thread: threading.Thread | None = None

    @staticmethod
    def _resolve_external_call_timeout(
        bootstrapper: MarketDataSubscriptionBootstrapper,
    ) -> float:
        timeout_value: Any = None
        client = getattr(bootstrapper, "_client", None)
        if client is not None:
            timeout_value = getattr(client, "_timeout", None)
        if isinstance(timeout_value, (int, float)):
            resolved = float(timeout_value)
        elif timeout_value is None:
            resolved = _MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP
        else:
            read_timeout = getattr(timeout_value, "read", None)
            connect_timeout = getattr(timeout_value, "connect", None)
            candidates = [
                value
                for value in (read_timeout, connect_timeout)
                if isinstance(value, (int, float))
            ]
            resolved = float(min(candidates)) if candidates else _MARKET_DATA_SUBSCRIPTION_TIMEOUT_CAP
        resolved = max(1.0, resolved)
        return min(resolved, _MARKET_DATA_COORDINATOR_CALL_TIMEOUT_CAP)

    async def _run_bootstrap_call(
        self,
        operation: Callable[[], Awaitable[Any]],
        *,
        context: str,
    ) -> Any:
        timeout_seconds = self._external_call_timeout_seconds
        try:
            return await asyncio.wait_for(operation(), timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise MarketDataServiceUnavailable(
                (
                    "Market data service request timed out while "
                    f"{context} after {timeout_seconds:.1f}s"
                ),
                retryable=True,
            ) from exc

    @property
    def health_facade(self) -> SimpleNamespace:
        return self._health_facade

    def _get_or_create_health(
        self, strategy_id: str
    ) -> StrategyMarketDataCoordinator._StrategyHealth:
        return self._strategy_health.setdefault(
            strategy_id, StrategyMarketDataCoordinator._StrategyHealth()
        )

    def _export_health(
        self, health: StrategyMarketDataCoordinator._StrategyHealth
    ) -> dict[str, Any]:
        return {
            "missing_streams": sorted(health.missing_streams),
            "last_reconcile_at": health.last_reconcile_at,
            "last_refresh_at": health.last_refresh_at,
            "last_retry_at": health.last_retry_at,
            "last_failure_at": health.last_failure_at,
            "last_success_at": health.last_success_at,
            "last_failure_reason": health.last_failure_reason,
        }

    @staticmethod
    def _normalise_owner_value(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return str(value).strip()

    @staticmethod
    def _extract_owner_prefix(value: str) -> str:
        token = value.strip()
        if not token:
            return ""
        if "::" in token:
            token = token.split("::", 1)[0].strip()
        return token

    @staticmethod
    def _resolve_strategy_source(
        strategy_id: str | None, metadata: Mapping[str, Any] | None, fallback: str
    ) -> str:
        owner_token = str(fallback or "").strip()
        owner_lower = owner_token.lower()
        if metadata:
            raw = (
                metadata.get("strategy_name")
                or metadata.get("strategy")
                or metadata.get("strategyId")
                or metadata.get("strategy_id")
            )
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        if strategy_id and str(strategy_id).strip():
            return str(strategy_id).strip()
        if owner_lower == "strategy-service":
            symbol = ""
            if metadata:
                raw_symbol = metadata.get("symbol")
                if isinstance(raw_symbol, str):
                    symbol = raw_symbol.strip().upper()
            if symbol:
                return f"strategy-{symbol}"
            return "strategy-coordinator"
        return owner_token or "strategy-coordinator"

    def _subscriber_matches_owner(self, entry: Any) -> bool:
        if isinstance(entry, Mapping):
            owner = entry.get("owner_id") or entry.get("ownerId")
            source = entry.get("source")
        else:
            owner = getattr(entry, "owner_id", None)
            if owner is None:
                owner = getattr(entry, "ownerId", None)
            source = getattr(entry, "source", None)
        owner_value = self._normalise_owner_value(owner)
        source_value = self._normalise_owner_value(source)
        if owner_value == self._owner_id or source_value == self._owner_id:
            return True
        owner_prefix = self._extract_owner_prefix(owner_value)
        source_prefix = self._extract_owner_prefix(source_value)
        return owner_prefix == self._owner_id or source_prefix == self._owner_id

    @staticmethod
    def _clone_subscriber_entry(entry: Any) -> dict[str, Any]:
        def _normalize(payload: dict[str, Any]) -> dict[str, Any]:
            if "owner_id" not in payload and "ownerId" in payload:
                payload["owner_id"] = payload.get("ownerId")
            if ("pushed_at" not in payload or payload.get("pushed_at") is None) and "pushedAt" in payload:
                payload["pushed_at"] = payload.get("pushedAt")
            if ("subscribed_at" not in payload or payload.get("subscribed_at") is None) and "subscribedAt" in payload:
                payload["subscribed_at"] = payload.get("subscribedAt")
            if ("timeframe" not in payload or payload.get("timeframe") is None) and "bar_timeframe" in payload:
                payload["timeframe"] = payload.get("bar_timeframe")
            attachments = payload.get("attachments")
            if (
                (payload.get("pushed_at") is None or payload.get("subscribed_at") is None or payload.get("timeframe") is None)
                and isinstance(attachments, Sequence)
                and not isinstance(attachments, (str, bytes, bytearray))
            ):
                latest_pushed: Any = payload.get("pushed_at")
                earliest_subscribed: Any = payload.get("subscribed_at")
                timeframe_value: Any = payload.get("timeframe")
                for attachment in attachments:
                    if not isinstance(attachment, Mapping):
                        continue
                    if timeframe_value is None:
                        timeframe_value = attachment.get("timeframe") or attachment.get("bar_timeframe")
                        attachment_metadata = attachment.get("metadata")
                        if timeframe_value is None and isinstance(attachment_metadata, Mapping):
                            timeframe_value = attachment_metadata.get("timeframe") or attachment_metadata.get("bar_timeframe")
                    if latest_pushed is None:
                        latest_pushed = attachment.get("pushed_at") or attachment.get("pushedAt")
                    if earliest_subscribed is None:
                        earliest_subscribed = attachment.get("subscribed_at") or attachment.get("subscribedAt")
                if payload.get("timeframe") is None and timeframe_value is not None:
                    payload["timeframe"] = timeframe_value
                if payload.get("pushed_at") is None and latest_pushed is not None:
                    payload["pushed_at"] = latest_pushed
                if payload.get("subscribed_at") is None and earliest_subscribed is not None:
                    payload["subscribed_at"] = earliest_subscribed
            return payload

        if isinstance(entry, Mapping):
            return _normalize({key: value for key, value in entry.items()})
        model_dump = getattr(entry, "model_dump", None)
        if callable(model_dump):  # pragma: no cover - defensive for pydantic models
            return _normalize(dict(model_dump()))
        payload: dict[str, Any] = {}
        for key in (
            "stream",
            "owner_id",
            "ownerId",
            "source",
            "reference_count",
            "name",
            "subscribed_at",
            "subscribedAt",
            "pushed_at",
            "pushedAt",
            "features",
            "attachments",
            "metadata",
            "timeframe",
            "bar_timeframe",
        ):
            if hasattr(entry, key):
                payload[key] = getattr(entry, key)
        return _normalize(payload)

    def _extract_owned_subscribers(self, entries: Sequence[Any] | None) -> list[dict[str, Any]]:
        owned: list[dict[str, Any]] = []
        if not entries:
            return owned
        for entry in entries:
            if not self._subscriber_matches_owner(entry):
                continue
            owned.append(self._clone_subscriber_entry(entry))
        return owned

    @staticmethod
    def _subscriber_matches_strategy(entry: Mapping[str, Any], strategy_id: str) -> bool:
        strategy_token = str(strategy_id or "").strip().lower()
        if not strategy_token:
            return False
        for candidate in (
            entry.get("source"),
            entry.get("name"),
        ):
            if isinstance(candidate, str) and candidate.strip().lower() == strategy_token:
                return True
        metadata = entry.get("metadata")
        if isinstance(metadata, Mapping):
            for key in ("strategy", "strategy_name", "strategy_id", "strategyId", "name"):
                candidate = metadata.get(key)
                if isinstance(candidate, str) and candidate.strip().lower() == strategy_token:
                    return True
        attachments = entry.get("attachments")
        if isinstance(attachments, Sequence) and not isinstance(
            attachments, (str, bytes, bytearray)
        ):
            for attachment in attachments:
                if not isinstance(attachment, Mapping):
                    continue
                for candidate in (
                    attachment.get("source"),
                    attachment.get("name"),
                ):
                    if (
                        isinstance(candidate, str)
                        and candidate.strip().lower() == strategy_token
                    ):
                        return True
                attachment_metadata = attachment.get("metadata")
                if isinstance(attachment_metadata, Mapping):
                    for key in (
                        "strategy",
                        "strategy_name",
                        "strategy_id",
                        "strategyId",
                        "name",
                    ):
                        candidate = attachment_metadata.get(key)
                        if (
                            isinstance(candidate, str)
                            and candidate.strip().lower() == strategy_token
                        ):
                            return True
        return False

    @staticmethod
    def _subscriber_last_activity_at(entry: Mapping[str, Any]) -> datetime | None:
        for key in ("pushed_at", "last_data_timestamp", "subscribed_at", "started_at"):
            parsed = _parse_timestamp(entry.get(key))
            if parsed is not None:
                return parsed
        attachments = entry.get("attachments")
        if isinstance(attachments, Sequence) and not isinstance(
            attachments, (str, bytes, bytearray)
        ):
            latest: datetime | None = None
            for attachment in attachments:
                if not isinstance(attachment, Mapping):
                    continue
                for key in ("pushed_at", "last_data_timestamp", "subscribed_at"):
                    parsed = _parse_timestamp(attachment.get(key))
                    if parsed is None:
                        continue
                    if latest is None or parsed > latest:
                        latest = parsed
            if latest is not None:
                return latest
        return None

    @staticmethod
    def _subscriber_timeframe(entry: Mapping[str, Any]) -> str | None:
        for candidate in (
            entry.get("timeframe"),
            entry.get("bar_timeframe"),
        ):
            if candidate is None:
                continue
            candidate_text = str(candidate).strip()
            if candidate_text:
                normalised = _normalise_timeframe(candidate_text)
                if normalised:
                    return normalised
        metadata = entry.get("metadata")
        if isinstance(metadata, Mapping):
            for candidate in (
                metadata.get("timeframe"),
                metadata.get("bar_timeframe"),
            ):
                if candidate is None:
                    continue
                candidate_text = str(candidate).strip()
                if candidate_text:
                    normalised = _normalise_timeframe(candidate_text)
                    if normalised:
                        return normalised
        attachments = entry.get("attachments")
        if isinstance(attachments, Sequence) and not isinstance(
            attachments, (str, bytes, bytearray)
        ):
            for attachment in attachments:
                if not isinstance(attachment, Mapping):
                    continue
                for candidate in (
                    attachment.get("timeframe"),
                    attachment.get("bar_timeframe"),
                ):
                    if candidate is None:
                        continue
                    candidate_text = str(candidate).strip()
                    if candidate_text:
                        normalised = _normalise_timeframe(candidate_text)
                        if normalised:
                            return normalised
                attachment_metadata = attachment.get("metadata")
                if isinstance(attachment_metadata, Mapping):
                    for candidate in (
                        attachment_metadata.get("timeframe"),
                        attachment_metadata.get("bar_timeframe"),
                    ):
                        if candidate is None:
                            continue
                        candidate_text = str(candidate).strip()
                        if candidate_text:
                            normalised = _normalise_timeframe(candidate_text)
                            if normalised:
                                return normalised
        return None


    def set_state_change_callback(
        self, callback: Callable[[], Awaitable[None] | None] | None
    ) -> None:
        self._on_state_change = callback

    def set_subscription_status_callback(
        self,
        callback: Callable[
            [str, str | None, str | None, datetime | None, datetime | None], None
        ]
        | None,
    ) -> None:
        self._subscription_status_callback = callback

    def set_data_issue_callback(
        self,
        callback: Callable[
            [
                str,
                str | None,
                str | None,
                str,
                str,
                datetime | None,
                Mapping[str, Any] | None,
            ],
            None,
        ]
        | None,
    ) -> None:
        self._data_issue_callback = callback

    def _record_subscription_status(
        self,
        strategy_id: str,
        symbol: str | None,
        timeframe: str | None,
        *,
        subscribed_at: datetime | None = None,
        refreshed_at: datetime | None = None,
    ) -> None:
        callback = self._subscription_status_callback
        if callback is None:
            return
        try:
            callback(strategy_id, symbol, timeframe, subscribed_at, refreshed_at)
        except Exception:
            LOGGER.exception(
                "Failed to record subscription status for strategy %s (%s, %s)",
                strategy_id,
                symbol,
                timeframe,
            )

    def _record_data_issue(
        self,
        strategy_id: str | None,
        symbol: str | None,
        timeframe: str | None,
        *,
        message: str,
        code: str,
        timestamp: datetime | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if not strategy_id:
            return
        callback = self._data_issue_callback
        if callback is None:
            return
        try:
            callback(strategy_id, symbol, timeframe, message, code, timestamp, details)
        except Exception:
            LOGGER.exception(
                "Failed to record data issue for strategy %s (%s, %s)",
                strategy_id,
                symbol,
                timeframe,
            )

    def set_event_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._event_loop = loop

    def get_event_loop(self) -> asyncio.AbstractEventLoop | None:
        loop = self._event_loop
        if loop is None or loop.is_closed():
            return None
        if not loop.is_running():
            return None
        return loop

    def _capture_event_loop(
        self, loop: asyncio.AbstractEventLoop | None = None
    ) -> None:
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        if loop is None or loop.is_closed():
            return
        self._event_loop = loop

    async def _invoke_state_change_callback(self) -> None:
        callback = self._on_state_change
        if callback is None:
            return
        try:
            result = callback()
            if inspect.isawaitable(result):
                await result
        except Exception:
            LOGGER.exception(
                "Failed to execute strategy market data state-change callback"
            )

    async def _notify_state_change_async(self) -> None:
        if self._on_state_change is None:
            return
        await self._invoke_state_change_callback()

    def _notify_state_change_from_sync(self) -> None:
        if self._on_state_change is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = self._event_loop
            if loop is None or not loop.is_running() or loop.is_closed():
                try:
                    loop = asyncio.new_event_loop()
                    self._event_loop = loop
                    def _run_loop(target: asyncio.AbstractEventLoop) -> None:
                        asyncio.set_event_loop(target)
                        target.run_forever()
                    thread = threading.Thread(
                        target=_run_loop,
                        name="strategy-market-data-state-loop",
                        args=(loop,),
                        daemon=True,
                    )
                    thread.start()
                    self._event_loop_thread = thread
                except Exception:
                    LOGGER.warning(
                        "Strategy market data state-change callback skipped; event loop unavailable"
                    )
                    return
            future = asyncio.run_coroutine_threadsafe(
                self._invoke_state_change_callback(), loop
            )
            future.add_done_callback(
                lambda fut: _handle_threadsafe_result(
                    fut,
                    context="Failed to execute strategy market data state-change callback",
                )
            )
            return
        loop.create_task(self._invoke_state_change_callback())

    def _record_success_locked(self, strategy_id: str, timestamp: datetime) -> None:
        health = self._get_or_create_health(strategy_id)
        health.missing_streams.clear()
        health.last_success_at = timestamp
        self._notify_state_change_from_sync()

    def _record_failure_locked(
        self, strategy_id: str, timestamp: datetime, reason: str | None = None
    ) -> None:
        health = self._get_or_create_health(strategy_id)
        health.last_failure_at = timestamp
        if reason:
            health.last_failure_reason = reason
        self._notify_state_change_from_sync()

    def _record_refresh_locked(self, strategy_id: str, timestamp: datetime) -> None:
        health = self._get_or_create_health(strategy_id)
        health.last_refresh_at = timestamp
        self._notify_state_change_from_sync()

    def _record_reconcile_locked(
        self, strategy_id: str, missing: Iterable[str], timestamp: datetime
    ) -> None:
        health = self._get_or_create_health(strategy_id)
        health.missing_streams = {stream for stream in missing}
        health.last_reconcile_at = timestamp
        if health.missing_streams:
            health.last_failure_at = timestamp
        else:
            health.last_success_at = timestamp
        self._notify_state_change_from_sync()

    def configure_reconciliation(
        self,
        *,
        client: MarketDataServiceClient | None,
        interval: float | None = None,
    ) -> None:
        if interval is not None:
            try:
                interval_value = float(interval)
            except (TypeError, ValueError):  # pragma: no cover - defensive parsing
                interval_value = self._reconciliation_interval
            else:
                interval_value = max(interval_value, 5.0)
            self._reconciliation_interval = interval_value
        self._reconciliation_client = client
        self._reconciliation_enabled = client is not None
        if not self._reconciliation_enabled:
            task = self._reconciliation_task
            if task is not None:
                task.cancel()
            self._reconciliation_task = None
            return
        self._maybe_start_reconciliation_task()

    def _maybe_start_reconciliation_task(self) -> None:
        if not self._reconciliation_enabled:
            return
        client = self._reconciliation_client
        if client is None:
            return
        task = self._reconciliation_task
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - triggered when loop not running
            return
        self._reconciliation_task = loop.create_task(
            self._reconciliation_loop(),
            name="strategy-market-data-reconcile",
        )

    def __del__(self) -> None:
        try:
            task = getattr(self, "_reconciliation_task", None)
            if task is not None and not task.done():
                task.cancel()
        except Exception:
            pass
        try:
            loop = getattr(self, "_event_loop", None)
            if loop is not None and loop.is_running() and not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)
        except Exception:
            pass

    async def _reconciliation_loop(self) -> None:
        try:
            while self._reconciliation_enabled and self._reconciliation_client is not None:
                await self._reconcile_once()
                await asyncio.sleep(self._reconciliation_interval)
        except asyncio.CancelledError:  # pragma: no cover - cooperative cancellation
            return
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Unexpected error during market data reconciliation loop")
            await asyncio.sleep(self._reconciliation_interval)
            if self._reconciliation_enabled:
                self._reconciliation_task = asyncio.create_task(
                    self._reconciliation_loop(),
                    name="strategy-market-data-reconcile",
                )

    async def reconcile_now(self) -> None:
        await self._reconcile_once()

    async def get_subscription_health(
        self, strategy_id: str | None = None
    ) -> Mapping[str, Any]:
        self._capture_event_loop()
        async with self._lock:
            if strategy_id is not None:
                health = self._strategy_health.get(strategy_id)
                if health is None:
                    return {}
                return self._export_health(health)
            return {
                sid: self._export_health(health)
                for sid, health in self._strategy_health.items()
            }

    async def is_strategy_registered(self, strategy_id: str) -> bool:
        self._capture_event_loop()
        async with self._lock:
            demands = self._strategy_targets.get(strategy_id, {})
            if any(demand.is_active() for demand in demands.values()):
                return True
            for state in self._subscription_counts.values():
                if strategy_id in state.subscribers:
                    return True
        return False

    async def ensure_bar_subscription(
        self,
        strategy_id: str,
        *,
        symbol: str,
        timeframe: str | None,
        channel: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> bool:
        LOGGER.debug(
            "DEBUG: ensure_bar_subscription called for %s, %s, %s",
            strategy_id,
            symbol,
            timeframe,
        )
        symbol_value = _normalise_symbol(symbol)
        if not symbol_value:
            LOGGER.debug(
                "DEBUG: ensure_bar_subscription failed - empty symbol for %s",
                strategy_id,
            )
            return False
        resolved_timeframe = _normalise_timeframe(timeframe)
        channels: Mapping[str, str] = {}
        if channel:
            channels = {"bar": str(channel)}
        targets: list[tuple[str, str | None, Mapping[str, str]]] = [
            (symbol_value, resolved_timeframe, channels),
        ]
        if metadata:
            secondary_symbol = _normalise_symbol(
                metadata.get("secondary_symbol")
                or metadata.get("symbol2")
                or metadata.get("secondarySymbol")
            )
            if secondary_symbol and secondary_symbol != symbol_value:
                secondary_timeframe = _normalise_timeframe(
                    metadata.get("secondary_timeframe")
                    or metadata.get("timeframe2")
                    or metadata.get("interval2")
                    or metadata.get("bar_timeframe2")
                )
                if secondary_timeframe is None:
                    secondary_timeframe = resolved_timeframe
                secondary_channel = metadata.get("secondary_channel") or metadata.get("channel2")
                secondary_channels: Mapping[str, str] = channels
                if secondary_channel:
                    secondary_channels = {"bar": str(secondary_channel)}
                targets.append(
                    (secondary_symbol, secondary_timeframe, secondary_channels)
                )

        overall_success = True
        for target_symbol, target_timeframe, target_channels in targets:
            demand = StrategySubscriptionDemand(
                symbol=target_symbol,
                timeframe=target_timeframe,
                streams=frozenset({"bar"}),
                channels=target_channels,
            )
            outcome = await self.ensure(strategy_id, demand, metadata=metadata)
            success = bool(getattr(outcome, "success", False))
            if success and not self._throttles:
                normalised = _normalise_subscription_demand(demand)
                if normalised is not None and normalised.is_active():
                    self._record_subscription_status(
                        strategy_id,
                        normalised.symbol,
                        normalised.timeframe,
                        subscribed_at=datetime.now(timezone.utc),
                    )
            overall_success = overall_success and success
        LOGGER.debug(
            "DEBUG: ensure_bar_subscription outcome for %s: %s",
            strategy_id,
            overall_success,
        )
        return overall_success

    async def market_data_ready(self, strategy_id: str | None = None) -> tuple[bool, str | None]:
        now = time.monotonic()
        LOGGER.debug(f"DEBUG: market_data_ready called for {strategy_id}")
        
        if (
            self._market_data_health_checked_at is not None
            and now - self._market_data_health_checked_at < 5.0
            and self._market_data_health_ready is not None
        ):
            if not self._market_data_health_ready:
                LOGGER.warning(f"Market data health check cached failure for {strategy_id}: {self._market_data_health_reason}")
            else:
                LOGGER.debug(f"DEBUG: Market data health check cached success for {strategy_id}")
            return self._market_data_health_ready, self._market_data_health_reason

        client = self._reconciliation_client
        if client is None:
            bootstrap_client = getattr(self._bootstrapper, "_client", None)
            if isinstance(bootstrap_client, MarketDataServiceClient):
                client = bootstrap_client
            else:
                 LOGGER.debug(f"DEBUG: bootstrap_client is not MarketDataServiceClient: {type(bootstrap_client)}")

        if client is None:
            self._market_data_health_checked_at = now
            self._market_data_health_ready = False
            self._market_data_health_reason = "market_data_client_unavailable"
            LOGGER.warning(f"Market data client unavailable for {strategy_id}. Reconciliation client: {self._reconciliation_client}, Bootstrapper client: {getattr(self._bootstrapper, '_client', 'missing')}")
            return False, self._market_data_health_reason

        try:
            LOGGER.debug(f"DEBUG: calling client.healthz() for {strategy_id}")
            payload = await client.healthz()
            LOGGER.debug(f"DEBUG: client.healthz() returned {payload} for {strategy_id}")
            if isinstance(payload, Mapping):
                ready, reason = _market_data_health_payload_ready(payload)
                if not ready:
                    message = f"Market data health check failed: {payload.get('status') or 'unknown'}"
                    self._record_data_issue(
                        strategy_id,
                        None,
                        None,
                        message=message,
                        code=reason or "market_data/health_failed",
                        details={
                            "event": "strategy.market_data.health_failed",
                            "status": payload.get("status"),
                            "reason": reason,
                        },
                    )
                    LOGGER.warning(
                        "Market data health check failed for %s: %s, payload: %s",
                        strategy_id,
                        payload.get("status"),
                        payload,
                    )
                elif str(payload.get("stream_status") or "").strip().lower() == "degraded":
                    LOGGER.warning(
                        "Market data stream health degraded for %s; continuing because core dependencies are healthy: %s",
                        strategy_id,
                        payload,
                    )
            else:
                ready = False
                reason = "market_data_unknown"
        except Exception as e:
            self._record_data_issue(
                strategy_id,
                None,
                None,
                message=f"Market data health check exception: {e}",
                code="market_data/health_request_failed",
                details={
                    "event": "strategy.market_data.health_request_failed",
                    "error": str(e),
                    "exception_type": type(e).__name__,
                },
            )
            LOGGER.warning(f"Market data health check exception for {strategy_id}: {e}")
            ready = False
            reason = "market_data_health_request_failed"

        self._market_data_health_checked_at = now
        self._market_data_health_ready = ready
        self._market_data_health_reason = reason
        LOGGER.debug(f"DEBUG: market_data_ready result for {strategy_id}: {ready}, {reason}")
        return ready, reason

    async def refresh_subscription(
        self,
        strategy_id: str,
        *,
        lock_timeout: float | None = None,
    ) -> bool:
        self._capture_event_loop()
        acquired = await self._acquire_coordinator_lock(
            operation="refresh_subscription",
            lock_timeout=lock_timeout,
        )
        if not acquired:
            LOGGER.warning("Failed to acquire lock for refresh_subscription within %ss", lock_timeout)
            timestamp = datetime.now(timezone.utc)
            try:
                self._record_failure_locked(
                    strategy_id, timestamp, "market_data_refresh_lock_timeout"
                )
            except Exception:
                pass
            return False

        try:
            refresh_targets: list[
                tuple[tuple[str, str | None], str, FrozenSet[str], Mapping[str, str]]
            ] = []
            demands = self._strategy_targets.get(strategy_id, {})
            if not demands:
                for candidate_key, candidate_state in self._subscription_counts.items():
                    if strategy_id in candidate_state.subscribers:
                        subscription_id = candidate_state.subscription_id
                        subscriber_info = candidate_state.subscribers.get(strategy_id)
                        subscriber_streams = (
                            set(subscriber_info.streams) if subscriber_info else set()
                        )
                        desired_streams = frozenset(
                            s
                            for s in subscriber_streams
                            if candidate_state.stream_counts.get(s, 0) > 0
                        )
                        if not desired_streams:
                            desired_streams = frozenset(candidate_state.active_streams)
                        channels = {
                            stream: candidate_state.channels.get(stream)
                            for stream in desired_streams
                            if candidate_state.channels.get(stream)
                        }
                        if subscription_id:
                            refresh_targets.append(
                                (candidate_key, subscription_id, desired_streams, channels)
                            )
                if not refresh_targets:
                    timestamp = datetime.now(timezone.utc)
                    self._record_failure_locked(
                        strategy_id, timestamp, "strategy_not_registered"
                    )
                    return False
            else:
                for demand in demands.values():
                    if not demand.is_active():
                        continue
                    key = (demand.symbol or "", demand.timeframe)
                    state = self._subscription_counts.get(key)
                    if state is None or not state.subscription_id:
                        timestamp = datetime.now(timezone.utc)
                        self._record_failure_locked(
                            strategy_id, timestamp, "subscription_missing"
                        )
                        return False
                    requested_streams = set(demand.streams)
                    if not requested_streams:
                        timestamp = datetime.now(timezone.utc)
                        self._record_failure_locked(
                            strategy_id, timestamp, "streams_missing"
                        )
                        return False
                    desired_streams = frozenset(
                        s for s in requested_streams if state.stream_counts.get(s, 0) > 0
                    )
                    if not desired_streams:
                        desired_streams = frozenset(state.active_streams) or frozenset(
                            requested_streams
                        )
                    channels = {
                        stream: state.channels.get(stream)
                        for stream in desired_streams
                        if state.channels.get(stream)
                    }
                    if not channels and demand.channels:
                        channels = {
                            stream: demand.channels.get(stream)
                            for stream in desired_streams
                            if demand.channels.get(stream)
                        }
                    refresh_targets.append(
                        (key, state.subscription_id, desired_streams, channels)
                    )
        finally:
            self._lock.release()

        refresh_results: list[
            tuple[tuple[str, str | None], bool, FrozenSet[str], str | None]
        ] = []
        for key, subscription_id, desired_streams, channels in refresh_targets:
            refreshed, failure_reason = await self._refresh_subscription(
                key,
                subscription_id,
                desired_streams,
                channels,
                strategy_id,
                lock_timeout=lock_timeout,
            )
            refresh_results.append((key, refreshed, desired_streams, failure_reason))

        refreshed_all = all(result for _, result, _, _ in refresh_results)
        self._capture_event_loop()
        acquired = await self._acquire_coordinator_lock(
            operation="refresh_subscription_update",
            lock_timeout=lock_timeout,
        )
        if not acquired:
            LOGGER.warning("Failed to acquire lock for refresh_subscription (update) within %ss", lock_timeout)
            return refreshed_all

        try:
            timestamp = datetime.now(timezone.utc)
            for key, refreshed, desired_streams, failure_reason in refresh_results:
                if refreshed:
                    self._record_refresh_locked(strategy_id, timestamp)
                else:
                    reason = failure_reason or "market_data_refresh_failed"
                    self._record_failure_locked(
                        strategy_id, timestamp, reason
                    )
                    self._last_failure_at = timestamp
        finally:
            self._lock.release()
        return refreshed_all

    async def refresh_subscription_async(
        self,
        strategy_id: str,
        *,
        timeout: float = 2.0,
        lock_timeout: float | None = None,
    ) -> Mapping[str, Any]:
        """Trigger a refresh with a bounded timeout, returning status details."""

        async def _run() -> bool:
            return await self.refresh_subscription(
                strategy_id, lock_timeout=lock_timeout
            )

        if timeout <= 0:
            refreshed = await _run()
            return {
                "refreshed": refreshed,
                "pending": False,
                "refresh_started": True,
                "reason": None if refreshed else "market_data_refresh_failed",
            }

        task = asyncio.create_task(_run(), name="strategy-refresh-subscription")
        def _handle_refresh_result(result_task: asyncio.Task[bool]) -> None:
            try:
                result_task.result()
            except asyncio.CancelledError:
                return
            except Exception:
                LOGGER.exception(
                    "Async subscription refresh failed for strategy %s", strategy_id
                )

        task.add_done_callback(_handle_refresh_result)
        try:
            refreshed = await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            return {
                "refreshed": False,
                "pending": True,
                "refresh_started": True,
                "reason": "market_data_refresh_timeout",
            }
        reason = None
        if not refreshed:
            try:
                health = await self.get_subscription_health(strategy_id)
            except Exception:
                health = None
            if isinstance(health, Mapping):
                reason = health.get("last_failure_reason")
            reason = reason or "market_data_refresh_failed"
        return {
            "refreshed": bool(refreshed),
            "pending": False,
            "refresh_started": True,
            "reason": reason,
        }

    async def ensure_stream_active(
        self,
        strategy_id: str,
        stream: str,
        max_staleness_seconds: float | None = None,
    ) -> bool:
        stream_name = _normalise_stream_name(stream)
        if not stream_name:
            return True

        self._capture_event_loop()
        async with self._lock:
            demands = self._strategy_targets.get(strategy_id, {})
            if not demands:
                return False
            requires_stream = False
            is_active = True
            failure_reason: str | None = None
            for demand in demands.values():
                if not demand.is_active() or stream_name not in demand.streams:
                    continue
                requires_stream = True
                key = (demand.symbol or "", demand.timeframe)
                state = self._subscription_counts.get(key)
                active_streams = state.active_streams if state is not None else frozenset()
                if stream_name not in active_streams:
                    is_active = False
                    failure_reason = "subscription_inactive"
                    continue
                if (
                    max_staleness_seconds is not None
                    and max_staleness_seconds > 0
                    and state is not None
                ):
                    if stream_name == "bar":
                        subscriber_entries = state.bar_subscribers
                    elif stream_name == "latest_price":
                        subscriber_entries = state.latest_price_subscribers
                    elif stream_name == "ticker":
                        subscriber_entries = state.ticker_subscribers
                    elif stream_name == "dom":
                        subscriber_entries = state.dom_subscribers
                    else:
                        subscriber_entries = []
                    matched_entries = [
                        entry
                        for entry in subscriber_entries
                        if self._subscriber_matches_strategy(entry, strategy_id)
                    ]
                    candidate_entries = matched_entries or list(subscriber_entries)
                    latest_activity: datetime | None = None
                    for entry in candidate_entries:
                        activity_at = self._subscriber_last_activity_at(entry)
                        if activity_at is None:
                            continue
                        if latest_activity is None or activity_at > latest_activity:
                            latest_activity = activity_at
                    if latest_activity is None:
                        is_active = False
                        failure_reason = f"{stream_name}_stream_missing_activity"
                        continue
                    inactive_seconds = max(
                        0.0,
                        (datetime.now(timezone.utc) - latest_activity).total_seconds(),
                    )
                    if inactive_seconds >= float(max_staleness_seconds):
                        is_active = False
                        failure_reason = f"{stream_name}_stream_stale"
            if not requires_stream:
                health = self._strategy_health.get(strategy_id)
                if health is not None:
                    health.missing_streams.discard(stream_name)
                return True
            timestamp = datetime.now(timezone.utc)
            health = self._get_or_create_health(strategy_id)
            if is_active:
                if stream_name in health.missing_streams:
                    health.missing_streams.discard(stream_name)
                    self._notify_state_change_from_sync()
                if not health.missing_streams:
                    health.last_success_at = timestamp
                    health.last_failure_reason = None
                    self._notify_state_change_from_sync()
                return True
            health.missing_streams.add(stream_name)
            health.last_failure_at = timestamp
            health.last_reconcile_at = timestamp
            if failure_reason:
                health.last_failure_reason = failure_reason
            self._last_failure_at = timestamp
            self._notify_state_change_from_sync()
        return False

    async def _refresh_subscription(
        self,
        key: tuple[str, str | None],
        subscription_id: str,
        desired_streams: FrozenSet[str],
        channels: Mapping[str, str],
        strategy_id: str | None = None,
        *,
        lock_timeout: float | None = None,
        force_restart: bool = False,
    ) -> tuple[bool, str | None]:
        client = self._reconciliation_client
        if client is None:
            client = getattr(self._bootstrapper, "_client", None)
        # Accept any client that exposes a compatible start_subscription coroutine
        if client is None or not hasattr(client, "start_subscription"):
            return False, "market_data_client_unavailable"
        symbol, timeframe = key

        # Compose a metadata payload that includes current subscribers snapshot
        metadata_payload: Mapping[str, Any] | None = None
        subscriber_metadata: Mapping[str, Any] | None = None
        # Provide safe defaults so request building never fails if metadata composition errors
        source: str = self._owner_id
        try:
            self._capture_event_loop()
            try:
                if lock_timeout is not None:
                    await asyncio.wait_for(self._lock.acquire(), timeout=lock_timeout)
                else:
                    await self._lock.acquire()
            except asyncio.TimeoutError:
                LOGGER.warning("Failed to acquire lock for _refresh_subscription (metadata) within %ss", lock_timeout)
                # Fallback to default source if lock cannot be acquired
                source = self._resolve_strategy_source(strategy_id, None, self._owner_id)
                # Note: We continue without lock-protected metadata
            else:
                try:
                    state = self._subscription_counts.get(key)
                    subscriber_entries: list[dict[str, Any]] = []
                    if state is not None and state.subscribers:
                        for sid, info in state.subscribers.items():
                            entry: dict[str, Any] = {"strategy_id": str(sid)}
                            if info.streams:
                                entry["streams"] = list(info.streams)
                            if info.metadata:
                                entry["metadata"] = dict(info.metadata)
                                if strategy_id is not None and sid == strategy_id:
                                    subscriber_metadata = dict(info.metadata)
                            subscriber_entries.append(entry)
                    source = self._resolve_strategy_source(
                        strategy_id, subscriber_metadata, self._owner_id
                    )
                    _extra: Mapping[str, Any] | None = (
                        {"subscribers": subscriber_entries} if subscriber_entries else None
                    )
                    metadata_payload = _compose_metadata_payload(
                        self._owner_id,
                        timeframe,
                        desired_streams,
                        _extra,
                    )
                    # Strategy subscriptions use IBKR extended-hours bars by
                    # default so pre/post-market data is not treated as a
                    # stalled/closed stream.
                    metadata_payload["bar_use_rth"] = False
                finally:
                    self._lock.release()
        except Exception:
            # Defensive: if composing payload fails, continue without metadata
            metadata_payload = None
            source = self._resolve_strategy_source(
                strategy_id, subscriber_metadata, self._owner_id
            )

        if metadata_payload is None:
            metadata_payload = {"bar_use_rth": False}
        else:
            metadata_payload["bar_use_rth"] = False

        

        request = MarketDataSubscriptionBootstrapper._build_start_request(
            subscription_id=subscription_id,
            owner_id=self._owner_id,
            source=source,
            symbol=symbol,
            streams=desired_streams,
            throttles=self._throttles,
            channels=channels,
            metadata=metadata_payload,
            bar_timeframe=timeframe,
            force_restart=force_restart,
        )

        now = datetime.now(timezone.utc)
        if desired_streams - {"bar"} and not is_market_open(now, symbol=symbol, extended_hours=True):
            next_open = next_market_open(now, symbol=symbol, extended_hours=True)
            LOGGER.info(
                "Skipping strategy market data subscription refresh for %s (%s); market is closed",
                symbol,
                timeframe or "",
                extra={
                    "event": "strategy.market_data.subscription_refresh_skipped",
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "reason": "market_closed",
                    "next_open_at": next_open.isoformat(),
                },
            )
            return True, "market_closed"

        policy = RetryPolicy()
        attempt = 0
        action_label = "refresh"
        while attempt < policy.max_attempts:
            try:
                await client.start_subscription(request)
                if strategy_id:
                    self._record_subscription_status(
                        strategy_id,
                        symbol,
                        timeframe,
                        refreshed_at=datetime.now(timezone.utc),
                    )
                return True, None
            except MarketDataServiceUnavailable as exc:
                retryable = getattr(exc, "retryable", True)
                attempt += 1
                if not retryable or attempt >= policy.max_attempts:
                    timestamp = datetime.now(timezone.utc)
                    self._last_failure_at = timestamp
                    self._notify_state_change_from_sync()
                    LOGGER.warning(
                        "Market data service unavailable when attempting to %s subscription for %s (%s): %s",
                        action_label,
                        symbol,
                        timeframe,
                        exc,
                        extra={
                            "event": "strategy.market_data.subscription_refresh_failure",
                            "symbol": symbol,
                            "timeframe": timeframe or "",
                            "streams": sorted(desired_streams),
                            "retry_attempt": attempt,
                            "retryable": bool(retryable),
                            "action": action_label,
                        },
                    )
                    return False, "market_data_unavailable"
                delay = policy.delay_for_attempt(attempt)
                if delay:
                    LOGGER.info(
                        "Retrying market data subscription %s for %s (%s) in %.2fs [attempt=%d]",
                        action_label,
                        symbol,
                        timeframe,
                        delay,
                        attempt,
                        extra={
                            "event": "strategy.market_data.subscription_refresh_retry",
                            "symbol": symbol,
                            "timeframe": timeframe or "",
                            "streams": sorted(desired_streams),
                            "retry_attempt": attempt,
                            "action": action_label,
                        },
                    )
                    await asyncio.sleep(delay)
                continue
            except Exception:
                timestamp = datetime.now(timezone.utc)
                self._last_failure_at = timestamp
                self._notify_state_change_from_sync()
                LOGGER.exception(
                    "Failed to %s market data subscription for %s (%s)",
                    action_label,
                    symbol,
                    timeframe,
                    extra={
                        "event": "strategy.market_data.subscription_refresh_failure",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                        "streams": sorted(desired_streams),
                        "action": action_label,
                    },
                )
                return False, "market_data_refresh_failed"
        return False, "market_data_refresh_failed"

    async def _reconcile_once(self) -> None:
        client = self._reconciliation_client
        if client is None:
            client = getattr(self._bootstrapper, "_client", None)
        if not isinstance(client, MarketDataServiceClient):
            return
        self._capture_event_loop()
        try:
            policy = RetryPolicy()
            attempt = 0
            while True:
                try:
                    configs = await client.list_subscriptions()
                    break
                except MarketDataServiceUnavailable as exc:
                    retryable = getattr(exc, "retryable", True)
                    attempt += 1
                    if not retryable or attempt >= policy.max_attempts:
                        timestamp = datetime.now(timezone.utc)
                        self._last_failure_at = timestamp
                        self._notify_state_change_from_sync()
                        LOGGER.warning(
                            "Market data service unavailable when listing subscriptions: %s",
                            exc,
                            extra={
                                "event": "strategy.market_data.subscription_list_failure",
                                "retry_attempt": attempt,
                                "retryable": bool(retryable),
                            },
                        )
                        return
                    delay = policy.delay_for_attempt(attempt)
                    if delay:
                        LOGGER.info(
                            "Retrying market data subscription listing in %.2fs [attempt=%d]",
                            delay,
                            attempt,
                            extra={
                                "event": "strategy.market_data.subscription_list_retry",
                                "retry_attempt": attempt,
                            },
                        )
                        await asyncio.sleep(delay)
                    continue
        except Exception:
            timestamp = datetime.now(timezone.utc)
            self._last_failure_at = timestamp
            self._notify_state_change_from_sync()
            LOGGER.exception(
                "Failed to list market data subscriptions during reconciliation",
                extra={"event": "strategy.market_data.subscription_list_failure"},
            )
            return

        actual: dict[tuple[str, str | None], set[str]] = {}
        owned_stream_subscribers: dict[
            tuple[str, str | None], dict[str, list[dict[str, Any]]]
        ] = {}
        owned_symbol_states: dict[tuple[str, str | None], Mapping[str, Any] | None] = {}

        def _owned_bucket(
            key: tuple[str, str | None],
        ) -> dict[str, list[dict[str, Any]]]:
            return owned_stream_subscribers.setdefault(
                key,
                {"dom": [], "ticker": [], "latest_price": [], "bar": []},
            )

        for config in configs:
            symbol = str(config.symbol).strip().upper()
            if not symbol:
                continue

            timeframe = _infer_timeframe_from_subscription_payload(config, symbol)

            dom_owned = self._extract_owned_subscribers(getattr(config, "dom_subscribers", []))
            ticker_owned = self._extract_owned_subscribers(
                getattr(config, "ticker_subscribers", [])
            )
            latest_price_owned = self._extract_owned_subscribers(
                getattr(config, "latest_price_subscribers", [])
            )
            bar_owned = self._extract_owned_subscribers(getattr(config, "bar_subscribers", []))
            combined_owned = self._extract_owned_subscribers(getattr(config, "subscribers", []))

            stream_set: set[str] = set()
            if dom_owned:
                stream_set.add("dom")
            if ticker_owned:
                stream_set.add("ticker")
            if latest_price_owned:
                stream_set.add("latest_price")
            if bar_owned:
                stream_set.add("bar")

            for entry in combined_owned:
                entry_streams = entry.get("streams")
                if isinstance(entry_streams, Sequence) and not isinstance(entry_streams, (str, bytes)):
                    stream_names = list(entry_streams) or [entry.get("stream")]
                else:
                    stream_names = [entry.get("stream")]
                for stream_name in stream_names:
                    canonical = _canonical_stream_name(stream_name)
                    if not canonical:
                        continue
                    stream_set.add(canonical)
                    target_entry = entry
                    if canonical != entry.get("stream"):
                        target_entry = self._clone_subscriber_entry(entry)
                        target_entry["stream"] = canonical
                    if canonical == "dom":
                        dom_owned.append(target_entry)
                    elif canonical == "ticker":
                        ticker_owned.append(target_entry)
                    elif canonical == "latest_price":
                        latest_price_owned.append(target_entry)
                    elif canonical == "bar":
                        bar_owned.append(target_entry)

            symbol_state = getattr(config, "symbol_state", None)
            key = (symbol, timeframe)

            if dom_owned:
                actual.setdefault(key, set()).add("dom")
                _owned_bucket(key)["dom"].extend(dom_owned)
                owned_symbol_states[key] = symbol_state
            if ticker_owned:
                actual.setdefault(key, set()).add("ticker")
                _owned_bucket(key)["ticker"].extend(ticker_owned)
                owned_symbol_states[key] = symbol_state
            if latest_price_owned:
                actual.setdefault(key, set()).add("latest_price")
                _owned_bucket(key)["latest_price"].extend(latest_price_owned)
                owned_symbol_states[key] = symbol_state
            if bar_owned:
                grouped_bar_entries: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
                for entry in bar_owned:
                    entry_timeframe = self._subscriber_timeframe(entry) or timeframe
                    entry_key = (symbol, entry_timeframe)
                    grouped_bar_entries.setdefault(entry_key, []).append(entry)
                for entry_key, entries in grouped_bar_entries.items():
                    actual.setdefault(entry_key, set()).add("bar")
                    _owned_bucket(entry_key)["bar"].extend(entries)
                    owned_symbol_states[entry_key] = symbol_state
            if not stream_set and key not in owned_stream_subscribers:
                owned_stream_subscribers[key] = {
                    "dom": [],
                    "ticker": [],
                    "latest_price": [],
                    "bar": [],
                }
                owned_symbol_states[key] = symbol_state

        async with self._lock:
            expected: dict[
                tuple[str, str | None],
                dict[str, Any],
            ] = {}
            for sid, demands in self._strategy_targets.items():
                for demand in demands.values():
                    if not demand.is_active():
                        continue
                    key = (demand.symbol or "", demand.timeframe)
                    state = self._subscription_counts.get(key)
                    if state is None:
                        continue
                    entry = expected.setdefault(
                        key,
                        {
                            "streams": frozenset(
                                stream
                                for stream, count in state.stream_counts.items()
                                if count > 0
                            ),
                            "channels": dict(state.channels),
                            "subscription_id": state.subscription_id,
                            "strategies": [],
                        },
                    )
                    entry["strategies"].append((sid, demand.streams))

            refresh_requests: list[tuple[Any, ...]] = []
            reconcile_updates: list[tuple[str, set[str]]] = []

            for key, entry in expected.items():
                expected_streams: FrozenSet[str] = entry["streams"]
                actual_streams = frozenset(actual.get(key, set()))
                missing_streams = expected_streams - actual_streams
                state = self._subscription_counts.get(key)
                suppressed_missing = missing_streams
                if state is not None and state.disabled_streams:
                    suppressed_missing = missing_streams - set(state.disabled_streams)
                for sid, strategy_streams in entry["strategies"]:
                    reconcile_updates.append(
                        (sid, set(suppressed_missing & set(strategy_streams)))
                    )
                if state is not None:
                    state.active_streams = actual_streams
                    if state.disabled_streams and actual_streams:
                        state.disabled_streams.difference_update(actual_streams)
                    owned = owned_stream_subscribers.get(key, {})
                    state.dom_subscribers = list(owned.get("dom", []))
                    state.ticker_subscribers = list(owned.get("ticker", []))
                    state.latest_price_subscribers = list(
                        owned.get("latest_price", [])
                    )
                    state.bar_subscribers = list(owned.get("bar", []))
                    state.symbol_state = owned_symbol_states.get(key)
                    if not actual_streams:
                        state.subscription_id = entry["subscription_id"]
                if suppressed_missing and entry["subscription_id"]:
                    refresh_requests.append(
                        (
                            key,
                            entry["subscription_id"],
                            expected_streams,
                            entry["channels"],
                            [sid for sid, _ in entry["strategies"]],
                        )
                    )

        for (
            key,
            subscription_id,
            expected_streams,
            channels,
            strategies,
        ) in refresh_requests:
            primary_sid = strategies[0] if strategies else None
            refreshed_ok, _ = await self._refresh_subscription(
                key,
                subscription_id,
                expected_streams,
                channels,
                primary_sid,
            )
            if not refreshed_ok:
                continue
            async with self._lock:
                timestamp = datetime.now(timezone.utc)
                for sid in strategies:
                    self._record_refresh_locked(sid, timestamp)
                    self._record_subscription_status(
                        sid,
                        key[0],
                        key[1],
                        refreshed_at=timestamp,
                    )

        async with self._lock:
            timestamp = datetime.now(timezone.utc)
            for sid, missing in reconcile_updates:
                self._record_reconcile_locked(sid, missing, timestamp)

    async def ensure_targets(
        self,
        strategy_id: str,
        demands: Sequence[StrategySubscriptionDemand] | None,
        *,
        metadata: Mapping[str, Any] | None = None,
        lock_timeout: float | None = None,
    ) -> bool:
        self._maybe_start_reconciliation_task()
        state_changed = False
        self._capture_event_loop()
        lock = self._lock
        try:
            if lock_timeout is not None:
                await asyncio.wait_for(lock.acquire(), timeout=lock_timeout)
            else:
                await lock.acquire()
        except asyncio.TimeoutError:
            LOGGER.warning(
                "Failed to acquire lock for ensure_targets within %ss",
                lock_timeout,
            )
            return False

        try:
            desired_map: dict[tuple[str, str | None], StrategySubscriptionDemand] = {}
            for demand in demands or []:
                normalised = _normalise_subscription_demand(demand)
                if normalised is None or not normalised.is_active():
                    continue
                key = (normalised.symbol or "", normalised.timeframe)
                desired_map[key] = normalised

            current_targets = self._strategy_targets.get(strategy_id, {})
            if not desired_map:
                if current_targets:
                    for existing in list(current_targets.values()):
                        if existing.is_active():
                            await self._release_target_locked(strategy_id, existing)
                            state_changed = True
                    self._strategy_targets.pop(strategy_id, None)
                    self._strategy_health.pop(strategy_id, None)
                    state_changed = True
                return True

            for key, existing in list(current_targets.items()):
                if key not in desired_map:
                    if existing.is_active():
                        await self._release_target_locked(strategy_id, existing)
                        state_changed = True
                    current_targets.pop(key, None)

            success = True
            for key, desired in desired_map.items():
                existing = current_targets.get(key)
                if existing == desired:
                    continue
                if existing is not None and existing.is_active():
                    await self._release_target_locked(strategy_id, existing)
                    state_changed = True
                if not self._throttles:
                    outcome = StrategyMarketDataCoordinator.EnsureOutcome(success=True)
                else:
                    outcome = await self._ensure_target_locked(
                        strategy_id,
                        desired,
                        metadata,
                    )
                if outcome.success:
                    current_targets[key] = desired
                    state_changed = True
                else:
                    success = False

            if current_targets:
                self._strategy_targets[strategy_id] = current_targets
            else:
                self._strategy_targets.pop(strategy_id, None)
            return success
        finally:
            lock.release()
            if state_changed:
                await self._notify_state_change_async()

    async def ensure(
        self,
        strategy_id: str,
        demand: StrategySubscriptionDemand | None,
        *,
        metadata: Mapping[str, Any] | None = None,
        lock_timeout: float | None = None,
    ) -> "StrategyMarketDataCoordinator.EnsureOutcome":
        normalised = _normalise_subscription_demand(demand)

        self._maybe_start_reconciliation_task()
        state_changed = False
        outcome = StrategyMarketDataCoordinator.EnsureOutcome(success=True)
        self._capture_event_loop()
        lock = self._lock
        acquired = await self._acquire_coordinator_lock(
            operation="ensure",
            lock_timeout=lock_timeout,
            lock=lock,
        )
        if not acquired:
            return StrategyMarketDataCoordinator.EnsureOutcome(
                success=False,
                cause_code="market_data/lock_timeout",
                message=f"Failed to acquire lock within {lock_timeout}s",
            )

        try:
            current_targets = self._strategy_targets.get(strategy_id, {})
            if normalised is None or not normalised.is_active():
                if current_targets:
                    for existing in list(current_targets.values()):
                        if existing.is_active():
                            await self._release_target_locked(strategy_id, existing)
                            state_changed = True
                    self._strategy_targets.pop(strategy_id, None)
                    self._strategy_health.pop(strategy_id, None)
                    state_changed = True
                outcome = StrategyMarketDataCoordinator.EnsureOutcome(success=True)
            else:
                key = (normalised.symbol or "", normalised.timeframe)
                current = current_targets.get(key)
                if current == normalised:
                    outcome = StrategyMarketDataCoordinator.EnsureOutcome(success=True)
                else:
                    if current is not None and current.is_active():
                        await self._release_target_locked(strategy_id, current)
                        current_targets.pop(key, None)
                        state_changed = True
                    if not self._throttles:
                        outcome = StrategyMarketDataCoordinator.EnsureOutcome(success=True)
                    else:
                        ensured = await self._ensure_target_locked(
                            strategy_id,
                            normalised,
                            metadata,
                        )
                        outcome = ensured
                    if outcome.success:
                        targets = self._strategy_targets.setdefault(strategy_id, {})
                        targets[key] = normalised
                        state_changed = True
        finally:
            lock.release()
        if state_changed:
            await self._notify_state_change_async()
        return outcome

    async def release_strategy_subscription(
        self,
        strategy_id: str,
        demand: StrategySubscriptionDemand | None,
        *,
        lock_timeout: float | None = None,
    ) -> bool:
        normalised = _normalise_subscription_demand(demand)
        if normalised is None or not normalised.is_active():
            return False

        self._maybe_start_reconciliation_task()
        state_changed = False
        self._capture_event_loop()
        lock = self._lock
        acquired = await self._acquire_coordinator_lock(
            operation="release_strategy_subscription",
            lock_timeout=lock_timeout,
            lock=lock,
        )
        if not acquired:
            LOGGER.warning(
                "Failed to acquire lock for release_strategy_subscription within %ss",
                lock_timeout,
            )
            return False

        try:
            current_targets = self._strategy_targets.get(strategy_id)
            if not current_targets:
                return False
            key = (normalised.symbol or "", normalised.timeframe)
            existing = current_targets.get(key)
            if existing is None or not existing.is_active():
                return False
            await self._release_target_locked(strategy_id, existing)
            current_targets.pop(key, None)
            if not current_targets:
                self._strategy_targets.pop(strategy_id, None)
                self._strategy_health.pop(strategy_id, None)
            state_changed = True
        finally:
            lock.release()
        if state_changed:
            await self._notify_state_change_async()
        return state_changed

    async def release(
        self,
        strategy_id: str,
        *,
        lock_timeout: float | None = None,
    ) -> None:
        self._maybe_start_reconciliation_task()
        state_changed = False
        missing = False
        self._capture_event_loop()
        lock = self._lock
        acquired = await self._acquire_coordinator_lock(
            operation="release",
            lock_timeout=lock_timeout,
            lock=lock,
        )
        if not acquired:
            LOGGER.warning(
                "Failed to acquire lock for release of %s within %ss",
                strategy_id,
                lock_timeout,
            )
            return

        try:
            current_targets = self._strategy_targets.get(strategy_id)
            if not current_targets:
                missing = True
            else:
                for demand in list(current_targets.values()):
                    if demand.is_active():
                        await self._release_target_locked(strategy_id, demand)
                        state_changed = True
                self._strategy_targets.pop(strategy_id, None)
                if self._strategy_health.pop(strategy_id, None) is not None:
                    state_changed = True
        finally:
            lock.release()
        if missing:
            return
        if state_changed:
            await self._notify_state_change_async()

    async def list_symbols(self, *, lock_timeout: float | None = None) -> set[str]:
        self._capture_event_loop()
        acquired = await self._acquire_coordinator_lock(
            operation="list_symbols",
            lock_timeout=lock_timeout,
        )
        if not acquired:
            LOGGER.warning("Failed to acquire lock for list_symbols within %ss", lock_timeout)
            return set()
        
        try:
            return {
                demand.symbol
                for demands in self._strategy_targets.values()
                for demand in demands.values()
                if demand.symbol
            }
        finally:
            self._lock.release()

    async def _acquire_coordinator_lock(
        self,
        *,
        operation: str,
        lock_timeout: float | None,
        lock: asyncio.Lock | _CrossLoopAsyncLock | None = None,
    ) -> bool:
        """Acquire coordinator lock with bounded retries to reduce transient lock starvation."""
        target_lock = lock or self._lock
        if lock_timeout is None:
            await target_lock.acquire()
            return True

        timeout_seconds = max(0.001, float(lock_timeout))
        attempts = 3
        per_attempt_timeout = max(0.05, timeout_seconds / attempts)

        for attempt in range(1, attempts + 1):
            try:
                await asyncio.wait_for(target_lock.acquire(), timeout=per_attempt_timeout)
                if attempt > 1:
                    LOGGER.info(
                        "Recovered coordinator lock acquisition for %s on retry %s/%s",
                        operation,
                        attempt,
                        attempts,
                    )
                return True
            except asyncio.TimeoutError:
                if attempt >= attempts:
                    break
                await asyncio.sleep(min(0.25, per_attempt_timeout))

        LOGGER.warning(
            "Coordinator lock acquisition timed out for %s after %s attempts (timeout=%.2fs)",
            operation,
            attempts,
            timeout_seconds,
        )
        return False

    def set_throttles(self, throttles: Mapping[str, float | None]) -> None:
        """Update subscription throttles used for future requests."""

        self._throttles = _normalise_subscription_throttles(throttles)

    async def sync(
        self,
        desired: Mapping[str, Sequence[StrategySubscriptionDemand] | None],
        *,
        metadata_provider: Callable[[str], Mapping[str, str]] | None = None,
        lock_timeout: float | None = None,
    ) -> bool:
        self._capture_event_loop()
        current_ids = set(self._strategy_targets.keys())
        desired_order = list(desired.keys())
        desired_ids = set(desired_order)

        for strategy_id in current_ids - desired_ids:
            await self.release(strategy_id, lock_timeout=lock_timeout)

        success = True
        for strategy_id in desired_order:
            demands = desired[strategy_id] or []
            metadata = metadata_provider(strategy_id) if metadata_provider else None
            ensured = await self.ensure_targets(
                strategy_id,
                demands,
                metadata=metadata,
                lock_timeout=lock_timeout,
            )
            if not ensured:
                success = False

        lock = self._lock
        try:
            if lock_timeout is not None:
                await asyncio.wait_for(lock.acquire(), timeout=lock_timeout)
            else:
                await lock.acquire()
        except asyncio.TimeoutError:
            LOGGER.warning("Failed to acquire lock for sync verification within %ss", lock_timeout)
            return False

        try:
            for strategy_id in desired_order:
                expected_targets = {
                    (demand.symbol or "", demand.timeframe): demand
                    for demand in (
                        _normalise_subscription_demand(item)
                        for item in (desired[strategy_id] or [])
                    )
                    if demand is not None and demand.is_active()
                }
                if self._strategy_targets.get(strategy_id, {}) != expected_targets:
                    success = False
                    break
        finally:
            lock.release()
        return success

    async def release_all(self, *, lock_timeout: float | None = None) -> None:
        state_changed = False
        self._capture_event_loop()
        lock = self._lock
        try:
            if lock_timeout is not None:
                await asyncio.wait_for(lock.acquire(), timeout=lock_timeout)
            else:
                await lock.acquire()
        except asyncio.TimeoutError:
            LOGGER.warning("Failed to acquire lock for release_all within %ss", lock_timeout)
            return

        try:
            pending = list(self._strategy_targets.items())
            for strategy_id, demands in pending:
                for demand in list(demands.values()):
                    if demand.is_active():
                        try:
                            await self._release_target_locked(strategy_id, demand)
                        except asyncio.CancelledError:
                            LOGGER.info(
                                "Release all cancelled while freeing subscription (strategy=%s)",
                                strategy_id,
                            )
                            raise
                        state_changed = True
            if self._strategy_targets:
                self._strategy_targets.clear()
                state_changed = True
            if self._subscription_counts:
                self._subscription_counts.clear()
                state_changed = True
            if self._strategy_health:
                self._strategy_health.clear()
                state_changed = True
        finally:
            lock.release()
        if state_changed:
            await self._notify_state_change_async()

    async def _ensure_target_locked(
        self,
        strategy_id: str,
        demand: StrategySubscriptionDemand,
        metadata: Mapping[str, Any] | None,
    ) -> "StrategyMarketDataCoordinator.EnsureOutcome":
        if not self._throttles:
            return StrategyMarketDataCoordinator.EnsureOutcome(success=True)

        symbol = demand.symbol or ""
        timeframe = demand.timeframe
        key = (symbol, timeframe)
        state = self._subscription_counts.get(key)
        if state is None:
            state = StrategyMarketDataCoordinator._SubscriptionState()
            self._subscription_counts[key] = state

        previous_total = state.total
        previous_counts = dict(state.stream_counts)
        previous_active = state.active_streams
        previous_disabled = set(state.disabled_streams)
        previous_channels = dict(state.channels)
        previous_subscription_id = state.subscription_id
        previous_subscribers = dict(state.subscribers)
        previous_symbol_state = state.symbol_state
        previous_dom_subscribers = list(state.dom_subscribers)
        previous_ticker_subscribers = list(state.ticker_subscribers)
        previous_latest_price_subscribers = list(state.latest_price_subscribers)
        previous_bar_subscribers = list(state.bar_subscribers)

        def _derive_source(meta: Mapping[str, Any] | None) -> str:
            if meta:
                raw = meta.get("strategy_name") or meta.get("strategyId") or meta.get("strategy_id")
                if isinstance(raw, str) and raw.strip():
                    return raw.strip()
            if strategy_id and str(strategy_id).strip():
                return str(strategy_id).strip()
            return self._owner_id

        source = _derive_source(metadata)

        state.total += 1
        for stream in demand.streams:
            state.stream_counts[stream] += 1
            channel_hint = demand.channels.get(stream)
            if channel_hint:
                state.channels[stream] = channel_hint
        desired_streams = frozenset(
            stream for stream, count in state.stream_counts.items() if count > 0
        )
        desired_channels = {
            stream: channel
            for stream in desired_streams
            if (channel := state.channels.get(stream))
        }

        subscribers_snapshot = dict(state.subscribers)
        subscribers_snapshot[strategy_id] = StrategyMarketDataCoordinator._SubscriberInfo(
            streams=frozenset(demand.streams), metadata=dict(metadata or {})
        )

        source = self._resolve_strategy_source(strategy_id, metadata, self._owner_id)

        metadata_payload = _compose_metadata_payload(
            self._owner_id,
            timeframe,
            desired_streams,
            metadata if isinstance(metadata, Mapping) else None,
        )
        metadata_payload["bar_use_rth"] = False

        now = datetime.now(timezone.utc)
        if desired_streams - {"bar"} and not is_market_open(now, symbol=symbol, extended_hours=True):
            next_open = next_market_open(now, symbol=symbol, extended_hours=True)
            state.active_streams = frozenset()
            state.disabled_streams = set()
            state.subscribers = dict(subscribers_snapshot)
            state.symbol_state = {
                "status": "market_closed",
                "next_open_at": next_open.isoformat(),
            }
            self._notify_state_change_from_sync()
            LOGGER.info(
                "Skipping strategy market data subscription for %s (%s); market is closed",
                symbol,
                timeframe or "",
                extra={
                    "event": "strategy.market_data.subscription_skipped",
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "reason": "market_closed",
                    "next_open_at": next_open.isoformat(),
                },
            )
            return StrategyMarketDataCoordinator.EnsureOutcome(
                success=True,
                cause_code="market_data/market_closed",
                message="market is closed",
                subscription_id=previous_subscription_id,
            )

        try:
            result: SubscriptionEnsureResult = await self._run_bootstrap_call(
                lambda: self._bootstrapper.ensure_subscription(
                    self._owner_id,
                    symbol,
                    timeframe,
                    self._throttles,
                    source=source,
                    streams=desired_streams,
                    channels=desired_channels,
                    metadata=metadata_payload,
                ),
                context=f"ensuring subscription for {symbol} ({timeframe or 'default'})",
            )
        except MarketDataServiceResponseError as exc:
            state.total = previous_total
            state.stream_counts.clear()
            state.stream_counts.update(previous_counts)
            state.active_streams = previous_active
            state.disabled_streams = set(previous_disabled)
            state.channels.clear()
            state.channels.update(previous_channels)
            if previous_total == 0:
                self._subscription_counts.pop(key, None)
            state.subscribers = previous_subscribers
            state.symbol_state = previous_symbol_state
            state.dom_subscribers = list(previous_dom_subscribers)
            state.ticker_subscribers = list(previous_ticker_subscribers)
            state.latest_price_subscribers = list(previous_latest_price_subscribers)
            state.bar_subscribers = list(previous_bar_subscribers)
            self._metrics.record_failure()
            timestamp = datetime.now(timezone.utc)
            self._record_failure_locked(strategy_id, timestamp)
            self._last_failure_at = timestamp
            self._notify_state_change_from_sync()
            message = f"Market data subscription rejected for {symbol} ({timeframe or 'default'}): {exc}"
            self._record_data_issue(
                strategy_id,
                symbol,
                timeframe,
                message=message,
                code="market_data/rejected",
                timestamp=timestamp,
                details={
                    "event": "strategy.market_data.subscription_failure",
                    "reason": "rejected",
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "error": str(exc),
                },
            )
            LOGGER.warning(
                "Failed to ensure strategy market data for %s (%s): %s",
                symbol,
                timeframe,
                exc,
                extra={
                    "event": "strategy.market_data.subscription_failure",
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "reason": "rejected",
                },
            )
            return StrategyMarketDataCoordinator.EnsureOutcome(
                success=False,
                cause_code="market_data/rejected",
                message=str(exc),
            )
        except MarketDataServiceUnavailable as exc:
            can_reuse_existing = (
                previous_total > 0
                and bool(previous_subscription_id)
                and bool(desired_streams)
                and (
                    set(desired_streams).issubset(set(previous_active))
                    or set(desired_streams).issubset(set(previous_counts.keys()))
                )
            )
            if can_reuse_existing:
                state.total = previous_total + 1
                state.stream_counts.clear()
                state.stream_counts.update(previous_counts)
                for stream in demand.streams:
                    state.stream_counts[stream] += 1
                state.active_streams = previous_active or desired_streams
                state.disabled_streams = set(desired_streams - state.active_streams)
                state.channels.clear()
                state.channels.update(previous_channels)
                state.channels.update(desired_channels)
                state.subscription_id = previous_subscription_id
                state.subscribers = dict(subscribers_snapshot)
                state.symbol_state = previous_symbol_state
                state.dom_subscribers = list(previous_dom_subscribers)
                state.ticker_subscribers = list(previous_ticker_subscribers)
                state.latest_price_subscribers = list(previous_latest_price_subscribers)
                state.bar_subscribers = list(previous_bar_subscribers)
                timestamp = datetime.now(timezone.utc)
                self._record_success_locked(strategy_id, timestamp)
                self._record_subscription_status(
                    strategy_id,
                    symbol,
                    timeframe,
                    subscribed_at=timestamp,
                )
                LOGGER.warning(
                    "Reused existing market data subscription %s for %s (%s) after transient unavailability: %s",
                    previous_subscription_id,
                    symbol,
                    timeframe or "",
                    exc,
                    extra={
                        "event": "strategy.market_data.subscription_reused",
                        "strategy_id": strategy_id,
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                        "reason": "unavailable_fallback",
                    },
                )
                return StrategyMarketDataCoordinator.EnsureOutcome(
                    success=True,
                    cause_code="market_data/degraded_reuse",
                    message=str(exc),
                    subscription_id=previous_subscription_id,
                )

            state.total = previous_total
            state.stream_counts.clear()
            state.stream_counts.update(previous_counts)
            state.active_streams = previous_active
            state.disabled_streams = set(previous_disabled)
            state.channels.clear()
            state.channels.update(previous_channels)
            if previous_total == 0:
                self._subscription_counts.pop(key, None)
            state.subscribers = previous_subscribers
            state.symbol_state = previous_symbol_state
            state.dom_subscribers = list(previous_dom_subscribers)
            state.ticker_subscribers = list(previous_ticker_subscribers)
            state.latest_price_subscribers = list(previous_latest_price_subscribers)
            state.bar_subscribers = list(previous_bar_subscribers)
            self._metrics.record_failure()
            timestamp = datetime.now(timezone.utc)
            self._record_failure_locked(strategy_id, timestamp)
            self._last_failure_at = timestamp
            self._notify_state_change_from_sync()
            message = f"Market data service unavailable for {symbol} ({timeframe or 'default'}): {exc}"
            self._record_data_issue(
                strategy_id,
                symbol,
                timeframe,
                message=message,
                code="market_data/unavailable",
                timestamp=timestamp,
                details={
                    "event": "strategy.market_data.subscription_failure",
                    "reason": "unavailable",
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "error": str(exc),
                },
            )
            LOGGER.warning(
                "Market data service unavailable when ensuring strategy market data for %s (%s): %s",
                symbol,
                timeframe,
                exc,
                extra={
                    "event": "strategy.market_data.subscription_failure",
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "reason": "unavailable",
                },
            )
            return StrategyMarketDataCoordinator.EnsureOutcome(
                success=False,
                cause_code="market_data/unavailable",
                message=str(exc),
            )
        except Exception as exc:
            state.total = previous_total
            state.stream_counts.clear()
            state.stream_counts.update(previous_counts)
            state.active_streams = previous_active
            state.disabled_streams = set(previous_disabled)
            state.channels.clear()
            state.channels.update(previous_channels)
            if previous_total == 0:
                self._subscription_counts.pop(key, None)
            state.subscribers = previous_subscribers
            state.symbol_state = previous_symbol_state
            state.dom_subscribers = list(previous_dom_subscribers)
            state.ticker_subscribers = list(previous_ticker_subscribers)
            state.latest_price_subscribers = list(previous_latest_price_subscribers)
            state.bar_subscribers = list(previous_bar_subscribers)
            self._metrics.record_failure()
            timestamp = datetime.now(timezone.utc)
            self._record_failure_locked(strategy_id, timestamp)
            self._last_failure_at = timestamp
            self._notify_state_change_from_sync()
            message = f"Market data subscription failed for {symbol} ({timeframe or 'default'}): {exc}"
            self._record_data_issue(
                strategy_id,
                symbol,
                timeframe,
                message=message,
                code="market_data/unexpected_error",
                timestamp=timestamp,
                details={
                    "event": "strategy.market_data.subscription_failure",
                    "reason": "unexpected_error",
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "error": str(exc),
                    "exception_type": type(exc).__name__,
                },
            )
            LOGGER.exception(
                "Failed to ensure strategy market data for %s (%s)",
                symbol,
                timeframe,
                extra={
                    "event": "strategy.market_data.subscription_failure",
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "reason": "unexpected_error",
                },
            )
            return StrategyMarketDataCoordinator.EnsureOutcome(
                success=False,
                cause_code="market_data/unexpected_error",
                message=str(exc),
            )

        if "bar" in desired_streams:
            bar_timeframes: list[str | None] = []
            missing_timeframes = 0
            for entry in result.bar_subscribers:
                if not isinstance(entry, Mapping):
                    continue
                candidate = entry.get("timeframe")
                if not candidate:
                    metadata_candidate = None
                    metadata_value = entry.get("metadata")
                    if isinstance(metadata_value, Mapping):
                        metadata_candidate = metadata_value.get("timeframe") or metadata_value.get(
                            "bar_timeframe"
                        )
                    candidate = metadata_candidate
                if candidate:
                    bar_timeframes.append(str(candidate))
                else:
                    missing_timeframes += 1
            LOGGER.debug(
                "Bar subscriber timeframes resolved",
                extra={
                    "event": "strategy.market_data.bar_subscribers.timeframe",
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "subscription_id": result.subscription_id,
                    "subscriber_count": len(result.bar_subscribers),
                    "missing_timeframes": missing_timeframes,
                    "sample_timeframes": bar_timeframes[:5],
                },
            )

        if not result.success:
            state.total = previous_total
            state.stream_counts.clear()
            state.stream_counts.update(previous_counts)
            state.active_streams = previous_active
            state.disabled_streams = set(previous_disabled)
            state.channels.clear()
            state.channels.update(previous_channels)
            if previous_total == 0:
                self._subscription_counts.pop(key, None)
            state.subscribers = previous_subscribers
            state.symbol_state = previous_symbol_state
            state.dom_subscribers = list(previous_dom_subscribers)
            state.ticker_subscribers = list(previous_ticker_subscribers)
            state.latest_price_subscribers = list(previous_latest_price_subscribers)
            state.bar_subscribers = list(previous_bar_subscribers)
            self._metrics.record_failure()
            timestamp = datetime.now(timezone.utc)
            self._record_failure_locked(strategy_id, timestamp)
            self._last_failure_at = timestamp
            self._notify_state_change_from_sync()
            _reason = (
                "unavailable"
                if isinstance(result.error, MarketDataServiceUnavailable)
                else "rejected"
            )
            message = (
                f"Market data subscription {_reason} for {symbol} "
                f"({timeframe or 'default'}): {result.error or 'subscription rejected'}"
            )
            self._record_data_issue(
                strategy_id,
                symbol,
                timeframe,
                message=message,
                code=f"market_data/{_reason}",
                timestamp=timestamp,
                details={
                    "event": "strategy.market_data.subscription_failure",
                    "reason": _reason,
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "error": str(result.error or "subscription rejected"),
                },
            )
            LOGGER.warning(
                "Failed to ensure strategy market data for %s (%s): %s",
                symbol,
                timeframe,
                result.error,
                extra={
                    "event": "strategy.market_data.subscription_failure",
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "reason": _reason,
                },
            )
            return StrategyMarketDataCoordinator.EnsureOutcome(
                success=False,
                cause_code=f"market_data/{_reason}",
                message=str(result.error or "subscription rejected"),
            )

        normalised_enabled = _normalise_streams(result.enabled_streams)
        state.active_streams = normalised_enabled or desired_streams
        if normalised_enabled and normalised_enabled != desired_streams:
            state.disabled_streams = set(desired_streams - normalised_enabled)
        else:
            state.disabled_streams.clear()
        state.subscription_id = result.subscription_id
        state.subscribers = dict(subscribers_snapshot)
        state.symbol_state = result.symbol_state
        state.dom_subscribers = self._extract_owned_subscribers(
            result.dom_subscribers
        )
        state.ticker_subscribers = self._extract_owned_subscribers(
            result.ticker_subscribers
        )
        state.latest_price_subscribers = self._extract_owned_subscribers(
            getattr(result, "latest_price_subscribers", [])
        )
        state.bar_subscribers = self._extract_owned_subscribers(
            result.bar_subscribers
        )
        if state.subscription_id and (
            previous_total == 0
            or not previous_subscription_id
            or previous_subscription_id != state.subscription_id
        ):
            state.started_at = datetime.now(timezone.utc)
            LOGGER.info(
                "Ensured strategy market data subscription %s for %s (%s)",
                state.subscription_id,
                symbol,
                timeframe or "",
                extra={
                    "event": "strategy.market_data.subscription_ensured",
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "streams": sorted(state.active_streams),
                    "channels": dict(state.channels),
                },
            )
        timestamp = datetime.now(timezone.utc)
        self._record_success_locked(strategy_id, timestamp)
        self._record_subscription_status(
            strategy_id,
            symbol,
            timeframe,
            subscribed_at=timestamp,
        )
        return StrategyMarketDataCoordinator.EnsureOutcome(
            success=True,
            subscription_id=state.subscription_id,
        )

    async def _release_target_locked(
        self, strategy_id: str, demand: StrategySubscriptionDemand
    ) -> None:
        symbol = demand.symbol or ""
        timeframe = demand.timeframe
        key = (symbol, timeframe)
        state = self._subscription_counts.get(key)
        if state is None:
            return

        previous_total = state.total
        previous_counts = dict(state.stream_counts)
        previous_active = state.active_streams
        previous_channels = dict(state.channels)
        previous_subscribers = dict(state.subscribers)
        previous_symbol_state = state.symbol_state
        previous_dom_subscribers = list(state.dom_subscribers)
        previous_ticker_subscribers = list(state.ticker_subscribers)
        previous_latest_price_subscribers = list(state.latest_price_subscribers)
        previous_bar_subscribers = list(state.bar_subscribers)

        state.total = max(state.total - 1, 0)
        for stream in demand.streams:
            current = state.stream_counts.get(stream, 0)
            if current <= 1:
                state.stream_counts.pop(stream, None)
                state.channels.pop(stream, None)
            else:
                state.stream_counts[stream] = current - 1

        desired_streams = frozenset(
            stream for stream, count in state.stream_counts.items() if count > 0
        )
        desired_channels = {
            stream: channel
            for stream in desired_streams
            if (channel := state.channels.get(stream))
        }

        remaining_subscribers = dict(state.subscribers)
        remaining_subscribers.pop(strategy_id, None)
        subscriber_info = previous_subscribers.get(strategy_id)
        metadata = dict(subscriber_info.metadata) if subscriber_info else None

        def _restore_state() -> None:
            state.total = previous_total
            state.stream_counts.clear()
            state.stream_counts.update(previous_counts)
            state.active_streams = previous_active
            state.channels.clear()
            state.channels.update(previous_channels)
            if previous_total == 0:
                self._subscription_counts.pop(key, None)
            state.subscribers.clear()
            state.subscribers.update(previous_subscribers)
            state.symbol_state = previous_symbol_state
            state.dom_subscribers = list(previous_dom_subscribers)
            state.ticker_subscribers = list(previous_ticker_subscribers)
            state.latest_price_subscribers = list(previous_latest_price_subscribers)
            state.bar_subscribers = list(previous_bar_subscribers)

        if state.total == 0 or not desired_streams:
            source = self._resolve_strategy_source(strategy_id, metadata, self._owner_id)

            try:
                result = await self._run_bootstrap_call(
                    lambda: self._bootstrapper.release_subscription(
                        self._owner_id,
                        symbol,
                        timeframe,
                        source=source,
                        streams=frozenset(),
                        throttles=self._throttles,
                        channels={},
                    ),
                    context=f"releasing subscription for {symbol} ({timeframe or 'default'})",
                )
            except Exception:
                _restore_state()
                raise

            if result.success:
                self._subscription_counts.pop(key, None)
                return

            _restore_state()
            reason = "rejected"
            if isinstance(result.error, MarketDataServiceUnavailable):
                reason = "unavailable"
            elif result.error is not None:
                reason = "unexpected_error"
            LOGGER.warning(
                "Failed to release strategy market data for %s (%s): %s",
                symbol,
                timeframe,
                result.error,
                extra={
                    "event": "strategy.market_data.release_failure",
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "reason": reason,
                    "attempts": result.attempts,
                },
            )
            return

        source = self._resolve_strategy_source(strategy_id, metadata, self._owner_id)
        
        try:
            result = await self._run_bootstrap_call(
                lambda: self._bootstrapper.release_subscription(
                    self._owner_id,
                    symbol,
                    timeframe,
                    source=source,
                    streams=desired_streams,
                    throttles=self._throttles,
                    channels=desired_channels,
                ),
                context=f"updating subscription release for {symbol} ({timeframe or 'default'})",
            )
        except Exception:
            _restore_state()
            raise

        if result.success:
            normalised_enabled = _normalise_streams(result.enabled_streams)
            state.active_streams = normalised_enabled or desired_streams
            if state.total == 0:
                state.started_at = None
            state.subscribers = dict(remaining_subscribers)
            state.symbol_state = result.symbol_state
            state.dom_subscribers = self._extract_owned_subscribers(
                result.dom_subscribers
            )
            state.ticker_subscribers = self._extract_owned_subscribers(
                result.ticker_subscribers
            )
            state.latest_price_subscribers = self._extract_owned_subscribers(
                getattr(result, "latest_price_subscribers", [])
            )
            state.bar_subscribers = self._extract_owned_subscribers(
                result.bar_subscribers
            )
            return

        _restore_state()
        reason = "rejected"
        if isinstance(result.error, MarketDataServiceUnavailable):
            reason = "unavailable"
        elif result.error is not None:
            reason = "unexpected_error"
        LOGGER.warning(
            "Failed to release strategy market data for %s (%s): %s",
            symbol,
            timeframe,
            result.error,
            extra={
                "event": "strategy.market_data.release_failure",
                "strategy_id": strategy_id,
                "symbol": symbol,
                "timeframe": timeframe or "",
                "reason": reason,
                "attempts": result.attempts,
            },
        )

    def record_retry_attempt(self, strategy_id: str | None = None) -> None:
        self._metrics.record_retry()
        timestamp = datetime.now(timezone.utc)
        self._last_retry_at = timestamp

        async def _update() -> None:
            self._capture_event_loop()
            async with self._lock:
                if strategy_id is None:
                    for health in self._strategy_health.values():
                        health.last_retry_at = timestamp
                else:
                    self._get_or_create_health(strategy_id).last_retry_at = timestamp

        try:
            current = asyncio.get_running_loop()
            target = self.get_event_loop()
            if target is not None and target is not current:
                future = asyncio.run_coroutine_threadsafe(_update(), target)
                future.add_done_callback(
                    lambda fut: _handle_threadsafe_result(
                        fut,
                        context="Failed to update retry attempt in coordinator",
                    )
                )
            else:
                current.create_task(_update())
        except RuntimeError:
            # No running loop; apply synchronously as best-effort fallback
            if strategy_id is None:
                for health in self._strategy_health.values():
                    health.last_retry_at = timestamp
            else:
                self._get_or_create_health(strategy_id).last_retry_at = timestamp
        self._notify_state_change_from_sync()

    def metrics_snapshot(self) -> Mapping[str, int]:
        return dict(self._metrics.snapshot())

    async def snapshot_state(self) -> Mapping[str, Any]:
        self._capture_event_loop()
        async with self._lock:
            subscriptions: list[dict[str, Any]] = []
            for (symbol_key, timeframe), state in self._subscription_counts.items():
                if state.total <= 0 or not state.subscription_id:
                    continue
                symbol_value = symbol_key or None
                strategies: set[str] = set()
                for sid, demands in self._strategy_targets.items():
                    for demand in demands.values():
                        if not demand.is_active():
                            continue
                        if (demand.symbol or "") != symbol_key:
                            continue
                        if demand.timeframe != timeframe:
                            continue
                        strategies.add(sid)
                subscriptions.append(
                    {
                        "subscription_id": state.subscription_id,
                        "symbol": symbol_value,
                        "timeframe": timeframe,
                        "streams": sorted(state.active_streams),
                        "channels": dict(state.channels),
                        "owner_id": self._owner_id,
                        "symbol_state": state.symbol_state,
                        "dom_subscribers": [
                            dict(entry) for entry in state.dom_subscribers
                        ],
                        "ticker_subscribers": [
                            dict(entry) for entry in state.ticker_subscribers
                        ],
                        "latest_price_subscribers": [
                            dict(entry) for entry in state.latest_price_subscribers
                        ],
                        "bar_subscribers": [
                            dict(entry) for entry in state.bar_subscribers
                        ],
                        "started_at": state.started_at,
                        "strategy_ids": sorted(strategies),
                        "ref_count": state.total,
                    }
                )
            strategies_snapshot: dict[str, Any] = {}
            for sid, demands in self._strategy_targets.items():
                targets: list[dict[str, Any]] = []
                for idx, demand in enumerate(demands.values()):
                    targets.append(
                        {
                            "symbol": demand.symbol,
                            "timeframe": demand.timeframe,
                            "streams": sorted(demand.streams),
                            "channels": dict(demand.channels),
                            "active": demand.is_active(),
                            "role": "primary" if idx == 0 else "secondary",
                        }
                    )
                if not targets:
                    continue
                primary = targets[0]
                secondary = targets[1] if len(targets) > 1 else None
                strategies_snapshot[sid] = {
                    "symbol": primary["symbol"],
                    "timeframe": primary["timeframe"],
                    "streams": primary["streams"],
                    "channels": primary["channels"],
                    "active": primary["active"],
                    "primary_symbol": primary["symbol"],
                    "primary_timeframe": primary["timeframe"],
                    "secondary_symbol": secondary["symbol"] if secondary else None,
                    "secondary_timeframe": secondary["timeframe"] if secondary else None,
                    "targets": targets,
                }
            health_snapshot = {
                sid: self._export_health(health)
                for sid, health in self._strategy_health.items()
            }
            last_failure = self._last_failure_at
            last_retry = self._last_retry_at
        metrics = self.metrics_snapshot()
        return {
            "subscriptions": subscriptions,
            "strategies": strategies_snapshot,
            "health": health_snapshot,
            "last_failure_at": last_failure,
            "last_retry_at": last_retry,
            "metrics": dict(metrics),
        }


@dataclass(slots=True)
class _CachedPositionEntry:
    position: float = 0.0
    unrealized_pnl: float | None = None
    loss_duration: float = 0.0
    loss_started_at: datetime | None = None
    avg_entry_price: float | None = None
    observed_at: datetime | None = None


def _extract_account_snapshot_quantities(
    payload: Mapping[str, Any] | None,
) -> dict[str, float]:
    """Extract per-symbol quantities from an account snapshot payload."""

    if not isinstance(payload, Mapping):
        return {}

    quantities: dict[str, float] = {}

    def _signed_quantity_from_mapping(value: Mapping[str, Any]) -> float | None:
        # Prefer explicitly signed fields before falling back to absolute quantity-like values.
        for field_name in (
            "net_position",
            "netPosition",
            "position",
            "signed_position",
            "signedPosition",
            "net",
        ):
            quantity = _coerce_float(value.get(field_name))
            if quantity is not None:
                return quantity

        quantity = None
        quantity_from_unsigned_field = False
        for field_name in (
            "quantity",
            "qty",
            "size",
            "position_qty",
            "positionQty",
            "value",
        ):
            quantity = _coerce_float(value.get(field_name))
            if quantity is not None:
                quantity_from_unsigned_field = True
                break
        if quantity is None:
            return None
        if not quantity_from_unsigned_field or quantity == 0:
            return quantity

        for direction_value in (
            value.get("position_side"),
            value.get("positionSide"),
            value.get("side"),
            value.get("direction"),
            value.get("action"),
        ):
            if not isinstance(direction_value, str):
                continue
            token = direction_value.strip().lower()
            if token in {"short", "sell", "short_sell", "shortsell", "-1", "negative"}:
                return -abs(quantity)
            if token in {"long", "buy", "1", "positive"}:
                return abs(quantity)
        return quantity

    def _consume(container: object) -> None:
        if isinstance(container, Mapping):
            for key, value in container.items():
                symbol_candidate = None
                quantity: float | None = None
                if isinstance(value, Mapping):
                    symbol_candidate = value.get("symbol") or value.get("ticker")
                    quantity = _signed_quantity_from_mapping(value)
                    if quantity is None and len(value) == 1:
                        quantity = _coerce_float(next(iter(value.values())))
                else:
                    quantity = _coerce_float(value)
                if symbol_candidate is None:
                    symbol_candidate = key
                symbol_key = _normalise_symbol(symbol_candidate)
                if symbol_key and quantity is not None:
                    root_key = _extract_future_root(symbol_key) or symbol_key
                    quantities[root_key] = quantities.get(root_key, 0.0) + float(quantity)
        elif isinstance(container, Sequence) and not isinstance(
            container, (str, bytes, bytearray)
        ):
            for item in container:
                if not isinstance(item, Mapping):
                    continue
                symbol_candidate = item.get("symbol") or item.get("ticker") or item.get("code")
                if not symbol_candidate:
                    # Fall back to a nested field name when the symbol is represented as the key.
                    for key in ("contract", "instrument", "name"):
                        symbol_candidate = item.get(key)
                        if symbol_candidate:
                            break
                quantity = _signed_quantity_from_mapping(item)
                symbol_key = _normalise_symbol(symbol_candidate)
                if symbol_key and quantity is not None:
                    root_key = _extract_future_root(symbol_key) or symbol_key
                    quantities[root_key] = quantities.get(root_key, 0.0) + float(quantity)

    # Known locations for per-symbol quantities.
    for key in ("positions", "position_metrics", "positions_summary"):
        _consume(payload.get(key))

    metrics = payload.get("metrics")
    if isinstance(metrics, Mapping):
        for key in ("positions", "position_metrics", "positions_summary"):
            _consume(metrics.get(key))
        for metric_key, value in metrics.items():
            if not isinstance(metric_key, str):
                continue
            symbol_key = None
            lowered = metric_key.lower()
            if lowered.startswith("position:"):
                symbol_key = metric_key.split(":", 1)[1]
            elif lowered.startswith("net_position:"):
                symbol_key = metric_key.split(":", 1)[1]
            elif lowered.startswith("position_"):
                symbol_key = metric_key[len("position_") :]
            if symbol_key is None:
                continue
            normalized_symbol = _normalise_symbol(symbol_key)
            if not normalized_symbol:
                continue
            quantity = _coerce_float(value)
            if quantity is not None:
                root_key = _extract_future_root(normalized_symbol) or normalized_symbol
                quantities[root_key] = quantities.get(root_key, 0.0) + float(quantity)

    return quantities


@dataclass(slots=True)
class StrategyServiceResources:
    """Collection of components required by the strategy service."""

    manager: StrategyManager = field(default_factory=StrategyManager)
    registry: StrategyRegistry = field(default_factory=StrategyRegistry)
    performance_service: StrategyPerformanceService | None = None
    performance_repository: StrategyPerformanceRepository | None = None
    metrics_scheduler: StrategyMetricsScheduler | None = None
    runner_factory: Callable[[StrategyManager], StrategyRunner] | None = None
    shared_dependencies: dict[str, Any] = field(default_factory=dict)
    repository: StrategyRepository | None = None
    risk_repository: StrategyRiskSettingsRepository | None = None
    feedback_repository: StrategyFeedbackRepository | None = None
    runtime_simulation_repository: StrategyRuntimeSimulationRepository | None = None
    news_trade_execution_repository: NewsTradeExecutionRepository | None = None
    redis_manager: RedisClientManager | None = None
    pubsub_channel: PubSubChannel | None = None
    data_layer_manager: DataSourceManagerProtocol | None = None
    logging_config: LoggingConfig | None = None
    runtime_telemetry: DomRuntimeTelemetryService | None = None
    audit_reporter: AuditEventReporter | None = None
    market_data_bootstrapper: MarketDataSubscriptionBootstrapper | None = None
    subscription_coordinator: StrategyMarketDataCoordinator | None = None
    subscription_metrics: SubscriptionHealthMetrics = field(
        default_factory=SubscriptionHealthMetrics
    )
    market_data_throttles: dict[str, float | None] = field(default_factory=dict)
    dom_service: RedisDomService | None = None
    risk_manager: StrategyRiskManager | None = None
    orders_client: AsyncOrdersClient | None = None
    order_executor: StrategyOrderExecutor | None = None
    guardrails: StrategyGuardrails | None = None
    stop_handler: StopHandler | None = None
    monitor: "StrategyServiceMonitor" = field(default_factory=lambda: _create_strategy_service_monitor())
    predictive_runner: "PredictiveLiveStrategyRunner | None" = None
    predictive_news_provider: Callable[[str, str, int | None], Any] | None = None
    account_client: AccountServiceClient | None = None
    position_subscriber: Any | None = None
    account_snapshot_listener: Any | None = None
    risk_client: RiskServiceClient | None = None
    risk_config_resolver: ServiceConfigResolver | None = None
    _settings: "StrategyServiceSettings | None" = field(
        default=None, init=False, repr=False
    )
    _strategy_configs: dict[str, StrategyConfigModel] = field(
        default_factory=dict, init=False, repr=False
    )
    _strategy_db_ids: dict[str, StrategyIdentifier] = field(
        default_factory=dict, init=False, repr=False
    )
    _dom_refresh_attempts: dict[str, float] = field(
        default_factory=dict, init=False, repr=False
    )
    _market_data_runner: StrategyRunner | None = field(default=None, init=False, repr=False)
    _market_data_handlers_attached: bool = field(
        default=False, init=False, repr=False
    )
    _risk_handlers_attached: bool = field(
        default=False, init=False, repr=False
    )
    _metrics_handlers_attached: bool = field(
        default=False, init=False, repr=False
    )
    _runtime_snapshot_handlers_attached: bool = field(
        default=False, init=False, repr=False
    )
    _position_cache: dict[str, "_CachedPositionEntry"] = field(
        default_factory=dict, init=False, repr=False
    )
    _position_subscriber_channel: str | None = field(
        default=None, init=False, repr=False
    )
    _position_subscriber_started_at: datetime | None = field(
        default=None, init=False, repr=False
    )
    _position_subscriber_last_message_at: datetime | None = field(
        default=None, init=False, repr=False
    )
    _position_subscriber_needs_retry: bool = field(
        default=False, init=False, repr=False
    )
    _position_subscriber_starting: bool = field(
        default=False, init=False, repr=False
    )
    _position_subscriber_needs_retry: bool = field(
        default=False, init=False, repr=False
    )
    _position_subscriber_starting: bool = field(
        default=False, init=False, repr=False
    )
    _account_snapshot_cache: dict[str, float] = field(
        default_factory=dict, init=False, repr=False
    )
    _strategy_configs_by_id: dict[StrategyIdentifier, StrategyConfigModel] = field(
        default_factory=dict, init=False, repr=False
    )
    _risk_symbol_index: dict[StrategyIdentifier, str] = field(
        default_factory=dict, init=False, repr=False
    )
    _strategies_by_symbol: dict[str, set[StrategyIdentifier]] = field(
        default_factory=dict, init=False, repr=False
    )
    _risk_mapping_missing_logged: set[StrategyIdentifier] = field(
        default_factory=set, init=False, repr=False
    )
    _risk_symbol_no_mapping_logged: set[str] = field(
        default_factory=set, init=False, repr=False
    )
    _market_data_snapshot_lock: threading.Lock = field(init=False, repr=False)
    _latest_market_data_snapshot: dict[str, Any] | None = field(
        default=None, init=False, repr=False
    )
    _market_data_snapshot_seeded: bool = field(default=False, init=False, repr=False)
    _market_data_event_loop: asyncio.AbstractEventLoop | None = field(
        default=None, init=False, repr=False
    )
    _market_data_event_loop_thread: threading.Thread | None = field(
        default=None, init=False, repr=False
    )
    _runtime_snapshot_intervals: dict[str, asyncio.Handle] = field(
        default_factory=dict, init=False, repr=False
    )
    _market_data_publish_pending: bool = field(
        default=False, init=False, repr=False
    )
    _market_data_publish_last: float = field(
        default=0.0, init=False, repr=False
    )
    _market_data_publish_min_interval: float = field(
        default=5.0, init=False, repr=False
    )

    def __post_init__(self) -> None:
        self._market_data_snapshot_lock = threading.Lock()

    def _pubsub_kwargs(self) -> dict[str, float]:
        settings = self._settings
        kwargs: dict[str, float] = {}
        if settings is None:
            return kwargs
        heartbeat = getattr(settings, "pubsub_heartbeat_interval_seconds", None)
        if heartbeat is not None:
            try:
                kwargs["heartbeat_interval"] = float(heartbeat)
            except (TypeError, ValueError):
                pass
        idle = getattr(settings, "pubsub_idle_timeout_seconds", None)
        if idle is not None:
            try:
                kwargs["idle_timeout"] = float(idle)
            except (TypeError, ValueError):
                pass
        return kwargs

    def _ensure_market_data_event_loop(self) -> None:
        loop = self._market_data_event_loop
        if loop is not None and loop.is_running() and not loop.is_closed():
            return

        if loop is not None and loop.is_closed():
            self._market_data_event_loop = None
            loop = None

        existing_thread = self._market_data_event_loop_thread
        if (
            loop is not None
            and existing_thread is not None
            and existing_thread.is_alive()
        ):
            return

        def _run_loop(target: asyncio.AbstractEventLoop) -> None:
            asyncio.set_event_loop(target)
            target.run_forever()

        loop = asyncio.new_event_loop()
        thread = threading.Thread(
            target=_run_loop, name="strategy-market-data-loop", args=(loop,), daemon=True
        )
        thread.start()
        self._market_data_event_loop = loop
        self._market_data_event_loop_thread = thread

    def _capture_market_data_event_loop(
        self, loop: asyncio.AbstractEventLoop | None = None
    ) -> None:
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        if loop is None or loop.is_closed():
            return
        existing_loop = self._market_data_event_loop
        if existing_loop is not None:
            if existing_loop is loop:
                return
            if existing_loop.is_running() and not existing_loop.is_closed():
                return
        if not loop.is_running():
            return
        self._market_data_event_loop = loop
        coordinator = self.subscription_coordinator
        if coordinator is not None:
            coordinator.set_event_loop(loop)

    def _attach_market_data_snapshot_handlers(self) -> None:
        callback = self._schedule_market_data_snapshot_publish
        has_source = False
        self._ensure_market_data_event_loop()
        coordinator = self.subscription_coordinator
        if coordinator is not None:
            coordinator.set_state_change_callback(callback)
            if self._market_data_event_loop is not None:
                coordinator.set_event_loop(self._market_data_event_loop)
            has_source = True
        telemetry = self.runtime_telemetry
        if telemetry is not None:
            telemetry.set_update_callback(callback)
            has_source = True
        if has_source and not self._market_data_snapshot_seeded:
            self._schedule_market_data_snapshot_publish()
            self._market_data_snapshot_seeded = True

    def _cancel_runtime_snapshot_interval(self, strategy_id: str) -> None:
        handle = self._runtime_snapshot_intervals.pop(strategy_id, None)
        if handle is not None:
            handle.cancel()

    def _start_runtime_snapshot_interval(
        self, strategy: BaseStrategy, *, interval_seconds: float = 3.0
    ) -> None:
        self._ensure_market_data_event_loop()

        target_loop = self._market_data_event_loop
        if target_loop is None or target_loop.is_closed() or not target_loop.is_running():
            LOGGER.debug(
                "Unable to schedule runtime telemetry snapshot; event loop unavailable",
            )
            return

        def _tick() -> None:
            if not strategy.active:
                self._cancel_runtime_snapshot_interval(strategy.name)
                return
            self._schedule_market_data_snapshot_publish()
            handle = target_loop.call_later(interval_seconds, _tick)
            self._runtime_snapshot_intervals[strategy.name] = handle

        self._cancel_runtime_snapshot_interval(strategy.name)
        target_loop.call_soon_threadsafe(
            lambda: self._runtime_snapshot_intervals.update(
                {strategy.name: target_loop.call_later(interval_seconds, _tick)}
            )
        )

    def _schedule_market_data_snapshot_publish(self) -> None:
        if self._market_data_publish_pending:
            return
        now = time.monotonic()
        if now - self._market_data_publish_last < self._market_data_publish_min_interval:
            return
        self._market_data_publish_last = now
        self._ensure_market_data_event_loop()
        target_loop = self._market_data_event_loop
        if target_loop is not None and not target_loop.is_closed() and target_loop.is_running():
            future = asyncio.run_coroutine_threadsafe(
                self._publish_market_data_snapshot(), target_loop
            )
            self._market_data_publish_pending = True
            future.add_done_callback(
                lambda fut: _handle_threadsafe_result(
                    fut, context="Failed to publish strategy market data snapshot"
                )
            )
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            LOGGER.warning(
                "Unable to schedule market data snapshot publish; event loop not available"
            )
            return
        self._market_data_publish_pending = True
        loop.create_task(self._publish_market_data_snapshot())

    async def _publish_market_data_snapshot(self) -> None:
        self._ensure_market_data_event_loop()
        coordinator_snapshot: Mapping[str, Any] | None = None
        coordinator = self.subscription_coordinator
        if coordinator is not None:
            try:
                try:
                    current_loop = asyncio.get_running_loop()
                except RuntimeError:
                    current_loop = None
                coordinator_loop = coordinator.get_event_loop()
                if (
                    coordinator_loop is not None
                    and coordinator_loop is not current_loop
                ):
                    future = asyncio.run_coroutine_threadsafe(
                        coordinator.snapshot_state(), coordinator_loop
                    )
                    coordinator_snapshot = await asyncio.wrap_future(future)
                else:
                    coordinator_snapshot = await coordinator.snapshot_state()
            except Exception:
                LOGGER.exception(
                    "Failed to build strategy market data snapshot from coordinator"
                )

        telemetry_snapshot: Mapping[str, Any] = {}
        telemetry = self.runtime_telemetry
        if telemetry is not None:
            try:
                telemetry_snapshot = telemetry.snapshot_all()
            except Exception:
                LOGGER.exception(
                    "Failed to collect runtime telemetry snapshot for market data"
                )
                telemetry_snapshot = {}

        def _isoformat(value: Any) -> Any:
            if isinstance(value, datetime):
                if value.tzinfo is None:
                    value = value.replace(tzinfo=timezone.utc)
                else:
                    value = value.astimezone(timezone.utc)
                return value.isoformat()
            return value

        def _stringify_keys(value: Any) -> Any:
            if isinstance(value, Mapping):
                return {str(key): _stringify_keys(item) for key, item in value.items()}
            if isinstance(value, list):
                return [_stringify_keys(item) for item in value]
            return value

        timestamp = datetime.now(timezone.utc).isoformat()
        payload: dict[str, Any] = {
            "timestamp": timestamp,
            "subscriptions": [],
            "telemetry": _stringify_keys(telemetry_snapshot),
        }

        if coordinator_snapshot is not None:
            subscriptions_payload: list[dict[str, Any]] = []
            for entry in coordinator_snapshot.get("subscriptions", []):
                record = dict(entry)
                record["started_at"] = _isoformat(record.get("started_at"))
                subscriptions_payload.append(record)
            payload["subscriptions"] = subscriptions_payload

            strategies_snapshot = coordinator_snapshot.get("strategies")
            if strategies_snapshot:
                try:
                    payload["strategies"] = _stringify_keys(dict(strategies_snapshot))
                except Exception:
                    payload["strategies"] = _stringify_keys(copy.deepcopy(strategies_snapshot))

            health_snapshot = coordinator_snapshot.get("health")
            if health_snapshot:
                normalised_health: dict[str, dict[str, Any]] = {}
                for sid, details in health_snapshot.items():
                    converted = {}
                    for key, value in details.items():
                        converted[key] = _isoformat(value)
                    normalised_health[str(sid)] = converted
                payload["health"] = _stringify_keys(normalised_health)

            metrics_snapshot = coordinator_snapshot.get("metrics")
            if metrics_snapshot:
                payload["metrics"] = _stringify_keys(dict(metrics_snapshot))

            last_failure = coordinator_snapshot.get("last_failure_at")
            if last_failure:
                payload["last_failure_at"] = _isoformat(last_failure)
            last_retry = coordinator_snapshot.get("last_retry_at")
            if last_retry:
                payload["last_retry_at"] = _isoformat(last_retry)

        with self._market_data_snapshot_lock:
            self._latest_market_data_snapshot = payload

        channel = self.pubsub_channel
        if channel is None:
            self._market_data_publish_pending = False
            return
        try:
            await channel.publish("strategy.market_data", payload)
        except Exception:
            LOGGER.exception("Failed to publish strategy market data snapshot")
        finally:
            self._market_data_publish_pending = False

    def get_latest_market_data_snapshot(self) -> Mapping[str, Any] | None:
        snapshot = self._latest_market_data_snapshot
        if snapshot is None:
            return None
        return copy.deepcopy(snapshot)

    def _index_strategy_config(self, config: StrategyConfigModel | None) -> None:
        if config is None:
            return
        identifier = normalize_strategy_identifier(config.id)
        if identifier is not None:
            self._strategy_configs_by_id[identifier] = config

    def _resolve_strategy_symbol(
        self, config: StrategyConfigModel | None
    ) -> str | None:
        if config is None:
            return None
        candidates: list[str] = []
        if config.primary_symbol:
            candidates.append(str(config.primary_symbol))
        params = dict(config.parameters or {})
        for key in ("symbol", "primary_symbol", "ticker"):
            value = params.get(key)
            if value is None:
                continue
            candidates.append(str(value))
            break
        for candidate in candidates:
            normalised = _normalise_symbol(candidate)
            if normalised:
                return normalised
        return None

    def _refresh_risk_symbol_index(self) -> None:
        manager = self.risk_manager
        if manager is None:
            self._risk_symbol_index.clear()
            self._strategies_by_symbol.clear()
            self._risk_mapping_missing_logged.clear()
            return
        try:
            configs = getattr(manager, "_configs", {})
        except Exception:  # pragma: no cover - defensive attribute access
            configs = {}
        symbol_index: dict[StrategyIdentifier, str] = {}
        reverse: dict[str, set[StrategyIdentifier]] = {}
        previous_missing = set(self._risk_mapping_missing_logged)
        current_missing: set[StrategyIdentifier] = set()
        for strategy_id in configs.keys():
            config = self._strategy_configs_by_id.get(strategy_id)
            symbol = self._resolve_strategy_symbol(config)
            if not symbol:
                current_missing.add(strategy_id)
                try:
                    params = dict(getattr(config, "parameters", {}) or {})
                except Exception:
                    params = {}
                primary_symbol = getattr(config, "primary_symbol", None)
                title = getattr(config, "title", None)
                if strategy_id not in previous_missing:
                    LOGGER.warning(
                        "Missing symbol mapping for strategy",
                        extra={
                            "event": "strategy.risk.mapping_missing",
                            "payload": {
                                "strategy_id": str(strategy_id),
                                "strategy_title": title,
                                "missing_subscriber_config_key": {
                                    "primary_symbol": str(primary_symbol) if primary_symbol is not None else None,
                                    "param.symbol": str(params.get("symbol")) if params.get("symbol") is not None else None,
                                    "param.primary_symbol": str(params.get("primary_symbol")) if params.get("primary_symbol") is not None else None,
                                    "param.ticker": str(params.get("ticker")) if params.get("ticker") is not None else None,
                                },
                                "available_param_keys": sorted(list(params.keys())),
                            },
                        },
                    )
                continue
            symbol_index[strategy_id] = symbol
            reverse.setdefault(symbol, set()).add(strategy_id)
            root = _extract_future_root(symbol)
            if root and root != symbol:
                reverse.setdefault(root, set()).add(strategy_id)
        try:
            strategies: Iterable[BaseStrategy] = self.manager.iter_strategies()
        except Exception:
            strategies = ()
        for strategy in strategies:
            identifier = normalize_strategy_identifier(getattr(strategy, "identifier", None))
            if identifier is None:
                continue
            existing = symbol_index.get(identifier)
            runtime_symbol: str | None = None
            runtime_cfg = getattr(strategy, "runtime_config", None)
            if runtime_cfg is not None:
                runtime_symbol = _normalise_symbol(getattr(runtime_cfg, "primary_symbol", None))
            if not runtime_symbol:
                runtime_symbol = _normalise_symbol(getattr(strategy, "symbol", None))
            if not runtime_symbol:
                continue
            if not existing:
                symbol_index[identifier] = runtime_symbol
            reverse.setdefault(runtime_symbol, set()).add(identifier)
            runtime_root = _extract_future_root(runtime_symbol)
            if runtime_root and runtime_root != runtime_symbol:
                reverse.setdefault(runtime_root, set()).add(identifier)
        self._risk_symbol_index = symbol_index
        self._strategies_by_symbol = reverse
        self._risk_mapping_missing_logged = current_missing
        self._synchronise_snapshot_aliases()

    def _strategies_for_symbol(self, symbol: str | None) -> set[StrategyIdentifier]:
        normalised = _normalise_symbol(symbol) if symbol is not None else None
        if not normalised:
            return set()
        strategies = self._strategies_by_symbol.get(normalised)
        return set(strategies) if strategies else set()

    def _snapshot_alias_key(
        self, strategy_id: StrategyIdentifier | str | None, symbol_key: str
    ) -> str | None:
        if strategy_id is None:
            return None
        normalized = normalize_strategy_identifier(strategy_id)
        if normalized is None:
            text = str(strategy_id).strip()
            normalized = text or None
        if not normalized:
            return None
        return f"{normalized}:{symbol_key}"

    def _synchronise_snapshot_aliases(self) -> None:
        if not self._account_snapshot_cache:
            return

        alias_keys = [
            key for key in self._account_snapshot_cache.keys() if ":" in key
        ]
        for key in alias_keys:
            self._account_snapshot_cache.pop(key, None)
            self._position_cache.pop(key, None)

        base_items = [
            (key, value)
            for key, value in self._account_snapshot_cache.items()
            if ":" not in key
        ]
        observed_at = datetime.now(timezone.utc)
        for symbol_key, quantity in base_items:
            entry = self._position_cache.get(symbol_key)
            if entry is None or not isinstance(entry, _CachedPositionEntry):
                entry = _CachedPositionEntry()
                self._position_cache[symbol_key] = entry
            entry.position = quantity
            entry.observed_at = observed_at
            for strategy_id in self._strategies_for_symbol(symbol_key):
                alias_key = self._snapshot_alias_key(strategy_id, symbol_key)
                if alias_key is None:
                    continue
                self._account_snapshot_cache[alias_key] = quantity
                self._position_cache[alias_key] = entry

    def ingest_account_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        """Update caches using quantities derived from an account snapshot."""

        quantities = _extract_account_snapshot_quantities(snapshot)
        if not quantities:
            return

        observed_at = datetime.now(timezone.utc)
        for symbol_key, quantity in quantities.items():
            entry = self._position_cache.get(symbol_key)
            if entry is None or not isinstance(entry, _CachedPositionEntry):
                entry = _CachedPositionEntry()
                self._position_cache[symbol_key] = entry
            entry.position = quantity
            entry.observed_at = observed_at
            self._account_snapshot_cache[symbol_key] = quantity

        self._synchronise_snapshot_aliases()

    def snapshot_position(
        self, strategy_key: StrategyIdentifier | str | None, symbol: str
    ) -> float | None:
        symbol_key = _normalise_symbol(symbol)
        if not symbol_key:
            return None
        lookup_keys: list[str] = []
        alias = self._snapshot_alias_key(strategy_key, symbol_key)
        if alias is not None:
            lookup_keys.append(alias)
        lookup_keys.append(symbol_key)
        for key in lookup_keys:
            value = self._account_snapshot_cache.get(key)
            if value is not None:
                return float(value)
        for key in lookup_keys:
            entry = self._position_cache.get(key)
            if isinstance(entry, _CachedPositionEntry):
                try:
                    return float(entry.position)
                except (TypeError, ValueError):
                    pass
        return None

    def _create_account_snapshot_listener(self) -> Any | None:
        if self.pubsub_channel is None:
            return None

        class AccountSnapshotListener:
            def __init__(self, resources: "StrategyServiceResources") -> None:
                self._resources = resources
                self._pubsub = resources.pubsub_channel
                self._task: asyncio.Task[None] | None = None

            async def start(self, channel: str) -> None:
                if self._task is not None:
                    return
                self._task = asyncio.create_task(self._listen(channel))

            async def stop(self) -> None:
                task = self._task
                if task is None:
                    return
                self._task = None
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            async def _listen(self, channel: str) -> None:
                try:
                    listener = await self._pubsub.listen(channel)
                    async for payload in listener:
                        if isinstance(payload, Mapping):
                            self._resources.ingest_account_snapshot(payload)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.warning("Account snapshot listener error: %s", exc)

        return AccountSnapshotListener(self)

    def _ensure_account_observers(self) -> None:
        """Ensure position subscriber and snapshot listener are initialised."""

        if self.pubsub_channel is None and self.redis_manager is not None:
            self.pubsub_channel = PubSubChannel(
                self.redis_manager,
                restart_on_reconnect_failure=True,
                **self._pubsub_kwargs(),
            )

        if self.redis_manager is not None and self.position_subscriber is None:
            subscriber = self._create_position_subscriber()
            if subscriber is not None:
                self.position_subscriber = subscriber

        if self.account_snapshot_listener is None and self.pubsub_channel is not None:
            listener = self._create_account_snapshot_listener()
            if listener is not None:
                self.account_snapshot_listener = listener

    def _create_position_provider(self) -> Callable[..., float | Awaitable[float]] | None:
        """Create a position provider capable of returning cached or remote positions."""
        if self.account_client is None:
            return None

        cache = self._position_cache
        client = self.account_client
        cache_max_age_seconds = 5.0

        def _update_entry(
            key: str,
            *,
            position: float,
            unrealized: float | None,
            loss_duration: float | None,
            loss_started_at: datetime | None,
            avg_entry_price: float | None = None,
        ) -> _CachedPositionEntry:
            entry = cache.get(key)
            if entry is None:
                entry = _CachedPositionEntry()
            entry.position = position
            entry.unrealized_pnl = unrealized
            entry.loss_duration = max(float(loss_duration or 0.0), 0.0)
            entry.loss_started_at = loss_started_at
            if avg_entry_price is not None:
                try:
                    entry.avg_entry_price = float(avg_entry_price)
                except (TypeError, ValueError):
                    pass
            elif abs(position) < 1e-9:
                entry.avg_entry_price = None
            entry.observed_at = datetime.now(timezone.utc)
            cache[key] = entry
            return entry

        def _coerce_float(value: Any) -> float | None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        def _normalize_symbol_key(symbol_raw: Any) -> str | None:
            if symbol_raw is None:
                return None
            if isinstance(symbol_raw, str):
                normalized = _normalise_symbol(symbol_raw)
                if normalized is not None:
                    root_key = _extract_future_root(normalized) or normalized
                    return root_key
                text = symbol_raw.strip()
                return text or None
            text = str(symbol_raw).strip()
            if not text:
                return None
            normalized = _normalise_symbol(text)
            root_key = _extract_future_root(normalized) if normalized else ""
            return (root_key or normalized or text)

        def _lookup_keys(strategy_key: str | None, symbol_key: str) -> list[str]:
            keys = [symbol_key]
            if strategy_key:
                keys.insert(0, f"{strategy_key}:{symbol_key}")
            return keys

        async def _fetch_and_cache(strategy_key: str | None, symbol_key: str) -> float:
            value = 0.0
            seen_symbols: set[str] = set()
            try:
                response = await client.fetch_positions(refresh=True)
            except Exception as exc:  # pragma: no cover - network/cache failure path
                LOGGER.warning(
                    "Failed to fetch position snapshot for %s:%s: %s",
                    strategy_key,
                    symbol_key,
                    exc,
                )
            else:
                for entry in response.positions:
                    symbol_value = getattr(entry, "symbol", None)
                    position_value = getattr(entry, "position", None)
                    payload: Mapping[str, Any] | None = None
                    if symbol_value is None or position_value is None:
                        payload = entry.model_dump()
                        symbol_value = symbol_value or payload.get("symbol")
                        if position_value is None:
                            position_value = payload.get("position")
                    normalized_symbol = _normalize_symbol_key(symbol_value)
                    if normalized_symbol is None:
                        continue
                    try:
                        numeric_position = (
                            float(position_value) if position_value is not None else 0.0
                        )
                    except (TypeError, ValueError):
                        continue
                    unrealized = getattr(entry, "unrealized_pnl", None)
                    if unrealized is None and payload is not None:
                        unrealized = _coerce_float(payload.get("unrealized_pnl"))
                    avg_cost = getattr(entry, "avg_entry_price", None)
                    if avg_cost is None and payload is not None:
                        avg_cost = (
                            _coerce_float(payload.get("avg_cost"))
                            or _coerce_float(payload.get("average_cost"))
                            or _coerce_float(payload.get("avgPrice"))
                        )
                    loss_duration = getattr(entry, "loss_duration", None)
                    if loss_duration is None and payload is not None:
                        loss_duration = _coerce_float(payload.get("loss_duration"))
                    raw_started = getattr(entry, "loss_started_at", None)
                    if raw_started is None and payload is not None:
                        candidate = (
                            payload.get("loss_started_at")
                            or payload.get("last_negative_at")
                        )
                        raw_started = _parse_timestamp(candidate)
                    elif raw_started is not None and not isinstance(raw_started, datetime):
                        raw_started = _parse_timestamp(raw_started)
                    entry_obj = _update_entry(
                        normalized_symbol,
                        position=numeric_position,
                        unrealized=unrealized
                        if unrealized is None
                        else float(unrealized),
                        loss_duration=loss_duration,
                        loss_started_at=raw_started,
                        avg_entry_price=avg_cost,
                    )
                    seen_symbols.add(normalized_symbol)
                    for cache_key in list(cache.keys()):
                        if cache_key.endswith(f":{normalized_symbol}"):
                            cache[cache_key] = entry_obj
                if symbol_key not in seen_symbols:
                    entry_obj = _update_entry(
                        symbol_key,
                        position=0.0,
                        unrealized=None,
                        loss_duration=0.0,
                        loss_started_at=None,
                    )
                else:
                    entry_obj = cache.get(symbol_key)
                    if entry_obj is None:
                        entry_obj = _CachedPositionEntry()
                        cache[symbol_key] = entry_obj
                value = entry_obj.position
            entry_ref = cache.get(symbol_key)
            if entry_ref is None:
                entry_ref = _update_entry(
                    symbol_key,
                    position=value,
                    unrealized=None,
                    loss_duration=0.0,
                    loss_started_at=None,
                )
            for key in _lookup_keys(strategy_key, symbol_key):
                cache[key] = entry_ref
            return value

        def get_position(*args: Any) -> float | Awaitable[float]:
            if not args:
                raise TypeError("symbol argument is required")
            if len(args) == 1:
                strategy_key_raw: Any | None = None
                symbol_raw = args[0]
            elif len(args) == 2:
                strategy_key_raw, symbol_raw = args
            else:
                raise TypeError(
                    "position provider accepts either (symbol,) or (strategy_key, symbol)"
                )

            symbol_key = _normalize_symbol_key(symbol_raw)
            if symbol_key is None:
                raise TypeError("symbol must be a non-empty string")

            strategy_key = None
            if strategy_key_raw not in (None, ""):
                strategy_key = str(strategy_key_raw).strip() or None

            lookup_keys = _lookup_keys(strategy_key, symbol_key)
            for key in lookup_keys:
                entry = cache.get(key)
                if entry is not None:
                    observed_at = getattr(entry, "observed_at", None)
                    is_stale = (
                        observed_at is None
                        or (datetime.now(timezone.utc) - observed_at).total_seconds() > cache_max_age_seconds
                    )
                    if is_stale:
                        break
                    for alias in lookup_keys:
                        if alias not in cache:
                            cache[alias] = entry
                    return cache[key].position if key in cache else entry.position

            return _fetch_and_cache(strategy_key, symbol_key)

        return get_position

    def _create_position_subscriber(self) -> Any | None:
        """Create a position subscriber that listens to position updates."""
        if self.pubsub_channel is None:
            return None

        class PositionSubscriber:
            def __init__(self, resources: "StrategyServiceResources"):
                self._resources = resources
                self.pubsub = resources.pubsub_channel
                self.position_cache = resources._position_cache
                self._listener_task: asyncio.Task[None] | None = None

            async def _sync_entry_to_risk_manager(
                self,
                *,
                normalized_symbol: str,
                root_key: str,
                entry: _CachedPositionEntry,
            ) -> None:
                strategies = self._resources._strategies_for_symbol(root_key)
                if not strategies:
                    fallback: set[StrategyIdentifier] = set()
                    try:
                        configs = getattr(self._resources.risk_manager, "_configs", {})
                    except Exception:
                        configs = {}
                    for sid in list(configs.keys()):
                        cfg_model = self._resources.get_strategy_config(sid)
                        sym = self._resources._resolve_strategy_symbol(cfg_model)
                        sym_key = _normalise_symbol(sym)
                        if not sym_key:
                            continue
                        sym_root = _extract_future_root(sym_key)
                        if sym_key == root_key or sym_root == root_key:
                            fallback.add(sid)
                    try:
                        for strategy in self._resources.manager.iter_strategies():
                            identifier = normalize_strategy_identifier(getattr(strategy, "identifier", None))
                            if identifier is None:
                                continue
                            runtime_sym = _normalise_symbol(getattr(getattr(strategy, "runtime_config", None), "primary_symbol", None))
                            if not runtime_sym:
                                runtime_sym = _normalise_symbol(getattr(strategy, "symbol", None))
                            if not runtime_sym:
                                continue
                            runtime_root = _extract_future_root(runtime_sym)
                            if runtime_sym == root_key or runtime_root == root_key:
                                fallback.add(identifier)
                    except Exception:
                        pass
                    if fallback:
                        exact: list[StrategyIdentifier] = []
                        for sid in fallback:
                            cfg_model = self._resources.get_strategy_config(sid)
                            sym = _normalise_symbol(self._resources._resolve_strategy_symbol(cfg_model))
                            if sym == normalized_symbol:
                                exact.append(sid)
                        preferred: StrategyIdentifier | None = None
                        if exact:
                            preferred = min(exact, key=lambda s: str(s))
                        else:
                            preferred = min(fallback, key=lambda s: str(s))
                        chosen = {preferred} if preferred is not None else set(fallback)
                        mapped = self._resources._strategies_by_symbol.get(root_key, set())
                        merged = set(mapped) | set(chosen)
                        self._resources._strategies_by_symbol[root_key] = merged
                        strategies = set(chosen)
                    else:
                        try:
                            has_configs = bool(getattr(self._resources.risk_manager, "_configs", {}))
                        except Exception:
                            has_configs = False
                        try:
                            any_strategies = any(True for _ in self._resources.manager.iter_strategies())
                        except Exception:
                            any_strategies = False
                        if any_strategies or has_configs:
                            logged = self._resources._risk_symbol_no_mapping_logged
                            key = f"{normalized_symbol}:{root_key}"
                            if key not in logged:
                                logged.add(key)
                                LOGGER.warning(
                                    "No strategies mapped for symbol",
                                    extra={
                                        "event": "strategy.risk.no_mapping",
                                        "payload": {
                                            "symbol": normalized_symbol,
                                            "root": root_key,
                                        },
                                    },
                                )
                for strategy_id in strategies:
                    alias_key = f"{strategy_id}:{root_key}"
                    self.position_cache[alias_key] = entry
                risk_manager = getattr(self._resources, "risk_manager", None)
                if risk_manager is None:
                    try:
                        self._resources.risk_manager = StrategyRiskManager()
                        risk_manager = self._resources.risk_manager
                        if (
                            risk_manager is not None
                            and self._resources.stop_handler is not None
                        ):
                            risk_manager.set_stop_handler(self._resources.stop_handler)
                        if self._resources.risk_repository is not None:
                            await self._resources.refresh_risk_settings()
                    except Exception:
                        LOGGER.exception("Failed to initialise risk manager in subscriber")
                if risk_manager is not None and strategies:
                    for strategy_id in strategies:
                        try:
                            cfg_model = self._resources.get_strategy_config(strategy_id)
                            runtime_name = getattr(cfg_model, "title", None) if cfg_model is not None else None
                            strategy_obj = None
                            is_active = False
                            is_available = True
                            tz_name = None
                            if runtime_name:
                                try:
                                    strategy_obj = self._resources.manager.get(runtime_name)
                                    is_active = bool(getattr(strategy_obj, "active", False))
                                    try:
                                        is_available = bool(strategy_obj.runtime_config.is_available())
                                    except Exception:
                                        is_available = True
                                    tz_name = getattr(getattr(strategy_obj, "runtime_config", None), "schedule", None)
                                    tz_name = getattr(tz_name, "timezone", None)
                                except Exception:
                                    strategy_obj = None
                            if tz_name is None:
                                try:
                                    tz_name = getattr(getattr(cfg_model, "schedule", None), "timezone", None)
                                except Exception:
                                    tz_name = None
                            if tz_name is None:
                                tz_name = getattr(self._resources._settings, "market_timezone", "UTC")
                            try:
                                from zoneinfo import ZoneInfo
                                now_local = datetime.now(ZoneInfo(tz_name))
                            except Exception:
                                now_local = datetime.now(timezone.utc)
                            is_weekend = now_local.weekday() >= 5
                            if not is_active or not is_available or is_weekend:
                                try:
                                    await risk_manager.suspend_strategy(strategy_id)
                                except Exception:
                                    LOGGER.debug(
                                        "Failed to suspend risk manager for strategy %s",
                                        strategy_id,
                                        exc_info=True,
                                    )
                            else:
                                try:
                                    await risk_manager.resume_strategy(strategy_id)
                                except Exception:
                                    LOGGER.debug(
                                        "Failed to resume risk manager for strategy %s",
                                        strategy_id,
                                        exc_info=True,
                                    )
                            try:
                                if getattr(risk_manager, "_stop_handler", None) is None and self._resources.stop_handler is not None:
                                    risk_manager.set_stop_handler(self._resources.stop_handler)
                            except Exception:
                                LOGGER.debug(
                                    "Failed to attach stop handler for strategy %s",
                                    strategy_id,
                                    exc_info=True,
                                )
                            LOGGER.debug(
                                "Updating risk state",
                                extra={
                                    "event": "strategy.risk.update",
                                    "payload": {
                                        "strategy_id": str(strategy_id),
                                        "symbol": root_key,
                                        "net_position": entry.position,
                                        "unrealized_pnl": entry.unrealized_pnl,
                                        "loss_duration": entry.loss_duration,
                                        "avg_entry_price": entry.avg_entry_price,
                                    },
                                },
                            )
                            if strategy_obj is None:
                                try:
                                    strategy_obj = self._resources.manager.get(strategy_id)
                                except Exception:
                                    strategy_obj = None
                            if strategy_obj is not None:
                                try:
                                    strategy_obj.avg_entry_price = entry.avg_entry_price
                                    strategy_obj.entry_price = entry.avg_entry_price
                                except Exception:
                                    pass
                            await risk_manager.record_execution(
                                strategy_id,
                                symbol=root_key,
                                net_position=entry.position,
                                unrealized_pnl=entry.unrealized_pnl,
                                loss_duration=entry.loss_duration,
                                avg_entry_price=entry.avg_entry_price,
                            )
                        except Exception:
                            LOGGER.exception(
                                "Failed to update risk manager for strategy %s",
                                strategy_id,
                            )
                elif risk_manager is None:
                    LOGGER.warning(
                        "Risk manager not initialized",
                        extra={
                            "event": "strategy.risk.unavailable",
                        },
                    )

            async def start(self, channel: str) -> None:
                """Start listening to position updates."""
                if (
                    self._listener_task is not None
                    and not self._listener_task.done()
                ):
                    LOGGER.debug(
                        "Position subscriber already active",
                        extra={
                            "event": "account.positions.subscriber_running",
                            "payload": {
                                "channel": self._resources._position_subscriber_channel,
                            },
                        },
                    )
                    return

                started_at = datetime.now(timezone.utc)
                self._resources._position_subscriber_channel = channel
                self._resources._position_subscriber_started_at = started_at
                self._resources._position_subscriber_last_message_at = None
                LOGGER.info(
                    "Position subscriber starting",
                    extra={
                        "event": "account.positions.subscriber_starting",
                        "payload": {
                            "channel": channel,
                            "started_at": started_at.isoformat(),
                            "mapped_symbols": len(
                                getattr(self._resources, "_strategies_by_symbol", {}) or {}
                            ),
                        },
                    },
                )
                self._listener_task = asyncio.create_task(
                    self._listen_to_positions(channel)
                )
                
            async def stop(self) -> None:
                """Stop listening to position updates."""
                if self._listener_task is not None:
                    self._listener_task.cancel()
                    try:
                        await self._listener_task
                    except asyncio.CancelledError:
                        pass
                    self._listener_task = None
                    self._resources._position_subscriber_channel = None
                    
            async def _listen_to_positions(self, channel: str) -> None:
                try:
                    listener = await self.pubsub.listen(channel)
                    LOGGER.info(
                        "Position subscriber listening on channel %s",
                        channel,
                        extra={
                            "event": "account.positions.subscriber_listening",
                            "payload": {
                                "channel": channel,
                                "started_at": getattr(
                                    self._resources,
                                    "_position_subscriber_started_at",
                                    None,
                                ),
                            },
                        },
                    )
                    async for payload in listener:
                        now = datetime.now(timezone.utc)
                        self._resources._position_subscriber_last_message_at = now
                        try:
                            LOGGER.debug(
                                "Position subscriber heartbeat",
                                extra={
                                    "event": "account.positions.subscriber_heartbeat",
                                    "payload": {
                                        "channel": channel,
                                        "started_at": getattr(
                                            self._resources, "_position_subscriber_started_at", None
                                        ),
                                        "last_message_at": now.isoformat(),
                                        "mapped_symbols": len(
                                            getattr(self._resources, "_strategies_by_symbol", {}) or {}
                                        ),
                                    },
                                },
                            )
                        except Exception:
                            pass
                        if not isinstance(payload, Mapping):
                            LOGGER.debug(
                                "Positions payload ignored due to type",
                                extra={
                                    "event": "account.positions.payload_ignored",
                                    "payload": {
                                        "type": type(payload).__name__,
                                    },
                                },
                            )
                            continue
                        positions = payload.get("positions", [])
                        if not isinstance(positions, list):
                            LOGGER.debug(
                                "Positions field missing or invalid",
                                extra={
                                    "event": "account.positions.malformed",
                                    "payload": {
                                        "keys": list(payload.keys()),
                                    },
                                },
                            )
                            continue
                        try:
                            count = len(positions)
                        except Exception:
                            count = -1
                        LOGGER.debug(
                            "Positions batch received",
                            extra={
                                "event": "account.positions.batch",
                                "payload": {"count": count},
                            },
                        )
                        batch_entries: dict[str, _CachedPositionEntry] = {}
                        for position in positions:
                            if not isinstance(position, Mapping):
                                LOGGER.debug(
                                    "Position entry ignored due to type",
                                    extra={
                                        "event": "account.positions.entry_ignored",
                                        "payload": {"type": type(position).__name__},
                                    },
                                )
                                continue
                            symbol = position.get("symbol")
                            normalized_symbol = _normalise_symbol(symbol)
                            if normalized_symbol is None:
                                LOGGER.debug(
                                    "Position entry missing symbol",
                                    extra={
                                        "event": "account.positions.no_symbol",
                                    },
                                )
                                continue
                            root_key = _extract_future_root(normalized_symbol) or normalized_symbol
                            pos_value = _coerce_float(position.get("position"))
                            if pos_value is None:
                                LOGGER.debug(
                                    "Position entry missing numeric quantity",
                                    extra={
                                        "event": "account.positions.no_quantity",
                                        "payload": {"symbol": normalized_symbol},
                                    },
                                )
                                continue
                            entry = batch_entries.get(root_key)
                            if entry is None:
                                entry = self.position_cache.get(root_key)
                                if entry is None or not isinstance(entry, _CachedPositionEntry):
                                    entry = _CachedPositionEntry()
                                else:
                                    entry.position = 0.0
                                    entry.unrealized_pnl = None
                                    entry.loss_duration = 0.0
                                    entry.loss_started_at = None
                                    entry.avg_entry_price = None
                                    entry.observed_at = now
                                batch_entries[root_key] = entry
                            entry.position += pos_value
                            LOGGER.debug(
                                "Position update received",
                                extra={
                                    "event": "account.positions.update",
                                    "payload": {
                                        "symbol": normalized_symbol,
                                        "root": root_key,
                                        "position": pos_value,
                                        "unrealized_pnl": position.get("unrealized_pnl") or position.get("unrealizedPnl") or position.get("unrealizedPNL"),
                                        "received_at": now.isoformat(),
                                    },
                                },
                            )
                            if abs(entry.position) < 1e-9:
                                entry.unrealized_pnl = None
                                entry.loss_duration = 0.0
                                entry.loss_started_at = None
                                entry.avg_entry_price = None
                                entry.observed_at = now
                                try:
                                    coordinator = getattr(self._resources, "subscription_coordinator", None)
                                except Exception:
                                    coordinator = None
                                if coordinator is not None:
                                    try:
                                        strategies = self._resources._strategies_for_symbol(root_key)
                                    except Exception:
                                        strategies = set()
                                    for strategy_id in strategies:
                                        try:
                                            cfg_model = self._resources.get_strategy_config(strategy_id)
                                            runtime_name = (
                                                getattr(cfg_model, "title", None)
                                                if cfg_model is not None
                                                else None
                                            )
                                            # Do not release subscriptions for active strategies.
                                            # Position snapshots can transiently report zero while
                                            # an active strategy still requires market data.
                                            strategy_obj = None
                                            manager_ref = getattr(self._resources, "manager", None)
                                            if manager_ref is not None:
                                                if runtime_name:
                                                    with contextlib.suppress(Exception):
                                                        strategy_obj = manager_ref.get(runtime_name)
                                                if strategy_obj is None:
                                                    with contextlib.suppress(Exception):
                                                        strategy_obj = manager_ref.get(str(strategy_id))
                                            if strategy_obj is not None and getattr(strategy_obj, "active", False):
                                                continue

                                            target_id = runtime_name or str(strategy_id)
                                            await coordinator.release(target_id)
                                        except Exception:
                                            pass
                                self.position_cache[root_key] = entry
                                for cache_key in list(self.position_cache.keys()):
                                    if cache_key.endswith(f":{root_key}"):
                                        self.position_cache[cache_key] = entry
                                await self._sync_entry_to_risk_manager(
                                    normalized_symbol=normalized_symbol,
                                    root_key=root_key,
                                    entry=entry,
                                )
                                continue
                            unrealized = _coerce_float(position.get("unrealized_pnl"))
                            if unrealized is None:
                                unrealized = _coerce_float(position.get("unrealizedPnl"))
                            if unrealized is None:
                                unrealized = _coerce_float(position.get("unrealizedPNL"))
                            value = float(unrealized) if unrealized is not None else None
                            if value is not None and not math.isfinite(value):
                                value = None
                            entry_unrealized = value
                            price = (
                                _coerce_float(position.get("mark_price"))
                                or _coerce_float(position.get("market_price"))
                                or _coerce_float(position.get("last_price"))
                                or _coerce_float(position.get("close_price"))
                                or _coerce_float(position.get("price"))
                                or _coerce_float(position.get("markPrice"))
                                or _coerce_float(position.get("marketPrice"))
                                or _coerce_float(position.get("lastPrice"))
                                or _coerce_float(position.get("close"))
                            )
                            avg_cost = (
                                _coerce_float(position.get("avg_cost"))
                                or _coerce_float(position.get("avgCost"))
                                or _coerce_float(position.get("average_cost"))
                                or _coerce_float(position.get("averageCost"))
                                or _coerce_float(position.get("avgPrice"))
                                or _coerce_float(position.get("averagePrice"))
                            )
                            multiplier = 1.0
                            sec_type = (
                                position.get("sec_type")
                                or position.get("sectype")
                                or position.get("secType")
                            )
                            sec_flag = str(sec_type).strip().upper() if sec_type is not None else None
                            if sec_flag in {"FUT", "FOP"}:
                                meta = _INDEX_FUTURE_METADATA.get(root_key, {})
                                mult_value = meta.get("multiplier")
                                try:
                                    multiplier = float(mult_value) if mult_value is not None else multiplier
                                except (TypeError, ValueError):
                                    multiplier = multiplier
                                if not mult_value:
                                    scale = (
                                        _coerce_float(position.get("price_scale"))
                                        or _coerce_float(position.get("priceScale"))
                                    )
                                    if scale is not None and scale > 0:
                                        multiplier = 1.0 / float(scale)
                            if price is not None and avg_cost is not None:
                                try:
                                    computed_pnl = (float(price) - float(avg_cost)) * float(pos_value) * float(multiplier)
                                except Exception:
                                    computed_pnl = None
                                if entry_unrealized is None and computed_pnl is not None:
                                    entry_unrealized = computed_pnl
                                    LOGGER.debug(
                                        "Computed fallback unrealized PnL",
                                        extra={
                                            "event": "account.positions.pnl_fallback",
                                            "payload": {
                                                "symbol": normalized_symbol,
                                                "root": root_key,
                                                "price": price,
                                                "avg_cost": avg_cost,
                                                "position": pos_value,
                                                "multiplier": multiplier,
                                                "pnl": entry.unrealized_pnl,
                                            },
                                        },
                                    )
                                elif computed_pnl is not None and entry_unrealized is not None:
                                    try:
                                        current = float(entry_unrealized)
                                    except Exception:
                                        current = None
                                    if current is not None and (current > 0 > computed_pnl or current < 0 < computed_pnl):
                                        entry_unrealized = computed_pnl
                                        LOGGER.warning(
                                            "Corrected unrealized PnL sign from payload",
                                            extra={
                                                "event": "account.positions.pnl_sign_corrected",
                                                "payload": {
                                                    "symbol": normalized_symbol,
                                                    "root": root_key,
                                                    "position": pos_value,
                                                    "price": price,
                                                    "avg_cost": avg_cost,
                                                    "multiplier": multiplier,
                                                    "payload_pnl": current,
                                                    "corrected_pnl": computed_pnl,
                                                },
                                            },
                                        )
                            if entry_unrealized is not None:
                                if entry.unrealized_pnl is None:
                                    entry.unrealized_pnl = float(entry_unrealized)
                                else:
                                    entry.unrealized_pnl = float(entry.unrealized_pnl) + float(entry_unrealized)
                            if avg_cost is not None:
                                try:
                                    entry.avg_entry_price = float(avg_cost)
                                except (TypeError, ValueError):
                                    pass
                            loss_duration = (
                                _coerce_float(position.get("loss_duration"))
                                or _coerce_float(position.get("lossDuration"))
                            )
                            entry.loss_duration = max(
                                float(loss_duration or 0.0),
                                0.0,
                            )
                            loss_started_raw = (
                                position.get("loss_started_at")
                                or position.get("last_negative_at")
                                or position.get("lossStartedAt")
                            )
                            entry.loss_started_at = _parse_timestamp(loss_started_raw)
                            entry.observed_at = now
                            self.position_cache[root_key] = entry
                            for cache_key in list(self.position_cache.keys()):
                                if cache_key.endswith(f":{root_key}"):
                                    self.position_cache[cache_key] = entry
                            await self._sync_entry_to_risk_manager(
                                normalized_symbol=normalized_symbol,
                                root_key=root_key,
                                entry=entry,
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.warning("Position subscriber error: %s", exc)

        return PositionSubscriber(self)

    async def start_position_subscriber(self, *, refresh: bool = True) -> None:
        """Start the position subscriber if available."""
        if self._position_subscriber_starting:
            LOGGER.debug(
                "Position subscriber start already in progress; skipping duplicate call",
                extra={"event": "account.positions.subscriber_starting"},
            )
            return
        self._position_subscriber_starting = True
        try:
            if self.position_subscriber is not None and self._settings is not None:
                # Ensure risk manager exists and risk settings are loaded before subscribing
                if self.risk_manager is None:
                    self.risk_manager = StrategyRiskManager()
                if refresh:
                    try:
                        if self.risk_manager is not None and self.risk_repository is not None:
                            await self.refresh_risk_settings()
                    except Exception:
                        LOGGER.debug(
                            "Failed to refresh risk settings prior to starting position subscriber",
                            exc_info=True,
                        )
            try:
                cfgs = getattr(self.risk_manager, "_configs", {}) if self.risk_manager is not None else {}
                symbol_map = getattr(self, "_strategies_by_symbol", {})
                symbol_count = len(symbol_map or {})
                if symbol_count == 0 and not cfgs:
                    # Defer a retry once mappings/configs are populated to avoid permanent no-op
                    self._position_subscriber_needs_retry = True
                LOGGER.warning(
                    "Risk manager ready for subscriber (configs=%d, mappings=%d)",
                    len(cfgs or {}),
                    symbol_count,
                    extra={
                        "event": "strategy.risk.ready",
                        "payload": {
                            "configs": len(cfgs or {}),
                            "mappings": symbol_count,
                            "needs_retry": self._position_subscriber_needs_retry,
                        },
                    },
                )
                rm = self.risk_manager
                if rm is not None and getattr(rm, "_stop_handler", None) is None:
                    if self.orders_client is not None:
                        try:
                            stop_exit_intent_recorder = None
                            if self.risk_client is not None:
                                async def _record_protective_stop_exit_intent(
                                    payload: Mapping[str, Any]
                                ) -> None:
                                    data = ExitIntentPayload.model_validate(payload)
                                    await self.risk_client.create_exit_intent(data)

                                stop_exit_intent_recorder = _record_protective_stop_exit_intent
                            self.stop_handler = ProtectiveStopHandler(
                                rm,
                                self.orders_client,
                                metadata_provider=self._strategy_metadata_payload,
                                redis_manager=self.redis_manager,
                                exit_intent_recorder=stop_exit_intent_recorder,
                            )
                            rm.set_stop_handler(self.stop_handler)
                        except Exception:
                            LOGGER.debug(
                                "Failed to create protective stop handler during subscriber startup",
                                exc_info=True,
                            )
                    else:
                        LOGGER.warning(
                            "Protective stop handler unavailable; orders client not configured",
                            extra={
                                "event": "strategy.risk.stop_handler_unavailable",
                            },
                        )
            except Exception:
                LOGGER.debug("Failed to log risk readiness metrics", exc_info=True)
            if self.position_subscriber is not None and self._settings is not None:
                settings = self._settings
                channel_name = (
                    getattr(settings, "account_positions_channel", None)
                    or getattr(settings, "redis_positions_channel", None)
                    or "account.positions"
                )
                prefix = getattr(settings, "account_channel_prefix", None) or ""
                channel = f"{prefix}{channel_name}"
                listener_task = getattr(self.position_subscriber, "_listener_task", None)
                last_seen = getattr(self, "_position_subscriber_last_message_at", None)
                if isinstance(listener_task, asyncio.Task) and not listener_task.done():
                    if self._position_subscriber_channel == channel:
                        LOGGER.info(
                            "Position subscriber already running on channel: %s",
                            channel,
                            extra={
                                "event": "account.positions.subscriber_running",
                                "payload": {
                                    "channel": channel,
                                    "started_at": getattr(self, "_position_subscriber_started_at", None),
                                    "last_message_at": last_seen,
                                },
                            },
                        )
                        self._position_subscriber_needs_retry = False
                        return
                    await self.position_subscriber.stop()
                symbol_map = getattr(self, "_strategies_by_symbol", {})
                cfgs = getattr(self.risk_manager, "_configs", {}) if self.risk_manager is not None else {}
                if not symbol_map and not cfgs:
                    # Proceed to start listener even if mappings/configs are empty,
                    # but mark retry to refresh risk settings when available.
                    self._position_subscriber_needs_retry = True
                    LOGGER.warning(
                        "Position subscriber starting without risk mappings/configs (will retry)",
                        extra={
                            "event": "account.positions.subscriber_starting_without_risk",
                            "payload": {
                                "channel": channel,
                                "mappings": len(symbol_map or {}),
                                "configs": len(cfgs or {}),
                                "needs_retry": True,
                            },
                        },
                    )
                self._position_subscriber_channel = channel
                if self._position_subscriber_started_at is None:
                    self._position_subscriber_started_at = datetime.now(timezone.utc)
                await self.position_subscriber.start(channel)
                self._position_subscriber_needs_retry = False
                LOGGER.info(
                    "Position subscriber started on channel: %s",
                    channel,
                    extra={
                        "event": "account.positions.subscriber_started",
                        "payload": {
                            "channel": channel,
                            "started_at": getattr(self, "_position_subscriber_started_at", None),
                            "last_message_at": last_seen,
                            "mapped_symbols": len(symbol_map or {}),
                        },
                    },
                )
                client = self.account_client
                if client is not None:
                    async def _subscribe_account_updates() -> None:
                        settings = self._settings
                        raw_attempts = getattr(settings, "account_subscription_retry_attempts", 3)
                        raw_backoff = getattr(settings, "account_subscription_retry_backoff", 0.5)
                        raw_max_backoff = getattr(
                            settings,
                            "account_subscription_retry_max_backoff",
                            4.0,
                        )
                        try:
                            attempts = max(1, int(raw_attempts))
                        except (TypeError, ValueError):
                            attempts = 3
                        try:
                            backoff = max(0.0, float(raw_backoff))
                        except (TypeError, ValueError):
                            backoff = 0.5
                        try:
                            max_backoff = max(backoff, float(raw_max_backoff))
                        except (TypeError, ValueError):
                            max_backoff = 4.0

                        for attempt in range(attempts):
                            try:
                                status = await client.subscribe()
                            except AccountServiceUnavailable as exc:
                                if attempt >= attempts - 1:
                                    detail = str(exc).strip().lower()
                                    if "not ready" in detail:
                                        LOGGER.info(
                                            "Account service is not ready; skipping account update subscription bootstrap"
                                        )
                                    else:
                                        LOGGER.warning(
                                            "Failed to subscribe to account service updates; positions may be stale",
                                            exc_info=exc,
                                        )
                                    return
                            except AccountServiceResponseError as exc:
                                if exc.status_code < 500 or attempt >= attempts - 1:
                                    LOGGER.warning(
                                        "Failed to subscribe to account service updates; positions may be stale",
                                        exc_info=exc,
                                    )
                                    return
                            except Exception:
                                LOGGER.warning(
                                    "Failed to subscribe to account service updates; positions may be stale",
                                    exc_info=True,
                                )
                                return
                            else:
                                LOGGER.info(
                                    "Account service subscription status: %s (subscriptions=%s)",
                                    getattr(status, "status", "unknown"),
                                    getattr(status, "subscriptions", "unknown"),
                                )
                                return
                            delay = min(max_backoff, backoff * (2**attempt))
                            if delay > 0:
                                await asyncio.sleep(delay)

                    asyncio.create_task(
                        _subscribe_account_updates(),
                        name="strategy-account-subscribe",
                    )
        finally:
            self._position_subscriber_starting = False

    async def stop_position_subscriber(self) -> None:
        """Stop the position subscriber if running."""
        if self.position_subscriber is not None:
            await self.position_subscriber.stop()
            LOGGER.info("Position subscriber stopped")
        client = self.account_client
        if client is not None:
            try:
                await client.unsubscribe()
            except asyncio.CancelledError:
                # Shutdown cancellation can interrupt downstream unsubscribe;
                # avoid propagating and terminating lifespan teardown.
                LOGGER.debug(
                    "Account unsubscribe cancelled during shutdown; skipping",
                    exc_info=True,
                )
            except Exception:
                LOGGER.debug(
                    "Failed to unsubscribe from account service updates",
                    exc_info=True,
                )

    async def _maybe_retry_position_subscriber(self) -> None:
        """Retry starting the position subscriber if a retry has been requested."""
        if not self._position_subscriber_needs_retry:
            return
        if self.position_subscriber is None or self._settings is None:
            return
        listener_task = getattr(self.position_subscriber, "_listener_task", None)
        if isinstance(listener_task, asyncio.Task) and not listener_task.done():
            if self._position_subscriber_channel:
                # Already active on a channel; clear retry marker
                self._position_subscriber_needs_retry = False
                return
        await self.start_position_subscriber(refresh=False)

    async def start_account_snapshot_listener(self) -> None:
        """Start the account snapshot listener if configured."""

        if self._settings is None:
            return

        settings = self._settings
        if self.account_snapshot_listener is None:
            self.account_snapshot_listener = self._create_account_snapshot_listener()
        listener = self.account_snapshot_listener
        if listener is None:
            return
        channel_name = (
            getattr(settings, "redis_account_channel", None)
            or getattr(settings, "account_snapshot_channel", None)
            or "account.snapshots"
        )
        prefix = getattr(settings, "account_channel_prefix", None) or ""
        channel = f"{prefix}{channel_name}"
        await listener.start(channel)
        LOGGER.info("Account snapshot listener started on channel: %s", channel)

    async def stop_account_snapshot_listener(self) -> None:
        """Stop the account snapshot listener if active."""

        listener = self.account_snapshot_listener
        if listener is None:
            return

        await listener.stop()
        LOGGER.info("Account snapshot listener stopped")

    def _ensure_predictive_runner(
        self, settings: "StrategyServiceSettings"
    ) -> None:
        predictive_settings = getattr(settings, "predictive", None)
        if predictive_settings is None:
            return

        provider: Callable[[str, str, int | None], Any] | None = (
            self.predictive_news_provider
            if self.predictive_news_provider is not None
            else None
        )
        if provider is None:
            candidate = self.shared_dependencies.get("news_signal_provider")
            if callable(candidate):
                provider = candidate  # type: ignore[assignment]

        fusion_defaults_cfg = predictive_settings.fusion_defaults
        fusion_defaults = FusionConfig(
            enable_news_features=fusion_defaults_cfg.enable_news_features,
            strategy=fusion_defaults_cfg.strategy,
            news_weight=fusion_defaults_cfg.news_weight,
            confidence_threshold=fusion_defaults_cfg.confidence_threshold,
            news_model_version=fusion_defaults_cfg.news_model_version,
        )

        from src.strategy_service.live_strategy_runner import (
            PredictiveRuntimeConfig,
            PredictiveLiveStrategyRunner,
        )

        runtime_config = PredictiveRuntimeConfig(
            result_channel=predictive_settings.result_channel,
            activation_channel=predictive_settings.activation_channel,
            model_name=predictive_settings.model_name,
            fusion_defaults=fusion_defaults,
        )

        runner = self.predictive_runner
        if runner is None:
            runner = PredictiveLiveStrategyRunner(
                self.manager,
                news_signal_provider=provider,
                config=runtime_config,
            )
            self.predictive_runner = runner
        else:
            runner.update_runtime_config(runtime_config)
            if provider is not None:
                runner.set_news_provider(provider)

        if provider is not None:
            self.predictive_news_provider = provider

        self.shared_dependencies["predictive_model_repository"] = runner.repository
        self.shared_dependencies["predictive_fusion_defaults"] = runner.fusion_defaults
        if provider is not None:
            self.shared_dependencies["news_signal_provider"] = (
                runner.news_signal_provider
            )

    def _ensure_threshold_model_client(
        self, settings: "StrategyServiceSettings | None"
    ) -> None:
        if settings is None:
            return
        endpoint = getattr(settings, "threshold_model_endpoint", None)
        if isinstance(endpoint, str):
            endpoint = endpoint.strip()
        if endpoint:
            timeout = getattr(settings, "threshold_model_timeout_seconds", 0.25)
            auth_token = getattr(settings, "threshold_model_auth_token", None)
            client = ThresholdModelHttpClient(
                endpoint, timeout=timeout, auth_token=auth_token
            )
            self.shared_dependencies["threshold_model_client"] = client
        else:
            self.shared_dependencies.pop("threshold_model_client", None)

    def _resolve_market_data_endpoint_details(
        self,
    ) -> tuple[str | None, Callable[[], Awaitable[str | None]] | None]:
        endpoint = self.shared_dependencies.get("market_data_service_endpoint")
        if endpoint is None:
            endpoint = self.shared_dependencies.get("market_data_endpoint")

        base_url: str | None = None
        resolver: Callable[[], Awaitable[str | None]] | None = None
        if endpoint is not None:
            current_attr = getattr(endpoint, "current", None)
            if callable(current_attr):
                try:
                    current_value = current_attr()
                except TypeError:
                    current_value = None
                if isinstance(current_value, str):
                    candidate = current_value.strip()
                    if candidate:
                        base_url = candidate
            resolve_attr = getattr(endpoint, "resolve", None)
            if callable(resolve_attr):
                resolver = resolve_attr  # type: ignore[assignment]

        return base_url, resolver

    def _ensure_market_data_bootstrapper(
        self, settings: "StrategyServiceSettings | None"
    ) -> None:
        if self.redis_manager is None or not is_unified_mode():
            return

        bootstrapper = self.market_data_bootstrapper
        coordinator = self.subscription_coordinator
        endpoint_base_url, endpoint_resolver = self._resolve_market_data_endpoint_details()

        timeout: Any | None = None
        if settings is not None:
            timeout = getattr(settings, "market_data_rest_timeout", None)

        base_url = endpoint_base_url
        if not base_url:
            return

        if bootstrapper is not None:
            if endpoint_resolver is not None:
                setter = getattr(bootstrapper, "set_base_url_resolver", None)
                if callable(setter):
                    try:
                        setter(endpoint_resolver)
                    except Exception:  # pragma: no cover - defensive bridge
                        LOGGER.debug(
                            "Failed to update market data bootstrapper resolver",
                            exc_info=True,
                        )
            if coordinator is None:
                self.set_market_data_dependencies(bootstrapper=bootstrapper)
            return

        effective_timeout = _resolve_market_data_subscription_timeout(timeout)
        bootstrapper = MarketDataSubscriptionBootstrapper(
            base_url,
            timeout=effective_timeout,
            base_url_resolver=endpoint_resolver,
            retry_policy=_build_market_data_subscription_retry_policy(),
        )
        self.set_market_data_dependencies(bootstrapper=bootstrapper)

    def initialise(self, settings: "StrategyServiceSettings | None" = None) -> None:
        if settings is not None:
            self._settings = settings
        elif self._settings is None:
            from src.strategy_service.config import StrategyServiceSettings

            self._settings = StrategyServiceSettings()

        if settings is not None:
            channel_dependencies: dict[str, Any] = {}
            removal_candidates = [
                "redis_channel_prefix",
                "dom_channel",
                "ticker_channel",
                "bar_channel",
                "dom_throttle_seconds",
            ]
            if settings.market_data_channel_prefix is not None:
                channel_dependencies["redis_channel_prefix"] = (
                    settings.market_data_channel_prefix
                )
            if settings.market_data_dom_channel:
                channel_dependencies["dom_channel"] = settings.market_data_dom_channel
            if settings.market_data_ticker_channel:
                channel_dependencies["ticker_channel"] = (
                    settings.market_data_ticker_channel
                )
            if settings.market_data_bar_channel:
                channel_dependencies["bar_channel"] = settings.market_data_bar_channel
            if settings.market_data_dom_throttle_seconds is not None:
                channel_dependencies["dom_throttle_seconds"] = (
                    settings.market_data_dom_throttle_seconds
                )
            for key in removal_candidates:
                if key not in channel_dependencies and key in self.shared_dependencies:
                    self.shared_dependencies.pop(key)
            if channel_dependencies:
                self.shared_dependencies.update(channel_dependencies)
            throttles: dict[str, float | None] = {}
            if settings.market_data_dom_throttle_seconds is not None:
                throttles["dom"] = settings.market_data_dom_throttle_seconds
            if settings.market_data_ticker_throttle_seconds is not None:
                throttles["ticker"] = settings.market_data_ticker_throttle_seconds
            if settings.market_data_bar_throttle_seconds is not None:
                throttles["bar"] = settings.market_data_bar_throttle_seconds
            if throttles:
                self.market_data_throttles = throttles
            else:
                self.market_data_throttles = {}
        self.shared_dependencies.setdefault("service_monitor", self.monitor)

        active_settings = settings or self._settings
        if active_settings is not None:
            self._ensure_predictive_runner(active_settings)
            self._ensure_threshold_model_client(active_settings)

        self._ensure_market_data_bootstrapper(active_settings)

        if self.market_data_bootstrapper is not None:
            self.shared_dependencies.setdefault(
                "market_data_bootstrapper", self.market_data_bootstrapper
            )

        market_timezone = (
            getattr(active_settings, "market_timezone", None)
            if active_settings is not None
            else None
        )

        session_factory = None
        if self.repository is not None:
            session_factory = self.repository.session_factory
        elif self.risk_repository is not None:
            session_factory = self.risk_repository.session_factory

        # Resolve the client at request time: service discovery can bind it after initialise.
        self.performance_repository = StrategyPerformanceRepository(lambda: self.orders_client)
        if session_factory is not None:
            if self.feedback_repository is None:
                self.feedback_repository = StrategyFeedbackRepository(
                    session_factory,
                    ensure_schema=True,
                )
            if self.feedback_repository is not None:
                self.shared_dependencies.setdefault(
                    "feedback_repository", self.feedback_repository
                )
            if self.runtime_simulation_repository is None:
                self.runtime_simulation_repository = StrategyRuntimeSimulationRepository(
                    session_factory
                )
            self.shared_dependencies.setdefault(
                "runtime_simulation_repository",
                self.runtime_simulation_repository,
            )
            if self.news_trade_execution_repository is not None:
                self.shared_dependencies.setdefault(
                    "news_trade_execution_repository",
                    self.news_trade_execution_repository,
                )
            if self.redis_manager is not None:
                store = RedisMetricsStore(self.redis_manager)
            else:
                store = InMemoryMetricsStore()
            self.performance_service = StrategyPerformanceService(
                store,
                self.performance_repository or _EmptyPerformanceRepository(),
                market_timezone=market_timezone,
                strategy_repository=self.repository,
            )
            self.metrics_scheduler = StrategyMetricsScheduler(self.performance_service)
        else:
            metrics_repository = (
                self.performance_repository
                if self.performance_repository is not None
                else _EmptyPerformanceRepository()
            )
            if self.performance_service is None:
                if self.redis_manager is not None:
                    store = RedisMetricsStore(self.redis_manager)
                else:
                    store = InMemoryMetricsStore()
                self.performance_service = StrategyPerformanceService(
                    store,
                    metrics_repository,
                    market_timezone=market_timezone,
                    strategy_repository=self.repository,
                )
            if self.metrics_scheduler is None:
                self.metrics_scheduler = StrategyMetricsScheduler(self.performance_service)
        if self.runtime_telemetry is None:
            stale_after_seconds = 120.0
            if settings is not None:
                configured = getattr(
                    settings,
                    "market_data_inactivity_threshold_seconds",
                    None,
                )
                try:
                    if configured is not None:
                        stale_after_seconds = float(configured)
                except (TypeError, ValueError):
                    stale_after_seconds = 120.0
            stale_after_seconds = max(10.0, stale_after_seconds)
            self.runtime_telemetry = DomRuntimeTelemetryService(
                stale_after=timedelta(seconds=stale_after_seconds),
                max_logs=5,
            )
        self.shared_dependencies.setdefault("runtime_telemetry", self.runtime_telemetry)
        self._attach_market_data_snapshot_handlers()
        if self.risk_manager is None:
            self.risk_manager = StrategyRiskManager()
        self.shared_dependencies.setdefault("risk_manager", self.risk_manager)
        if self.repository is not None and self.risk_repository is None:
            self.risk_repository = StrategyRiskSettingsRepository(
                self.repository.session_factory
            )
        # Initialize position provider once an account client is available.
        if self.account_client is not None:
            position_provider = self._create_position_provider()
            if position_provider is not None:
                self.shared_dependencies.setdefault("position_provider", position_provider)

        self.shared_dependencies.setdefault(
            "snapshot_position_lookup", self.snapshot_position
        )

        if self.order_executor is None and self.orders_client is not None:
            metadata_provider = self._build_strategy_metadata
            position_provider = self.shared_dependencies.get("position_provider")
            if position_provider is not None and not callable(position_provider):
                position_provider = None
            risk_evaluator = self.shared_dependencies.get("risk_evaluator")
            evaluator_callable = (
                risk_evaluator if callable(risk_evaluator) else None
            )
            exit_intent_recorder = None
            if self.risk_client is not None:
                async def _record_exit_intent(payload: Mapping[str, Any]) -> None:
                    data = ExitIntentPayload.model_validate(payload)
                    await self.risk_client.create_exit_intent(data)

                exit_intent_recorder = _record_exit_intent
                if self.stop_handler is not None:
                    self.stop_handler._exit_intent_recorder = _record_exit_intent
            self.order_executor = StrategyOrderExecutor(
                self.orders_client,
                risk_manager=self.risk_manager,
                risk_evaluator=evaluator_callable,
                metadata_provider=metadata_provider,
                position_provider=position_provider,
                position_snapshot_lookup=self.snapshot_position,
                event_publisher=self.pubsub_channel,
                redis_manager=self.redis_manager,
                feedback_repository=self.feedback_repository,
                news_trade_execution_repository=self.news_trade_execution_repository,
                exit_position_epsilon=getattr(settings, "exit_position_epsilon", 1e-4),
                exit_intent_recorder=exit_intent_recorder,
            )
        if (
            self.stop_handler is None
            and self.risk_manager is not None
            and self.orders_client is not None
        ):
            stop_exit_intent_recorder = None
            if self.risk_client is not None:
                async def _record_protective_stop_exit_intent(
                    payload: Mapping[str, Any]
                ) -> None:
                    data = ExitIntentPayload.model_validate(payload)
                    await self.risk_client.create_exit_intent(data)

                stop_exit_intent_recorder = _record_protective_stop_exit_intent
            self.stop_handler = ProtectiveStopHandler(
                self.risk_manager,
                self.orders_client,
                metadata_provider=self._strategy_metadata_payload,
                redis_manager=self.redis_manager,
                position_provider=position_provider,
                exit_position_epsilon=getattr(settings, "exit_position_epsilon", 1e-4),
                exit_intent_recorder=stop_exit_intent_recorder,
            )
        if self.risk_manager is not None and self.stop_handler is not None:
            self.risk_manager.set_stop_handler(self.stop_handler)
        if self.runner_factory is None:
            guardrails_payload: dict[str, Any] = {
                "dom_guardrails_dom_enabled": True,
                "dom_guardrails_candle_enabled": False,
                "dom_guardrails_entry_enabled": bool(
                    getattr(settings, "dom_guardrails_entry_enabled", False)
                ),
                "dom_guardrails_entry_timezone": str(
                    getattr(
                        settings,
                        "dom_guardrails_entry_timezone",
                        "America/New_York",
                    )
                ),
                "dom_guardrails_entry_windows": list(
                    getattr(
                        settings,
                        "dom_guardrails_entry_allowed_windows",
                        ("07:00-16:00",),
                    )
                ),
                "dom_guardrails_min_entry_vol_ticks": float(
                    getattr(
                        settings,
                        "dom_guardrails_entry_min_vol_ticks",
                        0.8,
                    )
                ),
                "dom_guardrails_max_spread_ticks": float(
                    getattr(
                        settings,
                        "dom_guardrails_entry_max_spread_ticks",
                        2.0,
                    )
                ),
                "dom_guardrails_min_total_depth": float(
                    getattr(
                        settings,
                        "dom_guardrails_entry_min_total_depth",
                        0.0,
                    )
                ),
                "dom_guardrails_manual_enabled": bool(
                    getattr(settings, "dom_guardrails_manual_enabled", True)
                ),
                "dom_guardrails_manual_cooldown_seconds": float(
                    getattr(
                        settings,
                        "dom_guardrails_manual_cooldown_seconds",
                        300.0,
                    )
                ),
                "dom_guardrails_post_exit_cooldown_seconds": float(
                    getattr(
                        settings,
                        "dom_guardrails_post_exit_cooldown_seconds",
                        30.0,
                    )
                ),
                "dom_guardrails_data_quality_enabled": bool(
                    getattr(settings, "dom_guardrails_data_quality_enabled", True)
                ),
                "dom_guardrails_block_on_dq_red": bool(
                    getattr(
                        settings,
                        "dom_guardrails_block_on_data_quality_red",
                        True,
                    )
                ),
                "dom_guardrails_adaptive_sltp_enabled": bool(
                    getattr(settings, "dom_guardrails_adaptive_sltp_enabled", False)
                ),
                "dom_guardrails_adaptive_sltp_k_sl": float(
                    getattr(settings, "dom_guardrails_adaptive_sltp_k_sl", 2.0)
                ),
                "dom_guardrails_adaptive_sltp_min_sl_ticks": float(
                    getattr(settings, "dom_guardrails_adaptive_sltp_min_sl_ticks", 4.0)
                ),
                "dom_guardrails_adaptive_sltp_max_sl_ticks": float(
                    getattr(settings, "dom_guardrails_adaptive_sltp_max_sl_ticks", 40.0)
                ),
                "dom_guardrails_adaptive_rr": float(
                    getattr(settings, "dom_guardrails_adaptive_rr", 2.0)
                ),
                "dom_guardrails_progress_enabled": bool(
                    getattr(settings, "dom_guardrails_progress_enabled", False)
                ),
                "dom_guardrails_progress_min_hold_seconds": float(
                    getattr(settings, "dom_guardrails_progress_min_hold_seconds", 120.0)
                ),
                "dom_guardrails_progress_grace_seconds": float(
                    getattr(settings, "dom_guardrails_progress_grace_seconds", 30.0)
                ),
                "dom_guardrails_progress_min_ticks": float(
                    getattr(settings, "dom_guardrails_progress_min_ticks", 2.0)
                ),
                "dom_guardrails_progress_max_hold_seconds": float(
                    getattr(settings, "dom_guardrails_progress_max_hold_seconds", 300.0)
                ),
                "dom_guardrails_partial_tp_enabled": bool(
                    getattr(settings, "dom_guardrails_partial_tp_enabled", False)
                ),
                "dom_guardrails_partial_tp_levels_r": list(
                    getattr(settings, "dom_guardrails_partial_tp_levels_r", (1.0, 2.0))
                ),
                "dom_guardrails_partial_tp_fractions": list(
                    getattr(settings, "dom_guardrails_partial_tp_fractions", (0.5, 0.5))
                ),
            }
            self.guardrails = StrategyGuardrails(
                StrategyGuardrailsConfig(
                    dom_enabled=bool(
                        guardrails_payload.get(
                            "dom_guardrails_dom_enabled",
                            guardrails_payload.get("dom_guardrails_enabled", True),
                        )
                    ),
                    candle_enabled=bool(guardrails_payload.get("dom_guardrails_candle_enabled", False)),
                    entry_enabled=bool(
                        guardrails_payload.get("dom_guardrails_entry_enabled", False)
                    ),
                    entry_timezone=str(
                        guardrails_payload.get(
                            "dom_guardrails_entry_timezone",
                            "America/New_York",
                        )
                    ),
                    allowed_windows=tuple(
                        guardrails_payload.get(
                            "dom_guardrails_entry_windows",
                            ["07:00-16:00"],
                        )
                    ),
                    min_entry_vol_ticks=float(
                        guardrails_payload.get("dom_guardrails_min_entry_vol_ticks", 0.8)
                    ),
                    max_spread_ticks=float(
                        guardrails_payload.get("dom_guardrails_max_spread_ticks", 2.0)
                    ),
                    min_total_depth=float(
                        guardrails_payload.get("dom_guardrails_min_total_depth", 0.0)
                    ),
                    manual_enabled=bool(
                        guardrails_payload.get("dom_guardrails_manual_enabled", True)
                    ),
                    manual_cooldown_seconds=float(
                        guardrails_payload.get("dom_guardrails_manual_cooldown_seconds", 300.0)
                    ),
                    post_exit_cooldown_seconds=float(
                        guardrails_payload.get(
                            "dom_guardrails_post_exit_cooldown_seconds", 30.0
                        )
                    ),
                    data_quality_enabled=bool(
                        guardrails_payload.get("dom_guardrails_data_quality_enabled", True)
                    ),
                    block_on_data_quality_red=bool(
                        guardrails_payload.get("dom_guardrails_block_on_dq_red", True)
                    ),
                    adaptive_sltp_enabled=bool(
                        guardrails_payload.get("dom_guardrails_adaptive_sltp_enabled", False)
                    ),
                    adaptive_sltp_k_sl=float(
                        guardrails_payload.get("dom_guardrails_adaptive_sltp_k_sl", 2.0)
                    ),
                    adaptive_sltp_min_sl_ticks=float(
                        guardrails_payload.get("dom_guardrails_adaptive_sltp_min_sl_ticks", 4.0)
                    ),
                    adaptive_sltp_max_sl_ticks=float(
                        guardrails_payload.get("dom_guardrails_adaptive_sltp_max_sl_ticks", 40.0)
                    ),
                    adaptive_rr=float(
                        guardrails_payload.get("dom_guardrails_adaptive_rr", 2.0)
                    ),
                    progress_enabled=bool(
                        guardrails_payload.get("dom_guardrails_progress_enabled", False)
                    ),
                    progress_min_hold_seconds=float(
                        guardrails_payload.get("dom_guardrails_progress_min_hold_seconds", 120.0)
                    ),
                    progress_grace_seconds=float(
                        guardrails_payload.get("dom_guardrails_progress_grace_seconds", 30.0)
                    ),
                    progress_min_ticks=float(
                        guardrails_payload.get("dom_guardrails_progress_min_ticks", 2.0)
                    ),
                    progress_max_hold_seconds=float(
                        guardrails_payload.get("dom_guardrails_progress_max_hold_seconds", 300.0)
                    ),
                    partial_tp_enabled=bool(
                        guardrails_payload.get("dom_guardrails_partial_tp_enabled", False)
                    ),
                    partial_tp_levels_r=tuple(
                        guardrails_payload.get("dom_guardrails_partial_tp_levels_r", [1.0, 2.0])
                    ),
                    partial_tp_fractions=tuple(
                        guardrails_payload.get(
                            "dom_guardrails_partial_tp_fractions", [0.5, 0.5]
                        )
                    ),
                )
            )
            async def _composite_handler(strategy, orders):
                if self.order_executor is not None:
                    await self.order_executor.handle_orders(strategy, list(orders))
                await self._default_order_handler(strategy, list(orders))
            self.runner_factory = lambda manager: StrategyRunner(
                manager,
                order_handler=_composite_handler,
                guardrails=self.guardrails,
            )
        self.ensure_data_layer_manager(settings)
        self._ensure_account_observers()

        self.refresh_templates()
        self._ensure_dom_service()
        # Ensure event dispatcher is available before strategies synchronize/start
        try:
            self.create_runner()
        except Exception:  # pragma: no cover - defensive guard
            LOGGER.debug("Runner creation failed during initialise", exc_info=True)
        if self.shared_dependencies:
            self.manager.set_shared_dependencies(**self.shared_dependencies)

    def create_runner(self) -> StrategyRunner:
        if self.runner_factory is None:
            self.initialise(self._settings)
            assert self.runner_factory is not None
        runner = self.runner_factory(self.manager)
        self._ensure_market_data_event_loop()
        if self._market_data_event_loop is not None:
            self.shared_dependencies.setdefault(
                "background_event_loop", self._market_data_event_loop
            )
        self.shared_dependencies["event_dispatcher"] = runner.dispatch_market_event
        self.manager.set_shared_dependencies(**self.shared_dependencies)
        if (
            self.subscription_coordinator is not None
            and not self._market_data_handlers_attached
        ):
            self.attach_market_data_handlers(runner)
        if self.metrics_scheduler is not None and not self._metrics_handlers_attached:
            self.attach_metrics_scheduler_handlers(runner)
        if not self._runtime_snapshot_handlers_attached:
            self.attach_runtime_snapshot_handlers(runner)
        return runner

    def _normalise_identifier(self, name: str) -> str | None:
        if not name:
            return None
        alias = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
        alias = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", alias)
        alias = re.sub(r"([a-zA-Z])([0-9])", r"\1_\2", alias)
        alias = re.sub(r"([0-9])([a-zA-Z])", r"\1_\2", alias)
        alias = re.sub(r"__+", "_", alias)
        cleaned = alias.lower().strip("_")
        return cleaned or None

    def _resolve_template_alias(self, template: type[BaseStrategy]) -> str | None:
        name = getattr(template, "__name__", "")
        return self._normalise_identifier(name)

    def _resolve_module_identifier(self, template: type[BaseStrategy]) -> str | None:
        try:
            file_path = Path(inspect.getfile(template))
        except (TypeError, OSError):
            return None
        return self._normalise_identifier(file_path.stem)

    def _build_strategy_metadata(self, strategy: BaseStrategy) -> Mapping[str, Any]:
        metadata: dict[str, Any] = {}
        identifier = getattr(strategy, "identifier", None)
        if identifier is not None:
            metadata["strategy_id"] = identifier
        else:
            slug = getattr(strategy, "name", None)
            if slug:
                metadata["strategy_id"] = slug
        runtime_config = getattr(strategy, "runtime_config", None)
        runtime_name = getattr(runtime_config, "name", None) if runtime_config else None

        def _normalise(value: Any) -> str | None:
            if isinstance(value, str):
                text = value.strip()
                return text or None
            if value is None:
                return None
            text = str(value).strip()
            return text or None

        display_name = _normalise(runtime_name)
        if display_name is None:
            display_name = _normalise(getattr(strategy, "description", None))
        if display_name is None:
            display_name = _normalise(getattr(strategy, "name", None))

        if display_name is not None:
            metadata["strategy_name"] = display_name

        description = _normalise(getattr(strategy, "description", None))
        if description is not None and description != display_name:
            metadata["strategy_description"] = description
        config = self.get_strategy_config(identifier or getattr(strategy, "name", ""))
        parameters = dict(config.parameters or {}) if config is not None else {}
        for target, keys in {
            "workflow_id": ("workflow_id", "workflowId"),
            "spec_hash": ("spec_hash", "specHash"),
        }.items():
            for key in keys:
                value = parameters.get(key)
                if value is None:
                    continue
                normalised = _normalise(value)
                if normalised is not None:
                    metadata[target] = normalised
                break
        return metadata

    def set_market_data_dependencies(
        self,
        *,
        pubsub: Any | None = None,
        candle_history_loader: Callable[[str, str, int], Any] | None = None,
        bootstrapper: MarketDataSubscriptionBootstrapper | None = None,
    ) -> None:
        updates: dict[str, Any] = {}
        if pubsub is not None:
            updates["pubsub"] = pubsub
            self.pubsub_channel = pubsub
        if candle_history_loader is not None:
            updates["candle_history_loader"] = candle_history_loader
        if bootstrapper is not None:
            updates["market_data_bootstrapper"] = bootstrapper
            self.market_data_bootstrapper = bootstrapper
            if self.subscription_coordinator is None:
                self.subscription_coordinator = StrategyMarketDataCoordinator(
                    bootstrapper,
                    owner_id=_MARKET_DATA_OWNER_ID,
                    throttles=self.market_data_throttles,
                    metrics=self.subscription_metrics,
                    on_state_change=self._publish_market_data_snapshot,
                )
        if self.subscription_coordinator is not None:
            coordinator = self.subscription_coordinator
            coordinator.set_throttles(self.market_data_throttles)
            coordinator.set_subscription_status_callback(
                lambda strategy_id, symbol, timeframe, subscribed_at, refreshed_at: (
                    self.runtime_telemetry.record_subscription_status(
                        strategy_id,
                        symbol=symbol,
                        interval=timeframe,
                        subscribed_at=subscribed_at,
                        refreshed_at=refreshed_at,
                    )
                    if self.runtime_telemetry is not None
                    else None
                )
            )
            coordinator.set_data_issue_callback(
                lambda strategy_id, symbol, timeframe, message, code, timestamp, details: (
                    self.runtime_telemetry.record_data_status_issue(
                        strategy_id,
                        symbol=symbol,
                        interval=timeframe,
                        message=message,
                        code=code,
                        timestamp=timestamp,
                        data_label="bar" if timeframe else None,
                        details=details,
                    )
                    if self.runtime_telemetry is not None
                    else None
                )
            )
            bootstrap = bootstrapper if bootstrapper is not None else self.market_data_bootstrapper
            client = None
            if bootstrap is not None:
                potential = getattr(bootstrap, "_client", None)
                if isinstance(potential, MarketDataServiceClient):
                    client = potential
            interval = None
            settings = self._settings
            if settings is not None:
                interval = getattr(settings, "market_data_subscription_reconcile_seconds", None)
            coordinator.configure_reconciliation(client=client, interval=interval)
            updates["market_data_subscription_health"] = coordinator.health_facade
        else:
            self.shared_dependencies.pop("market_data_subscription_health", None)
        self._attach_market_data_snapshot_handlers()
        if not updates:
            return
        self.shared_dependencies.update(updates)
        self.ensure_data_layer_manager(self._settings)
        self._ensure_dom_service()
        self.manager.set_shared_dependencies(**self.shared_dependencies)

    def ensure_data_layer_manager(
        self, settings: "StrategyServiceSettings | None" = None
    ) -> None:
        """Ensure the unified data-layer manager is initialised when required."""

        if settings is None:
            settings = self._settings
        if not is_unified_mode():
            self.shared_dependencies.pop("data_layer_manager", None)
            self.data_layer_manager = None
            reset_data_source_manager()
            return

        redis_manager = self.redis_manager
        if redis_manager is None:
            self.shared_dependencies.pop("data_layer_manager", None)
            reset_data_source_manager()
            return

        pubsub = self.pubsub_channel
        if pubsub is None:
            pubsub = PubSubChannel(
                redis_manager,
                restart_on_reconnect_failure=True,
                **self._pubsub_kwargs(),
            )
            self.pubsub_channel = pubsub

        base_url: str | None = None
        timeout: Any | None = None
        resolver: Callable[[], Awaitable[str | None]] | None = None
        if settings is not None:
            base_url = getattr(settings, "market_data_rest_base_url", None)
            timeout = getattr(settings, "market_data_rest_timeout", None)

        bootstrap_client = None
        if self.market_data_bootstrapper is not None:
            bootstrap_client = getattr(self.market_data_bootstrapper, "_client", None)
        if isinstance(bootstrap_client, MarketDataServiceClient):
            if not base_url:
                base_url = getattr(bootstrap_client, "_base_url", None)
            resolver = getattr(bootstrap_client, "_base_url_resolver", resolver)
            if timeout is None:
                timeout = getattr(bootstrap_client, "_timeout", None)

        base_url_text = base_url.strip() if isinstance(base_url, str) else None
        timeout_value = timeout if timeout is not None else 20.0
        manager = self.data_layer_manager

        if manager is None:
            if not base_url_text and resolver is None:
                self.shared_dependencies.pop("data_layer_manager", None)
                reset_data_source_manager()
                return
            client = MarketDataServiceClient(base_url_text or "", timeout=timeout_value)
            if resolver is not None:
                client.set_base_url_resolver(resolver)
            manager = RedisDataLayerManager(
                redis_manager,
                market_data_client=client,
                pubsub=pubsub,
            )
            self.data_layer_manager = manager
        else:
            if resolver is not None:
                setter = getattr(manager, "set_base_url_resolver", None)
                if callable(setter):
                    try:
                        setter(resolver)
                    except Exception:  # pragma: no cover - defensive bridge
                        LOGGER.debug(
                            "Failed to update data layer base URL resolver", exc_info=True
                        )

        self.shared_dependencies["data_layer_manager"] = manager
        set_data_source_manager(manager)
        self._ensure_account_observers()

    async def load_persisted_strategies(self) -> list[str]:
        """Load strategy configurations from the repository and register them."""

        if self.repository is None:
            return []

        loaded: list[str] = []
        records = await self.repository.list()
        for record in records:
            config = record.to_config()
            try:
                strategy = self.registry.create_instance(config)
            except StrategyError as exc:
                LOGGER.warning(
                    "Skipping invalid persisted strategy %s: %s",
                    config.id,
                    exc,
                    extra={
                        "event": "strategy.persisted.invalid",
                        "strategy.id": str(config.id),
                        "strategy.error_type": type(exc).__name__,
                    },
                )
                continue
            try:
                self.manager.register(strategy, auto_start=False)
            except StrategyRegistrationError:
                continue
            self._strategy_configs[strategy.name] = config
            self._index_strategy_config(config)
            self._record_strategy_identity(strategy.name, config.id)
            loaded.append(strategy.name)
        await self.refresh_risk_settings()
        return loaded

    async def seed_public_strategy_templates(
        self,
        *,
        broker_manifest: Mapping[str, Any],
    ) -> list[str]:
        """Persist public package strategy templates that are available locally."""

        if self.repository is None:
            return []
        existing_records = await self.repository.list()
        existing_types = {
            str(record.strategy_type or "").strip()
            for record in existing_records
            if str(record.strategy_type or "").strip()
        }
        created: list[str] = []
        registered_templates = getattr(self.registry, "_templates", {}) or {}
        for raw_identifier, template_cls in registered_templates.items():
            identifier = str(raw_identifier or "").strip()
            if not identifier or identifier in existing_types:
                continue
            if not inspect.isclass(template_cls):
                continue
            config = _build_public_template_seed_config(identifier, template_cls)
            if config is None:
                continue
            try:
                instance = template_cls(name=identifier)
                config = _adapt_public_template_seed_config(
                    config,
                    instance=instance,
                    broker_manifest=broker_manifest,
                )
            except Exception:
                LOGGER.exception(
                    "Failed to adapt public strategy template '%s' to the active broker",
                    identifier,
                    extra={
                        "event": "strategy.public_template.adapter_adaptation_failed",
                        "strategy_type": identifier,
                    },
                )
                continue
            try:
                record = await self.repository.save(config)
            except Exception:
                LOGGER.exception(
                    "Failed to seed public strategy template '%s'",
                    identifier,
                    extra={
                        "event": "strategy.public_template.seed_failed",
                        "strategy_type": identifier,
                    },
                )
                continue
            existing_types.add(identifier)
            created.append(identifier)
            LOGGER.info(
                "Seeded public strategy template '%s' as disabled legacy strategy",
                identifier,
                extra={
                    "event": "strategy.public_template.seeded",
                    "strategy_type": identifier,
                    "strategy_id": record.id,
                },
            )
        return created

    async def refresh_risk_settings(self) -> None:
        if self.risk_repository is None or self.risk_manager is None:
            return
        active_identifiers: set[StrategyIdentifier] = set()
        all_identifiers: set[StrategyIdentifier] = set()
        schedule_by_id: dict[StrategyIdentifier, StrategySchedule] = {}
        try:
            strategies: Iterable[BaseStrategy] = self.manager.iter_strategies()
        except Exception:  # pragma: no cover - defensive attribute access
            strategies = ()

        for strategy in strategies:
            try:
                identifier = self._resolve_strategy_risk_identifier(strategy)
            except Exception:  # pragma: no cover - defensive resolution
                LOGGER.debug(
                    "Failed to resolve risk identifier for strategy %s during refresh",
                    getattr(strategy, "name", strategy),
                    exc_info=True,
                )
                continue
            normalised = normalize_strategy_identifier(identifier)
            if normalised is None:
                fallback = normalize_strategy_identifier(getattr(strategy, "name", None))
                normalised = fallback if fallback is not None else str(identifier)
            all_identifiers.add(normalised)
            if getattr(strategy, "active", False):
                active_identifiers.add(normalised)
            runtime_config = getattr(strategy, "runtime_config", None)
            schedule = getattr(runtime_config, "schedule", None) if runtime_config else None
            if isinstance(schedule, StrategySchedule):
                schedule_by_id[normalised] = schedule
        try:
            records = await self.risk_repository.list()
        except Exception:
            LOGGER.exception("Failed to refresh risk settings from repository")
            return
        configs: list[StrategyRiskConfig] = []
        configured_ids: set[StrategyIdentifier] = set()
        for record in records:
            if record is None:
                continue
            cfg = _record_to_risk_config(record)
            cfg_identifier = normalize_strategy_identifier(cfg.strategy_id) or cfg.strategy_id
            schedule = schedule_by_id.get(cfg_identifier)
            if schedule is not None:
                cfg.schedule = schedule
            configs.append(cfg)
            configured_ids.add(normalize_strategy_identifier(cfg.strategy_id) or cfg.strategy_id)
        default_configs: list[StrategyRiskConfig] = []
        # 为所有已注册策略生成默认配置（避免初始化窗口期遗漏）
        for identifier in all_identifiers:
            schedule = schedule_by_id.get(identifier)
            if identifier not in configured_ids:
                default_configs.append(
                    StrategyRiskConfig(
                        strategy_id=str(identifier),
                        max_position=None,
                        max_trade_quantity=None,
                        # Asset-level unrealized loss / loss-duration exit handling
                        # belongs to Risk Service Exit Engine, not strategy-local risk.
                        max_unrealized_loss=None,
                        allow_add_ons=True,
                        stop_timeout=None,
                        stop_reason="strategy_risk_timeout",
                        schedule=schedule,
                    )
                )
        risk_manager = self.risk_manager
        risk_manager.configure_strategies(configs + default_configs)
        for config in configs:
            identifier = normalize_strategy_identifier(config.strategy_id)
            target_identifier: StrategyIdentifier = (
                identifier if identifier is not None else config.strategy_id
            )
            if target_identifier not in active_identifiers:
                try:
                    await risk_manager.suspend_strategy(target_identifier)
                except Exception:  # pragma: no cover - defensive logging
                    LOGGER.exception(
                        "Failed to suspend risk supervision for inactive strategy %s",
                        target_identifier,
                    )
        self._refresh_risk_symbol_index()
        # Mark subscriber for retry to pick up any new symbol mappings
        self._position_subscriber_needs_retry = True
        try:
            await self._maybe_retry_position_subscriber()
        except Exception:
            LOGGER.debug(
                "Deferred position subscriber retry after risk refresh",
                exc_info=True,
            )

    def get_strategy_config(
        self, strategy_id: StrategyIdentifier | str
    ) -> StrategyConfigModel | None:
        key = str(strategy_id)
        config = self._strategy_configs.get(key)
        if config is not None:
            return config

        normalised = normalize_strategy_identifier(strategy_id)
        if normalised is None:
            return None

        return self._strategy_configs_by_id.get(normalised)

    def get_strategy_db_id(self, strategy_id: str) -> StrategyIdentifier | None:
        return self._strategy_db_ids.get(strategy_id)

    def _resolve_strategy_risk_identifier(
        self, strategy: BaseStrategy
    ) -> StrategyIdentifier:
        identifier = normalize_strategy_identifier(getattr(strategy, "identifier", None))
        if identifier is not None:
            return identifier
        db_identifier = self.get_strategy_db_id(strategy.name)
        if db_identifier is not None:
            return db_identifier
        return strategy.name

    def record_strategy_identity(
        self,
        slug: str,
        db_identifier: StrategyIdentifier | None,
        *,
        config: StrategyConfigModel | None = None,
    ) -> None:
        """Expose strategy identity synchronisation for runtime updates."""

        if config is not None:
            self._strategy_configs[slug] = config
            self._index_strategy_config(config)
            self._refresh_risk_symbol_index()
        self._record_strategy_identity(slug, db_identifier)

    def _record_strategy_identity(
        self, slug: str, identifier: StrategyIdentifier | None
    ) -> None:
        if not slug:
            return
        normalised = normalize_strategy_identifier(identifier)
        if normalised is None:
            self._strategy_db_ids.pop(slug, None)
            return
        self._strategy_db_ids[slug] = normalised
        try:
            strategy = self.manager.get(slug)
        except StrategyRegistrationError:
            strategy = None
        if strategy is not None:
            strategy.identifier = normalised

    def _strategy_metadata_payload(self, strategy_id: str) -> Mapping[str, str]:
        metadata: dict[str, str] = {}
        config = self.get_strategy_config(strategy_id)
        if config is not None:
            title = (config.title or "").strip()
            display_name = title or (config.description.strip() if config.description else "")
            if display_name:
                metadata["strategy_name"] = display_name
            if config.description:
                description = config.description.strip()
                if description and description != display_name:
                    metadata["strategy_description"] = description
            if config.strategy_origin:
                metadata["strategy_origin"] = config.strategy_origin
            if config.data_source:
                metadata["data_source"] = config.data_source
            parameters = dict(config.parameters or {})
            direct_keys = (
                "sec_type",
                "sectype",
                "secType",
                "exchange",
                "trading_class",
                "tradingClass",
                "local_symbol",
                "localSymbol",
                "multiplier",
                "lastTradeDateOrContractMonth",
                "contractMonth",
                "expiry",
                "expiry_offset",
                "front_month_offset",
            )
            for key in direct_keys:
                value = parameters.get(key)
                if value is None:
                    continue
                metadata[str(key)] = str(value)
            metadata_sections: list[Mapping[str, Any]] = []
            raw_market_data = parameters.get("market_data")
            if isinstance(raw_market_data, Mapping):
                md_metadata = raw_market_data.get("metadata")
                if isinstance(md_metadata, Mapping):
                    metadata_sections.append(md_metadata)
            explicit_metadata = parameters.get("market_data_metadata")
            if isinstance(explicit_metadata, Mapping):
                metadata_sections.append(explicit_metadata)
            for section in metadata_sections:
                for key, value in section.items():
                    if value is None:
                        continue
                    metadata[str(key)] = str(value)
        return metadata

    def derive_subscription_targets(
        self, strategy: BaseStrategy
    ) -> tuple[StrategySubscriptionDemand, ...]:
        config = self.get_strategy_config(strategy.name)
        params = dict(config.parameters or {}) if config is not None else {}

        def _resolve_symbol(primary: bool) -> str | None:
            symbol_value: Any | None = None
            if primary:
                symbol_value = getattr(strategy, "symbol", None)
                if not symbol_value and hasattr(strategy, "primary_symbol"):
                    symbol_value = getattr(strategy, "primary_symbol")
                if not symbol_value:
                    runtime_cfg = getattr(strategy, "runtime_config", None)
                    if runtime_cfg is not None:
                        rc_symbol = getattr(runtime_cfg, "primary_symbol", None)
                        if rc_symbol:
                            symbol_value = rc_symbol
                if not symbol_value and config and config.primary_symbol:
                    symbol_value = config.primary_symbol
            else:
                symbol_value = getattr(strategy, "symbol2", None) or getattr(
                    strategy, "secondary_symbol", None
                )
                if not symbol_value:
                    runtime_cfg = getattr(strategy, "runtime_config", None)
                    if runtime_cfg is not None:
                        rc_symbol = getattr(runtime_cfg, "secondary_symbol", None)
                        if rc_symbol:
                            symbol_value = rc_symbol
                if not symbol_value and config and config.secondary_symbol:
                    symbol_value = config.secondary_symbol
                if not symbol_value:
                    symbol_value = params.get("secondary_symbol") or params.get("symbol2")
            if symbol_value is not None and not isinstance(symbol_value, str):
                symbol_value = str(symbol_value)
            return _normalise_symbol(symbol_value if isinstance(symbol_value, str) else None)

        def _append_timeframe_candidates(
            target: list[str],
            value: Any,
        ) -> None:
            if value is None:
                return
            candidates: list[Any]
            if isinstance(value, str):
                candidates = [value]
            else:
                try:
                    candidates = list(value)
                except TypeError:
                    candidates = [value]
            for candidate in candidates:
                if candidate is None:
                    continue
                resolved = _normalise_timeframe(candidate)
                if resolved and resolved not in target:
                    target.append(resolved)

        def _resolve_timeframes(
            *,
            resolver_attr: str | None = None,
            attr_keys: Sequence[str],
            param_keys: Sequence[str],
        ) -> list[str]:
            candidates: list[str] = []
            if resolver_attr:
                resolver = getattr(strategy, resolver_attr, None)
                if callable(resolver):
                    try:
                        resolved_value = resolver()
                    except Exception:
                        resolved_value = None
                    _append_timeframe_candidates(candidates, resolved_value)
            if not candidates:
                for attr in attr_keys:
                    _append_timeframe_candidates(candidates, getattr(strategy, attr, None))
            if not candidates and params:
                for key in param_keys:
                    _append_timeframe_candidates(candidates, params.get(key))
            return candidates

        symbol = _resolve_symbol(primary=True)
        if not symbol:
            return tuple()

        timeframes = _resolve_timeframes(
            resolver_attr="_resolve_subscription_intervals",
            attr_keys=("bar_timeframe", "timeframe", "interval", "intervals"),
            param_keys=("bar_timeframe", "timeframe", "interval", "intervals"),
        )
        streams = _resolve_strategy_streams(strategy)
        market_streams = frozenset(
            stream for stream in streams if stream in {"bar", "dom", "latest_price"}
        )
        if not market_streams:
            return tuple()

        targets: list[StrategySubscriptionDemand] = []
        non_bar_streams = frozenset(
            stream for stream in market_streams if stream != "bar"
        )
        if non_bar_streams:
            primary_channels = _resolve_strategy_channels(
                strategy,
                None,
                non_bar_streams,
                symbol,
            )
            primary_non_bar = _normalise_subscription_demand(
                StrategySubscriptionDemand(
                    symbol=symbol,
                    timeframe=None,
                    streams=non_bar_streams,
                    channels=primary_channels,
                )
            )
            if primary_non_bar is not None and primary_non_bar.is_active():
                targets.append(primary_non_bar)

        primary_bar_targets: list[StrategySubscriptionDemand] = []
        if "bar" in market_streams:
            for timeframe in timeframes:
                primary_channels = _resolve_strategy_channels(
                    strategy,
                    timeframe,
                    frozenset({"bar"}),
                    symbol,
                )
                primary_demand = _normalise_subscription_demand(
                    StrategySubscriptionDemand(
                        symbol=symbol,
                        timeframe=timeframe,
                        streams=frozenset({"bar"}),
                        channels=primary_channels,
                    )
                )
                if primary_demand is not None and primary_demand.is_active():
                    primary_bar_targets.append(primary_demand)
            targets.extend(primary_bar_targets)

        secondary_symbol = _resolve_symbol(primary=False)
        if secondary_symbol and "bar" in market_streams:
            secondary_timeframes = _resolve_timeframes(
                attr_keys=("bar_timeframe2", "timeframe2", "interval2", "intervals2"),
                param_keys=("bar_timeframe2", "timeframe2", "interval2", "intervals2"),
            )
            if not secondary_timeframes:
                secondary_timeframes = list(timeframes)
            primary_keys = {
                (item.symbol or "", item.timeframe) for item in primary_bar_targets
            }
            for secondary_timeframe in secondary_timeframes:
                secondary_streams = frozenset({"bar"})
                secondary_channels = _resolve_strategy_channels(
                    strategy,
                    secondary_timeframe,
                    secondary_streams,
                    secondary_symbol,
                )
                secondary_normalised = _normalise_subscription_demand(
                    StrategySubscriptionDemand(
                        symbol=secondary_symbol,
                        timeframe=secondary_timeframe,
                        streams=secondary_streams,
                        channels=secondary_channels,
                    )
                )
                if secondary_normalised is None or not secondary_normalised.is_active():
                    continue
                secondary_key = (
                    secondary_normalised.symbol or "",
                    secondary_normalised.timeframe,
                )
                if secondary_key not in primary_keys:
                    targets.append(secondary_normalised)

        return tuple(targets)

    def derive_subscription_target(
        self, strategy: BaseStrategy
    ) -> StrategySubscriptionDemand:
        targets = self.derive_subscription_targets(strategy)
        if targets:
            for target in targets:
                if "bar" in target.streams:
                    return target
            return targets[0]
        return StrategySubscriptionDemand(
            symbol=None, timeframe=None, streams=frozenset(), channels=MappingProxyType({})
        )

    def record_dom_refresh_attempt(self, strategy_id: str, timestamp: float) -> None:
        self._dom_refresh_attempts[strategy_id] = timestamp

    def last_dom_refresh_attempt(self, strategy_id: str) -> float | None:
        return self._dom_refresh_attempts.get(strategy_id)

    async def refresh_dom_stream(
        self,
        strategy: BaseStrategy,
        *,
        reason: str | None = None,
        lock_timeout: float | None = None,
    ) -> bool:
        dom_service = self.dom_service
        coordinator = self.subscription_coordinator
        demands = self.derive_subscription_targets(strategy)
        dom_demands = [demand for demand in demands if "dom" in demand.streams]
        if not dom_demands:
            return False
        metadata = dict(self._strategy_metadata_payload(strategy.name))
        metadata.setdefault("strategy", strategy.name)
        if reason:
            metadata["refresh_reason"] = reason

        telemetry_logger = getattr(strategy, "_telemetry_log", None)
        telemetry_service = getattr(strategy, "runtime_telemetry", None) or self.runtime_telemetry

        overall_success = True

        for demand in dom_demands:
            symbol = demand.symbol
            timeframe = demand.timeframe

            def _emit_telemetry(
                message: str,
                *,
                level: str = "INFO",
                tone: str = "neutral",
                cause_code: str | None = None,
                cause_category: str | None = None,
                extra: Mapping[str, Any] | None = None,
            ) -> None:
                details: dict[str, Any] = {
                    "strategy": strategy.name,
                }
                if symbol:
                    details["symbol"] = symbol
                if timeframe:
                    details["timeframe"] = timeframe
                if reason:
                    details["refresh_reason"] = reason
                if extra:
                    for key, value in extra.items():
                        if value is not None:
                            details[str(key)] = value
                if cause_code:
                    details["cause_code"] = cause_code
                if cause_category:
                    details["cause_category"] = cause_category
                payload = details or None
                try:
                    if callable(telemetry_logger):
                        telemetry_logger(
                            message,
                            level=level,
                            tone=tone,
                            deduplicate=False,
                            details=payload,
                        )
                    elif telemetry_service is not None:
                        identifier = getattr(strategy, "identifier", None) or strategy.name
                        telemetry_service.log_event(
                            identifier,
                            message,
                            level=level,
                            tone=tone,
                            details=payload,
                        )
                except KeyError:
                    # Telemetry session might not be initialized yet (e.g. during startup)
                    LOGGER.debug(
                        "Telemetry session not found for strategy %s; skipping telemetry emit",
                        strategy.name,
                    )
                except Exception:  # pragma: no cover - defensive
                    LOGGER.exception(
                        "Failed to emit DOM refresh telemetry for strategy %s", strategy.name
                    )

            symbol_display = symbol or "unknown"
            if not symbol:
                overall_success = False
                continue

            if coordinator is None:
                LOGGER.warning(
                    "Skipping DOM refresh for strategy %s (%s); market data helper unavailable",
                    strategy.name,
                    symbol_display,
                )
                _emit_telemetry(
                    "Market data helper unavailable for DOM refresh",
                    level="WARN",
                    tone="warning",
                    cause_code="market_data/helper_unavailable",
                    cause_category="market_data",
                )
                overall_success = False
                continue

            coordinator_outcome: StrategyMarketDataCoordinator.EnsureOutcome | None = None
            try:
                coordinator_outcome = await coordinator.ensure(
                    strategy.name,
                    demand,
                    metadata=metadata,
                    lock_timeout=lock_timeout,
                )
            except Exception as exc:
                LOGGER.exception(
                    "Failed to ensure market data subscription for %s (%s)",
                    strategy.name,
                    symbol,
                )
                coordinator_outcome = StrategyMarketDataCoordinator.EnsureOutcome(
                    success=False,
                    cause_code="market_data/unexpected_error",
                    message=str(exc),
                )
            if coordinator_outcome is not None and not coordinator_outcome.success:
                overall_success = False
                cause_code = coordinator_outcome.cause_code or "market_data/error"
                level = "ERROR" if cause_code.endswith("unexpected_error") else "WARN"
                tone = "negative" if level == "ERROR" else "warning"
                _emit_telemetry(
                    "Market data coordinator failed to ensure DOM stream",
                    level=level,
                    tone=tone,
                    cause_code=cause_code,
                    cause_category="market_data",
                    extra={
                        "failure_reason": coordinator_outcome.message,
                    },
                )
            dom_refresh_success = True
            if dom_service is None:
                dom_refresh_success = False
                _emit_telemetry(
                    "DOM service unavailable for refresh",
                    level="ERROR",
                    tone="negative",
                    cause_code="strategy/dom_service_unavailable",
                    cause_category="strategy",
                )
            else:
                bootstrapper = getattr(dom_service, "_bootstrapper", None)
                if bootstrapper is None:
                    LOGGER.warning(
                        "Skipping DOM refresh for strategy %s (%s); DOM bootstrapper unavailable",
                        strategy.name,
                        symbol_display,
                    )
                    _emit_telemetry(
                        "DOM service bootstrapper unavailable for refresh",
                        level="WARN",
                        tone="warning",
                        cause_code="dom/bootstrapper_unavailable",
                        cause_category="dom_service",
                    )
                    overall_success = False
                    continue
                try:
                    refresh = getattr(dom_service, "refresh_symbol", None)
                    if callable(refresh):
                        sig = inspect.signature(refresh)
                        if "timeframe" in sig.parameters:
                            refreshed = await refresh(symbol or "", timeframe=timeframe)
                        else:
                            refreshed = await refresh(symbol or "")
                    else:
                        refreshed = False
                except Exception as exc:
                    dom_refresh_success = False
                    LOGGER.warning(
                        "DOM service refresh failed for strategy %s (%s): %s",
                        strategy.name,
                        symbol or "unknown",
                        exc,
                    )
                    _emit_telemetry(
                        "DOM service refresh failed",
                        level="ERROR",
                        tone="negative",
                        cause_code="strategy/dom_refresh_error",
                        cause_category="strategy",
                        extra={"failure_reason": str(exc)},
                    )
                else:
                    if not refreshed:
                        dom_refresh_success = False
                        refresh_via_coordinator = False
                        refresh_error: str | None = None
                        if coordinator is not None:
                            try:
                                refresh_via_coordinator = await coordinator.refresh_subscription(
                                    strategy.name,
                                    lock_timeout=lock_timeout,
                                )
                            except Exception as exc:  # pragma: no cover - defensive
                                refresh_error = str(exc)
                            if refresh_via_coordinator:
                                dom_refresh_success = True
                                _emit_telemetry(
                                    "DOM stream refresh recovered via coordinator",
                                    level="INFO",
                                    tone="positive",
                                    cause_code="dom/refresh_recovered",
                                    cause_category="market_data",
                                )
                        _emit_telemetry(
                            "DOM service declined refresh request",
                            level="INFO" if dom_refresh_success else "ERROR",
                            tone="neutral" if dom_refresh_success else "negative",
                            cause_code=(
                                "strategy/dom_refresh_rejected"
                                if dom_refresh_success
                                else "strategy/dom_refresh_failed"
                            ),
                            cause_category="strategy" if dom_refresh_success else "market_data",
                            extra={
                                "coordinator_refresh_attempted": coordinator is not None,
                                "coordinator_refresh_succeeded": refresh_via_coordinator,
                                "coordinator_refresh_error": refresh_error,
                            },
                        )

            success = dom_refresh_success and (
                coordinator_outcome is None or coordinator_outcome.success
            )
            overall_success = overall_success and success

            if success:
                LOGGER.info(
                    "Refreshed DOM stream for strategy %s (%s)%s",
                    strategy.name,
                    symbol or "unknown",
                    f" due to {reason}" if reason else "",
                )
                _emit_telemetry(
                    "DOM stream refresh completed",
                    level="INFO",
                    tone="positive",
                    cause_code="dom/refresh_success",
                    cause_category="dom_service",
                )
            else:
                LOGGER.warning(
                    "DOM stream refresh incomplete for strategy %s (%s)%s",
                    strategy.name,
                    symbol or "unknown",
                    f" due to {reason}" if reason else "",
                )
                if coordinator_outcome is None or coordinator_outcome.success:
                    _emit_telemetry(
                        "DOM stream refresh incomplete",
                        level="WARN",
                        tone="warning",
                        cause_code="dom/refresh_incomplete",
                        cause_category="strategy",
                    )
        return overall_success

    async def release_strategy_subscription(
        self,
        strategy: BaseStrategy,
        *,
        lock_timeout: float | None = None,
    ) -> bool:
        coordinator = self.subscription_coordinator
        if coordinator is None:
            return True
        demands = self.derive_subscription_targets(strategy)
        if not demands:
            await coordinator.release(strategy.name, lock_timeout=lock_timeout)
            return True
        results: list[bool] = []
        for demand in demands:
            try:
                released = await coordinator.release_strategy_subscription(
                    strategy.name,
                    demand,
                    lock_timeout=lock_timeout,
                )
            except Exception:
                LOGGER.exception(
                    "Failed to release subscription target for strategy %s",
                    strategy.name,
                )
                released = False
            results.append(released)
        return all(results) if results else True

    def attach_market_data_handlers(self, runner: StrategyRunner) -> None:
        self._market_data_runner = runner
        coordinator = self.subscription_coordinator
        if coordinator is None or self._market_data_handlers_attached:
            return

        async def _on_started(strategy: BaseStrategy) -> None:
            demands = self.derive_subscription_targets(strategy)
            if not demands:
                fallback = self.derive_subscription_target(strategy)
                if fallback.is_active():
                    metadata = self._strategy_metadata_payload(strategy.name)
                    await coordinator.ensure(
                        strategy.name,
                        fallback,
                        metadata=metadata,
                    )
                    return
                await coordinator.release(strategy.name)
                return
            metadata = self._strategy_metadata_payload(strategy.name)
            await coordinator.ensure_targets(
                strategy.name,
                demands,
                metadata=metadata,
            )

        async def _on_stopped(strategy: BaseStrategy) -> None:
            await coordinator.release(strategy.name)

        runner.add_lifecycle_listener(on_started=_on_started, on_stopped=_on_stopped)
        self._market_data_handlers_attached = True

    def attach_risk_manager_handlers(self, runner: StrategyRunner) -> None:
        manager = self.risk_manager
        if manager is None or self._risk_handlers_attached:
            return

        async def _on_started(strategy: BaseStrategy) -> None:
            try:
                identifier = self._resolve_strategy_risk_identifier(strategy)
            except Exception:  # pragma: no cover - defensive
                LOGGER.exception(
                    "Failed to resolve risk identifier for strategy %s", strategy.name
                )
                return
            try:
                await manager.resume_strategy(identifier)
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception(
                    "Failed to resume risk supervision for strategy %s", strategy.name
                )
            try:
                await self.refresh_risk_settings()
            except Exception:
                LOGGER.exception(
                    "Failed to refresh risk settings after strategy start for %s",
                    strategy.name,
                )

        async def _on_stopped(strategy: BaseStrategy) -> None:
            try:
                identifier = self._resolve_strategy_risk_identifier(strategy)
            except Exception:  # pragma: no cover - defensive
                LOGGER.exception(
                    "Failed to resolve risk identifier for strategy %s", strategy.name
                )
                return
            try:
                await manager.suspend_strategy(identifier)
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception(
                    "Failed to suspend risk supervision for strategy %s", strategy.name
                )

        runner.add_lifecycle_listener(on_started=_on_started, on_stopped=_on_stopped)
        self._risk_handlers_attached = True

    def attach_metrics_scheduler_handlers(self, runner: StrategyRunner) -> None:
        scheduler = self.metrics_scheduler
        if scheduler is None or self._metrics_handlers_attached:
            return

        def _resolve_identifier(strategy: BaseStrategy) -> StrategyIdentifier | str:
            identifier = self.get_strategy_db_id(strategy.name)
            if identifier is not None:
                return identifier
            resolved = normalize_strategy_identifier(getattr(strategy, "identifier", None))
            if resolved is not None:
                return resolved
            return strategy.name

        async def _on_started(strategy: BaseStrategy) -> None:
            target = _resolve_identifier(strategy)
            try:
                await scheduler.start_realtime_metrics(target)
            except Exception:
                LOGGER.exception(
                    "Failed to start realtime metrics updates for strategy %s",
                    getattr(strategy, "name", target),
                )

        async def _on_stopped(strategy: BaseStrategy) -> None:
            target = _resolve_identifier(strategy)
            try:
                await scheduler.stop_realtime_metrics(target)
            except Exception:
                LOGGER.exception(
                    "Failed to stop realtime metrics updates for strategy %s",
                    getattr(strategy, "name", target),
                )

        runner.add_lifecycle_listener(on_started=_on_started, on_stopped=_on_stopped)
        self._metrics_handlers_attached = True

    def attach_runtime_snapshot_handlers(self, runner: StrategyRunner) -> None:
        if self._runtime_snapshot_handlers_attached:
            return

        async def _on_started(strategy: BaseStrategy) -> None:
            self._ensure_market_data_event_loop()
            self._schedule_market_data_snapshot_publish()
            self._start_runtime_snapshot_interval(strategy)

        async def _on_stopped(strategy: BaseStrategy) -> None:
            self._cancel_runtime_snapshot_interval(strategy.name)
            self._schedule_market_data_snapshot_publish()

        runner.add_lifecycle_listener(on_started=_on_started, on_stopped=_on_stopped)
        self._runtime_snapshot_handlers_attached = True

    def _has_running_market_data_consumer(self, strategy: BaseStrategy) -> bool:
        runner = self._market_data_runner
        if runner is not None:
            return runner.is_strategy_running(strategy.name)
        return bool(getattr(strategy, "active", False))

    async def seed_market_data_subscriptions(self) -> bool:
        coordinator = self.subscription_coordinator
        if coordinator is None:
            return True
        desired: dict[str, Any] = {}
        for strategy in self.manager.iter_strategies():
            if not strategy.enabled or not self._has_running_market_data_consumer(strategy):
                continue
            demands = self.derive_subscription_targets(strategy)
            if not demands:
                fallback = self.derive_subscription_target(strategy)
                if fallback.is_active():
                    if isinstance(coordinator, StrategyMarketDataCoordinator):
                        desired[strategy.name] = [fallback]
                    else:
                        desired[strategy.name] = fallback
                    continue
                desired[strategy.name] = []
                continue
            desired[strategy.name] = demands
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        target_loop = coordinator.get_event_loop()
        if target_loop is not None and target_loop is not current_loop:
            future = asyncio.run_coroutine_threadsafe(
                coordinator.sync(
                    desired,
                    metadata_provider=self._strategy_metadata_payload,
                ),
                target_loop,
            )
            return await asyncio.wrap_future(future)
        return await coordinator.sync(
            desired,
            metadata_provider=self._strategy_metadata_payload,
        )

    async def sync_history_cache_targets(self) -> bool:
        bootstrapper = self.market_data_bootstrapper
        client = getattr(bootstrapper, "_client", None) if bootstrapper is not None else None
        if client is None or not hasattr(client, "sync_history_cache_targets"):
            return False

        targets: list[MarketDataHistoryCacheTarget] = []
        seen: set[tuple[str, str, str]] = set()
        for strategy in self.manager.iter_strategies():
            if not strategy.enabled or not self._has_running_market_data_consumer(strategy):
                continue
            spec = getattr(strategy, "_spec_document", None)
            data_subscription_spec = getattr(spec, "data_subscription_spec", None)
            subscriptions = getattr(data_subscription_spec, "subscriptions", None)
            if not subscriptions:
                continue
            for item in subscriptions:
                if getattr(item, "stream", None) != "bars":
                    continue
                symbol = str(getattr(item, "symbol", "") or "").strip().upper()
                timeframe = _coerce_supported_bar_timeframe(
                    str(getattr(item, "timeframe", "") or "")
                )
                if not symbol or not timeframe:
                    continue
                dedupe_key = (strategy.name, symbol, timeframe)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                metadata = getattr(item, "metadata", None)
                targets.append(
                    MarketDataHistoryCacheTarget(
                        symbol=symbol,
                        timeframe=timeframe,
                        source=strategy.name,
                        strategy_id=strategy.name,
                        subscription_id=getattr(item, "subscription_id", None),
                        metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
                    )
                )

        request = MarketDataHistoryCacheSyncRequest(
            owner_id=_MARKET_DATA_OWNER_ID,
            remove_missing=True,
            targets=targets,
        )
        await client.sync_history_cache_targets(request)
        return True

    def subscription_health_metrics(self) -> Mapping[str, int]:
        coordinator = self.subscription_coordinator
        if coordinator is not None:
            return coordinator.metrics_snapshot()
        return dict(self.subscription_metrics.snapshot())

    def refresh_templates(self) -> None:
        """Discover and register strategy templates from the configured package."""

        settings = self._settings
        if settings is None:
            from src.strategy_service.config import StrategyServiceSettings

            settings = StrategyServiceSettings()
            self._settings = settings

        package = getattr(settings, "strategy_package", "src.strategies")
        resolved_templates: dict[str, type[BaseStrategy]] = {}
        for template in discover_strategy_templates(package):
            identifier = getattr(template, "strategy_type", None)
            if not identifier:
                continue
            target_identifier = identifier
            if target_identifier in resolved_templates:
                fallback_identifier = self._resolve_module_identifier(template)
                if not fallback_identifier:
                    LOGGER.warning(
                        "Skipping strategy template %s; identifier '%s' already registered",
                        getattr(template, "__name__", repr(template)),
                        identifier,
                    )
                    continue
                if fallback_identifier in resolved_templates:
                    LOGGER.warning(
                        "Strategy template %s fallback identifier '%s' collides; skipping",
                        getattr(template, "__name__", repr(template)),
                        fallback_identifier,
                    )
                    continue
                target_identifier = fallback_identifier
            resolved_templates[target_identifier] = template

        try:
            self.registry.reset(resolved_templates)
        except StrategyRegistrationError as exc:
            LOGGER.warning("Failed to reset strategy registry: %s", exc)
        except Exception as exc:  # pragma: no cover - defensive logging
            LOGGER.exception("Unexpected error while resetting strategy registry: %s", exc)

    async def _default_order_handler(
        self, strategy, orders: list[Mapping[str, Any]]
    ) -> None:
        if self.performance_service is None:
            return

        config = self.get_strategy_config(strategy.name)
        if config is None and self.repository is not None:
            try:
                record = await self.repository.get_record(strategy.name)
            except Exception:  # pragma: no cover - defensive fallback
                record = None
            if record is not None:
                config = record.to_config()
                self._strategy_configs[strategy.name] = config
                self._index_strategy_config(config)
                self._refresh_risk_symbol_index()
                self._record_strategy_identity(strategy.name, config.id)
        identifier = getattr(strategy, "identifier", None)
        if identifier is None and config is not None and config.id is not None:
            identifier = normalize_strategy_identifier(config.id)
        if identifier is not None:
            strategy.identifier = identifier
        # Metrics updates now occur on fills to avoid periodic polling.
        return

    def _ensure_dom_service(self) -> None:
        if self.dom_service is not None:
            if self.market_data_bootstrapper is not None:
                self.dom_service.set_bootstrapper(self.market_data_bootstrapper)
            return
        pubsub = self.shared_dependencies.get("pubsub")
        if pubsub is None:
            return
        settings = self._settings
        dom_channel = self.shared_dependencies.get("dom_channel")
        if dom_channel is None and settings is not None:
            dom_channel = settings.market_data_dom_channel
        if dom_channel is None:
            dom_channel = "market.dom"
        prefix = self.shared_dependencies.get("redis_channel_prefix", "")
        dom_throttle = self.shared_dependencies.get("dom_throttle_seconds")
        if dom_throttle is None and settings is not None:
            dom_throttle = settings.market_data_dom_throttle_seconds
        # Deprecated: strategies no longer consume DOM via intermediate service
        # Keep an internal instance for diagnostics, and expose via shared dependencies for tests
        service = RedisDomService(
            pubsub,
            channel=str(dom_channel),
            channel_prefix=str(prefix or ""),
            bootstrapper=self.market_data_bootstrapper,
            owner_id="strategy-service",
            dom_throttle=dom_throttle if dom_throttle is not None else None,
        )
        self.dom_service = service
        self.shared_dependencies["dom_service"] = service

    async def ensure_pubsub_channel(self) -> PubSubChannel | None:
        """Ensure a usable PubSubChannel exists, recreating if needed."""
        redis_manager = self.redis_manager
        if redis_manager is None:
            return None
        try:
            ok = await redis_manager.ensure_connected()
        except Exception:
            ok = False
        if not ok:
            self.pubsub_channel = PubSubChannel(
                redis_manager,
                restart_on_reconnect_failure=True,
                **self._pubsub_kwargs(),
            )
            self.shared_dependencies["pubsub"] = self.pubsub_channel
            return self.pubsub_channel
        if self.pubsub_channel is None:
            self.pubsub_channel = PubSubChannel(
                redis_manager,
                restart_on_reconnect_failure=True,
                **self._pubsub_kwargs(),
            )
            self.shared_dependencies["pubsub"] = self.pubsub_channel
        return self.pubsub_channel


def _create_strategy_service_monitor() -> "StrategyServiceMonitor":
    """Create a StrategyServiceMonitor instance with lazy import."""
    from src.strategy_service.monitoring import StrategyServiceMonitor
    return StrategyServiceMonitor()


def _record_to_risk_config(
    record: StrategyRiskSettingsRecord,
) -> StrategyRiskConfig:
    max_position = (
        float(record.max_position)
        if record.max_position is not None
        else None
    )
    max_trade_quantity = max_position
    identifier = normalize_strategy_identifier(record.strategy_ref_id)
    strategy_identifier = (
        str(identifier) if identifier is not None else str(record.strategy_ref_id)
    )
    return StrategyRiskConfig(
        strategy_id=strategy_identifier,
        max_position=max_position,
        max_trade_quantity=max_trade_quantity,
        # Asset-level unrealized loss / loss-duration exit handling belongs to
        # Risk Service Exit Engine, not the strategy-local risk manager.
        max_unrealized_loss=None,
        allow_add_ons=not record.forbid_pyramiding,
        stop_timeout=None,
        stop_reason="strategy_risk_timeout",
    )
@dataclass(slots=True, frozen=True)
class StrategySubscriptionDemand:
    """Normalised subscription requirement for a strategy."""

    symbol: str | None
    timeframe: str | None
    streams: FrozenSet[str] = field(default_factory=frozenset)
    channels: Mapping[str, str] = field(default_factory=dict)

    def is_active(self) -> bool:
        return bool(self.symbol and self.streams)


def _normalise_stream_name(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {"bar", "bars", "candle", "candles"}:
        return "bar"
    if text in {"dom", "depth", "order_book", "book"}:
        return "dom"
    if text in {"ticker", "tick", "ticks"}:
        return "latest_price"
    if text in {"latest_price", "latest-price", "price", "quote", "quotes"}:
        return "latest_price"
    if text in {"news", "news_signal", "news_trade_signal", "trade_signal"}:
        return "news_signal"
    return None


def _normalise_streams(streams: Iterable[str] | None) -> FrozenSet[str]:
    if streams is None:
        return frozenset()
    cleaned = {
        stream for stream in (_normalise_stream_name(value) for value in streams) if stream
    }
    return frozenset(cleaned)


def _normalise_channels(channels: Mapping[str, str] | None) -> Mapping[str, str]:
    if not channels:
        return MappingProxyType({})
    normalised: dict[str, str] = {}
    for stream_name, channel in channels.items():
        stream = _normalise_stream_name(stream_name)
        if not stream:
            continue
        if channel is None:
            continue
        text = str(channel).strip()
        if not text:
            continue
        normalised[stream] = text
    if not normalised:
        return MappingProxyType({})
    return MappingProxyType(normalised)


def _normalise_subscription_throttles(
    throttles: Mapping[str, float | None] | None,
) -> dict[str, float | None]:
    normalised: dict[str, float | None] = {}
    if not throttles:
        return normalised
    for key, value in throttles.items():
        stream = _normalise_stream_name(key)
        if stream is not None:
            normalised[stream] = value
    return normalised


def _resolve_strategy_streams(strategy: BaseStrategy) -> FrozenSet[str]:
    attr_candidates = (
        "market_data_streams",
        "required_market_data_streams",
        "required_streams",
    )
    for attr in attr_candidates:
        value = getattr(strategy, attr, None)
        if not value:
            continue
        if isinstance(value, str):
            normalised = _normalise_streams([value])
        else:
            try:
                normalised = _normalise_streams(list(value))
            except TypeError:
                normalised = _normalise_streams([value])
        if normalised:
            return normalised

    if (
        getattr(strategy, "is_kline_strategy", False)
        or getattr(strategy, "data_feed_mode", None) == "kline"
    ):
        return frozenset({"bar"})

    inferred: set[str] = set()
    if getattr(strategy, "use_dom_stream", False) or getattr(
        strategy, "requires_dom_stream", False
    ):
        inferred.add("dom")
    if getattr(strategy, "use_ticker_stream", False) or getattr(
        strategy, "requires_ticker_stream", False
    ):
        inferred.add("latest_price")

    ticker_channel = getattr(strategy, "ticker_channel", None)
    if ticker_channel:
        channel_token = str(ticker_channel).strip().lower()
        if "price.latest" in channel_token or "latest_price" in channel_token:
            inferred.add("latest_price")
        else:
            inferred.add("latest_price")

    dom_channel = getattr(strategy, "dom_channel", None)
    if dom_channel:
        inferred.add("dom")

    data_channel = getattr(strategy, "data_layer_channel", None)
    if isinstance(data_channel, str) and data_channel:
        lowered = data_channel.lower()
        if "dom" in lowered:
            inferred.add("dom")
        elif "price.latest" in lowered or "latest_price" in lowered:
            inferred.add("latest_price")
        elif "ticker" in lowered:
            inferred.add("latest_price")
        elif "bar" in lowered or "candle" in lowered:
            inferred.add("bar")

    if not inferred:
        inferred.add("bar")
    return frozenset(inferred)


def _resolve_interval_token(
    strategy: BaseStrategy, timeframe: str | None
) -> str | None:
    candidates: list[str] = []
    for attr in ("interval", "timeframe", "bar_timeframe"):
        value = getattr(strategy, attr, None)
        if value is None:
            continue
        text = str(value).strip().lower()
        if text:
            candidates.append(text)
    if timeframe:
        tf = timeframe.strip().lower()
        if tf:
            candidates.append(tf)
    for candidate in candidates:
        token = candidate[4:] if candidate.startswith("bar_") else candidate
        if token:
            return token
    return None


def _resolve_strategy_channels(
    strategy: BaseStrategy,
    timeframe: str | None,
    streams: FrozenSet[str],
    symbol: str | None,
) -> Mapping[str, str]:
    hints: dict[str, str] = {}
    prefix_value = getattr(strategy, "redis_channel_prefix", None)
    prefix = prefix_value.strip() if isinstance(prefix_value, str) else ""

    identifier = symbol
    if not identifier:
        raw_symbol = getattr(strategy, "symbol", None)
        if raw_symbol is not None and not isinstance(raw_symbol, str):
            raw_symbol = str(raw_symbol)
        identifier = _normalise_symbol(raw_symbol if isinstance(raw_symbol, str) else None)

    def _apply_channel_rules(candidate: str, *, include_symbol: bool = True) -> str:
        text = candidate.strip()
        if not text:
            return text
        resolved = f"{prefix}{text}" if prefix else text
        if not include_symbol:
            if identifier:
                suffix = f"-{identifier}".upper()
                if resolved.upper().endswith(suffix):
                    resolved = resolved[: -len(suffix)]
            return resolved
        if any(token in resolved for token in ("*", "?")):
            return resolved
        if identifier:
            suffix = identifier
            if resolved.upper().endswith(f"-{suffix}"):
                return resolved
            if resolved.endswith("-"):
                return f"{resolved}{suffix}"
            return f"{resolved}-{suffix}"
        if resolved.endswith("-"):
            return f"{resolved}*"
        return f"{resolved}-*"

    explicit_pairs = (
        ("bar_channel", "bar"),
        ("dom_channel", "dom"),
        ("ticker_channel", "ticker"),
    )
    for attr, stream in explicit_pairs:
        value = getattr(strategy, attr, None)
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        resolved_stream = stream
        if attr == "ticker_channel":
            resolved_stream = "latest_price"
            lowered = text.lower()
            if "price.latest" not in lowered and "latest_price" not in lowered:
                text = re.sub(
                    r"market\.ticker",
                    "market.price.latest",
                    text,
                    flags=re.IGNORECASE,
                )
        hints[resolved_stream] = _apply_channel_rules(
            text,
            include_symbol=(resolved_stream != "bar"),
        )

    data_layer_channel = getattr(strategy, "data_layer_channel", None)
    if isinstance(data_layer_channel, str):
        base_channel = data_layer_channel.strip()
        if base_channel:
            if (
                getattr(strategy, "is_kline_strategy", False)
                or getattr(strategy, "data_feed_mode", None) == "kline"
            ):
                hints.setdefault(
                    "bar",
                    _apply_channel_rules(
                        base_channel,
                        include_symbol=False,
                    ),
                )

    filtered = {
        stream: channel
        for stream, channel in hints.items()
        if stream in streams and channel
    }
    if not filtered:
        return MappingProxyType({})
    return MappingProxyType(filtered)


def _normalise_subscription_demand(
    demand: "StrategySubscriptionDemand | None",
) -> "StrategySubscriptionDemand | None":
    if demand is None:
        return None
    symbol = _normalise_symbol(demand.symbol)
    timeframe = _normalise_timeframe(demand.timeframe)
    streams = _normalise_streams(demand.streams)
    channels = _normalise_channels(getattr(demand, "channels", None))
    if not symbol or not streams:
        return StrategySubscriptionDemand(
            symbol=None, timeframe=None, streams=frozenset(), channels=MappingProxyType({})
        )
    if "bar" in streams:
        if timeframe is None:
            streams = frozenset(stream for stream in streams if stream != "bar")
        else:
            coerced = _coerce_supported_bar_timeframe(timeframe)
            timeframe = coerced or timeframe
    if not streams:
        return StrategySubscriptionDemand(
            symbol=None, timeframe=None, streams=frozenset(), channels=MappingProxyType({})
        )
    return StrategySubscriptionDemand(
        symbol=symbol,
        timeframe=timeframe,
        streams=streams,
        channels=channels,
    )
