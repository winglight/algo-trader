"""Market Data subscription orchestration built on top of IB client streams."""

from __future__ import annotations

import asyncio
import copy
import logging
import inspect
from collections.abc import Awaitable, Callable
from contextlib import suppress, aclosing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
import math
from time import monotonic
import re
from typing import Any, Iterable, Mapping

from ib_async import (
    Bond,
    CFD,
    Commodity,
    Contract,
    Crypto,
    Forex,
    Future,
    FuturesOption,
    Index,
    Option,
    Stock,
)

from ..ib.client import IBAsyncClient
from ..ib.exceptions import IBMarketDataError
from ..ib.market_data import DOMLevel, DOMSnapshot, HistoricalBar, RealTimePrice
from ..redis_client.pubsub import PubSubChannel
from .config import MarketDataServiceSettings, MarketDataSubscription
from .dom_metrics import DOMAnalyticsProcessor
from .pricing import PriceNormalizationContext, PriceNormalizer
from .storage import DataUnavailableError, HistoricalDataProvider
from .persistence import ParquetPersistenceWorker

LOGGER = logging.getLogger(__name__)

_INDEX_FUTURE_SYMBOLS: frozenset[str] = frozenset(
    {
        "ES",
        "MES",
        "NQ",
        "MNQ",
        "YM",
        "MYM",
        "RTY",
        "M2K",
    }
)

_INDEX_FUTURE_DEFAULT_EXCHANGES: dict[str, str] = {
    "ES": "CME",
    "MES": "CME",
    "NQ": "CME",
    "MNQ": "CME",
    "YM": "CBOT",
    "MYM": "CBOT",
    "RTY": "CME",
    "M2K": "CME",
}

_INDEX_FUTURE_EXCHANGE_OVERRIDES: dict[str, str | None] = {
    "SMART": "CME",
    "NYBOT": "CME",
    "ICE": "CME",
    "ICEUS": "CME",
}

_INDEX_FUTURE_ROOTS: tuple[str, ...] = tuple(sorted(_INDEX_FUTURE_SYMBOLS, key=len, reverse=True))

_FUTURE_EXCHANGE_FALLBACKS: dict[str, tuple[str, ...]] = {
    "GLOBEX": ("GLOBEX", "CME"),
    "CME": ("CME", "GLOBEX"),
    "ECBOT": ("ECBOT", "CBOT"),
    "CBOT": ("CBOT", "ECBOT"),
    "NYBOT": ("NYBOT", "CME", "ICEUS", "ICE"),
    "ICEUS": ("ICEUS", "CME", "NYBOT"),
    "ICE": ("ICE", "CME", "NYBOT"),
}

_FUTURE_SYMBOL_CODE_PATTERN = re.compile(r"^[A-Z]{1,3}[FGHJKMNQUVXZ]\d{1,4}$")


_DEFAULT_OWNER_ID = "__default__"


def _normalise_owner_id(owner_id: str | None) -> str:
    if isinstance(owner_id, str):
        token = owner_id.strip()
        if token:
            return token
    return _DEFAULT_OWNER_ID


def _metadata_equal(left: Mapping[str, Any] | None, right: Mapping[str, Any] | None) -> bool:
    if left is None or right is None:
        return left == right
    return dict(left) == dict(right)


def _config_signature(config: MarketDataSubscription) -> tuple[Any, ...]:
    return (
        config.symbol,
        config.sec_type,
        config.exchange,
        config.currency,
        config.local_symbol,
        config.depth_rows,
        config.dom_channel,
        config.ticker_channel,
        config.bar_channel,
        config.dom_throttle_seconds,
        config.ticker_throttle_seconds,
        config.bar_throttle_seconds,
        config.ticker_snapshot,
        config.bar_size,
        config.bar_duration,
        config.bar_what_to_show,
        config.bar_use_rth,
        config.keep_up_to_date,
        config.auto_restart,
        config.restart_delay_seconds,
        config.bar_timeframe,
    )



def _normalise_string(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _string_upper(value: Any) -> str | None:
    normalised = _normalise_string(value)
    return normalised.upper() if normalised else None


def _contract_debug_snapshot(contract: Any) -> dict[str, Any]:
    """Return a compact representation of an IB contract for logging."""

    if contract is None:
        return {}
    fields = (
        "conId",
        "symbol",
        "secType",
        "exchange",
        "primaryExchange",
        "currency",
        "localSymbol",
        "tradingClass",
        "lastTradeDateOrContractMonth",
    )
    snapshot: dict[str, Any] = {}
    for field in fields:
        value = getattr(contract, field, None)
        if value not in (None, ""):
            snapshot[field] = value
    return snapshot


def _extract_metadata_sec_type(metadata: Mapping[str, Any]) -> str | None:
    for key in (
        "sec_type",
        "sectype",
        "secType",
        "security_type",
        "securityType",
        "instrument_type",
        "instrumentType",
        "type",
    ):
        candidate = _string_upper(metadata.get(key))
        if candidate:
            return candidate
    instrument = metadata.get("instrument")
    if isinstance(instrument, str):
        parts = [part.strip() for part in instrument.split("|")]
        if len(parts) > 1 and parts[1]:
            return parts[1].upper()
    return None


def _extract_local_symbol(metadata: Mapping[str, Any]) -> str | None:
    for key in ("local_symbol", "localSymbol", "ib_local_symbol", "ibLocalSymbol"):
        value = metadata.get(key)
        normalised = _normalise_string(value)
        if normalised:
            simplified = re.sub(r"\s+", "", normalised).upper()
            if simplified:
                return simplified
    return None


def _infer_security_type(
    symbol: str, sec_type: str | None, metadata: Mapping[str, Any]
) -> str:
    metadata_type = _extract_metadata_sec_type(metadata)
    initial = _string_upper(sec_type) or metadata_type or "STK"

    if metadata_type and metadata_type != "STK":
        return metadata_type

    if initial and initial != "STK":
        return initial

    symbol_key = _string_upper(symbol) or ""
    if _FUTURE_SYMBOL_CODE_PATTERN.match(symbol_key):
        return "FUT"

    # Limit implicit promotion to longer index future roots to avoid clashes with stocks
    if len(symbol_key) >= 3 and symbol_key in _INDEX_FUTURE_SYMBOLS:
        return "FUT"

    local_symbol = _extract_local_symbol(metadata)
    if local_symbol and _FUTURE_SYMBOL_CODE_PATTERN.match(local_symbol):
        return "FUT"

    return "STK"


def _detect_dom_unsupported(exc: BaseException) -> str | None:
    markers = (
        "Error 10092",
        "Error 10089",
        "deep market data is not supported",
    )
    seen_ids: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen_ids:
        message = str(current)
        for marker in markers:
            if marker.lower() in message.lower():
                return message
        seen_ids.add(id(current))
        if current.__cause__ is not None:
            current = current.__cause__
        elif current.__context__ is not None:
            current = current.__context__
        else:
            current = None
    return None

_CONTRACT_MONTH_CODES: dict[str, int] = {
    "F": 1,
    "G": 2,
    "H": 3,
    "J": 4,
    "K": 5,
    "M": 6,
    "N": 7,
    "Q": 8,
    "U": 9,
    "V": 10,
    "X": 11,
    "Z": 12,
}

_QUARTERLY_CONTRACT_MONTHS: tuple[int, ...] = (3, 6, 9, 12)


def _index_future_root(symbol: str) -> str | None:
    token = (symbol or "").strip().upper()
    if not token:
        return None
    for candidate in _INDEX_FUTURE_ROOTS:
        if token.startswith(candidate):
            return candidate
    return None


def _build_contract_qualification_candidates(contract: Contract) -> list[Contract]:
    candidates: list[Contract] = []
    seen: set[tuple[Any, ...]] = set()

    def add_candidate(candidate: Contract) -> None:
        key = (
            _string_upper(getattr(candidate, "exchange", None)),
            getattr(candidate, "primaryExchange", None),
            getattr(candidate, "lastTradeDateOrContractMonth", None),
            getattr(candidate, "localSymbol", None),
            getattr(candidate, "tradingClass", None),
        )
        if key in seen:
            return
        seen.add(key)
        candidates.append(candidate)

    def add_variations(base: Contract) -> None:
        add_candidate(base)

        expiry = getattr(base, "lastTradeDateOrContractMonth", None)
        truncated_expiry = None
        if isinstance(expiry, str) and expiry.isdigit() and len(expiry) > 6:
            truncated_expiry = expiry[:6]
            if truncated_expiry != expiry:
                truncated = copy.copy(base)
                truncated.lastTradeDateOrContractMonth = truncated_expiry
                add_candidate(truncated)
        else:
            truncated_expiry = expiry

        local_symbol = getattr(base, "localSymbol", None)
        trading_class = getattr(base, "tradingClass", None)
        sec_symbol = _string_upper(getattr(base, "symbol", None)) or ""
        needs_relaxed = bool(local_symbol) or bool(trading_class)
        if needs_relaxed:
            relaxed = copy.copy(base)
            if truncated_expiry is not None:
                relaxed.lastTradeDateOrContractMonth = truncated_expiry
            relaxed.localSymbol = ""  # type: ignore[attr-defined]
            if sec_symbol:
                relaxed.tradingClass = sec_symbol  # type: ignore[attr-defined]
            add_candidate(relaxed)

    add_variations(contract)

    sec_type = _string_upper(getattr(contract, "secType", None))
    if sec_type != "FUT":
        return candidates

    exchange = _string_upper(getattr(contract, "exchange", None))
    fallbacks = _FUTURE_EXCHANGE_FALLBACKS.get(exchange or "", ())
    if not fallbacks:
        root = _index_future_root(_string_upper(getattr(contract, "symbol", None)) or "")
        default_exchange = _INDEX_FUTURE_DEFAULT_EXCHANGES.get(root or "", "")
        if default_exchange and default_exchange != exchange:
            fallbacks = (default_exchange,)

    for alt_exchange in fallbacks:
        alt_exchange_upper = _string_upper(alt_exchange)
        if not alt_exchange_upper or alt_exchange_upper == exchange:
            continue
        variant = copy.copy(contract)
        variant.exchange = alt_exchange_upper
        primary_exchange = getattr(contract, "exchange", None)
        existing_primary = getattr(contract, "primaryExchange", None)
        if (
            primary_exchange
            and _string_upper(primary_exchange) != alt_exchange_upper
            and not existing_primary
        ):
            variant.primaryExchange = primary_exchange  # type: ignore[attr-defined]
        add_variations(variant)

    return candidates


def _select_qualified_contract(payload: Any) -> Contract | None:
    if isinstance(payload, Contract):
        return payload
    if isinstance(payload, (list, tuple)):
        for item in payload:
            if isinstance(item, Contract):
                return item
    return None


def _normalise_index_future_exchange(symbol: str, exchange: str | None) -> str:
    """Return the appropriate exchange for well-known equity index futures."""

    normalised_exchange = (exchange or "").upper()
    root = _index_future_root(symbol)
    if root is None:
        return normalised_exchange

    default_exchange = _INDEX_FUTURE_DEFAULT_EXCHANGES.get(root, "CME")
    if not normalised_exchange:
        return default_exchange

    override = _INDEX_FUTURE_EXCHANGE_OVERRIDES.get(normalised_exchange)
    if override is not None:
        return override or default_exchange

    if normalised_exchange == default_exchange:
        return normalised_exchange

    # Fallback to the known-good venue for the index future to avoid IB qualification failures.
    return default_exchange


def _third_friday(year: int, month: int) -> date:
    """Return the third Friday for the given month."""

    first_day = date(year, month, 1)
    # weekday(): Monday == 0, Friday == 4
    days_until_friday = (4 - first_day.weekday()) % 7
    first_friday = first_day + timedelta(days=days_until_friday)
    return first_friday + timedelta(days=14)


def _resolve_year_from_suffix(year_code: str, *, today: date | None = None) -> int | None:
    """Resolve a year from a suffix embedded within a local symbol."""

    if not year_code or not year_code.isdigit():
        return None

    digits = len(year_code)
    suffix = int(year_code)
    if today is None:
        today = date.today()

    if digits >= 4:
        return suffix

    current_year = today.year
    base = current_year - (current_year % (10**digits))
    year = base + suffix

    # Ensure the inferred year is not unreasonably in the past. Allow a one-year
    # lag so that recently expired contracts can still be referenced.
    while year < current_year - 1:
        year += 10**digits

    return year


def _expiry_from_local_symbol(local_symbol: str, *, today: date | None = None) -> str | None:
    """Attempt to infer an expiry from an IB local symbol."""

    simplified = re.sub(r"\s+", "", local_symbol or "").upper()
    if not simplified:
        return None

    match = re.match(r"^[A-Z]+([FGHJKMNQUVXZ])(\d{1,4})$", simplified)
    if not match:
        return None

    month_code, year_code = match.groups()
    month = _CONTRACT_MONTH_CODES.get(month_code)
    if month is None:
        return None

    year = _resolve_year_from_suffix(year_code, today=today)
    if year is None:
        return None

    expiry = _third_friday(year, month)
    return expiry.strftime("%Y%m%d")


def _nearest_quarterly_expiry(*, today: date | None = None, offset: int = 0) -> str:
    """Return the next quarterly equity index future expiry date."""

    if today is None:
        today = date.today()

    quarter_offset = max(0, int(offset))
    year = today.year
    while True:
        for month in _QUARTERLY_CONTRACT_MONTHS:
            expiry = _third_friday(year, month)
            if expiry < today:
                continue
            if quarter_offset:
                quarter_offset -= 1
                continue
            return expiry.strftime("%Y%m%d")
        year += 1


def _infer_future_expiry(
    symbol: str,
    metadata: Mapping[str, Any],
    *,
    local_symbol: str | None = None,
    today: date | None = None,
) -> str:
    """Infer a future contract expiry when one is not provided."""

    if local_symbol:
        inferred = _expiry_from_local_symbol(local_symbol, today=today)
        if inferred:
            return inferred

    offset_value = metadata.get("expiry_offset") or metadata.get("front_month_offset")
    try:
        quarter_offset = int(offset_value) if offset_value is not None else 0
    except (TypeError, ValueError):
        quarter_offset = 0

    if symbol.upper() in _INDEX_FUTURE_SYMBOLS:
        return _nearest_quarterly_expiry(today=today, offset=quarter_offset)

    return ""

__all__ = [
    "MarketDataServiceError",
    "SubscriptionNotFoundError",
    "SymbolSubscriptionError",
    "SymbolSubscriptionNotFoundError",
    "SymbolSubscriptionAmbiguousError",
    "RealTimeDataUnavailableError",
    "MarketDataService",
]


class MarketDataServiceError(RuntimeError):
    """Base exception raised when coordinating subscriptions fails."""


class SubscriptionNotFoundError(MarketDataServiceError):
    """Raised when attempting to manage a subscription that is not registered."""


class SymbolSubscriptionError(MarketDataServiceError):
    """Base class for symbol-based subscription lookup errors."""


class SymbolSubscriptionNotFoundError(SymbolSubscriptionError):
    """Raised when no matching subscription (active or cached) is found for a symbol."""


class SymbolSubscriptionAmbiguousError(SymbolSubscriptionError):
    """Raised when multiple subscriptions match a symbol lookup request."""


class RealTimeDataUnavailableError(MarketDataServiceError):
    """Raised when a real-time snapshot cannot be produced."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(slots=True)
class _PassiveSubscriptionRecord:
    config: MarketDataSubscription
    owners: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class SubscriptionUpsertResult:
    """Result returned when provisioning or updating a subscription."""

    subscription_id: str
    created_new_stream: bool

    @property
    def status(self) -> str:
        """Return a human-readable description of the provisioning outcome."""

        return "created" if self.created_new_stream else "attached"


@dataclass(slots=True)
class _SubscriptionHandle:
    """Internal runtime representation of a single subscription."""

    service: "MarketDataService"
    config: MarketDataSubscription
    contract: Any | None
    bar_task: asyncio.Task[None] | None = None
    dom_task: asyncio.Task[None] | None = None
    ticker_task: asyncio.Task[None] | None = None
    last_bar_monotonic: float = 0.0
    last_dom_monotonic: float = 0.0
    last_ticker_monotonic: float = 0.0
    started_at: float | None = field(default=None, init=False, repr=False)

    def _enabled_features(self) -> list[str]:
        features: list[str] = []
        if self.config.enable_bars:
            features.append("bars")
        if self.config.enable_dom:
            features.append("dom")
        if self.config.enable_ticker:
            features.append("ticker")
        return features

    async def ensure_contract(self) -> Any:
        """Ensure a resolved contract is available for streaming."""

        contract = self.contract or self.config.contract
        if contract is None:
            contract = await self.service._resolve_contract(self.config)
        self.contract = contract
        self.config.contract = contract
        return contract

    def ensure_bar_stream_started(self) -> None:
        if self.config.enable_bars and self.bar_task is None:
            self.bar_task = asyncio.create_task(
                self._run_bar_stream(), name=f"md-bar-{self.config.subscription_id}"
            )

    def ensure_dom_stream_started(self) -> None:
        if self.config.enable_dom and self.dom_task is None:
            self.dom_task = asyncio.create_task(
                self._run_dom_stream(), name=f"md-dom-{self.config.subscription_id}"
            )

    def ensure_ticker_stream_started(self) -> None:
        if self.config.enable_ticker and self.ticker_task is None:
            self.ticker_task = asyncio.create_task(
                self._run_price_stream(), name=f"md-price-{self.config.subscription_id}"
            )

    async def start(self) -> None:
        self.started_at = monotonic()
        LOGGER.info(
            "market.subscription.started",
            extra={
                "event": "market.subscription.started",
                "subscription_id": self.config.subscription_id,
                "symbol": self.config.symbol,
                "features": self._enabled_features(),
            },
        )
        if self.config.enable_bars:
            self.bar_task = asyncio.create_task(
                self._run_bar_stream(), name=f"md-bar-{self.config.subscription_id}"
            )
        if self.config.enable_dom:
            self.dom_task = asyncio.create_task(
                self._run_dom_stream(), name=f"md-dom-{self.config.subscription_id}"
            )
        if self.config.enable_ticker:
            self.ticker_task = asyncio.create_task(
                self._run_price_stream(), name=f"md-price-{self.config.subscription_id}"
            )

    async def stop(self, *, reason: str | None = None) -> None:
        tasks = [
            task
            for task in (self.bar_task, self.dom_task, self.ticker_task)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        duration = None
        if self.started_at is not None:
            duration = monotonic() - self.started_at
        log_payload: dict[str, Any] = {
            "event": "market.subscription.stopped",
            "subscription_id": self.config.subscription_id,
            "symbol": self.config.symbol,
            "features": self._enabled_features(),
            "reason": reason or "unspecified",
        }
        if duration is not None:
            log_payload["duration_seconds"] = round(duration, 6)
        LOGGER.info("market.subscription.stopped", extra=log_payload)
        self.started_at = None

    async def _run_bar_stream(self) -> None:
        while True:
            client = await self.service._ensure_ib_client()
            try:
                contract = await self.ensure_contract()
                async with aclosing(
                    client.stream_historical_bars(
                        contract,
                        end_datetime="",
                        duration=self.config.resolved_bar_duration(self.service.settings),
                        bar_size=self.config.resolved_bar_size(self.service.settings),
                        what_to_show=self.config.resolved_bar_what_to_show(self.service.settings),
                        use_rth=self.config.resolved_bar_use_rth(self.service.settings),
                        keep_up_to_date=self.config.keep_up_to_date,
                        emit_history=False,
                    )
                ) as stream:
                    async for bar in stream:
                        await self.service._handle_bar_update(self, bar)
            except asyncio.CancelledError:
                raise
            except MarketDataServiceError as exc:
                LOGGER.error(
                    "Bar stream provisioning failed for %s: %s",
                    self.config.subscription_id,
                    exc,
                )
                break
            except Exception:
                LOGGER.exception("Bar stream failed for %s", self.config.subscription_id)
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))
                continue
            else:
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))

    async def _run_dom_stream(self) -> None:
        depth = self.config.depth_rows or self.service.settings.default_depth_rows

        try:
            while True:
                client = await self.service._ensure_ib_client()
                try:
                    contract = await self.ensure_contract()
                    async with aclosing(
                        client.stream_market_depth(contract, depth=depth)
                    ) as stream:
                        async for snapshot in stream:
                            await self.service._handle_dom_snapshot(self, snapshot)
                except asyncio.CancelledError:
                    raise
                except MarketDataServiceError as exc:
                    LOGGER.error(
                        "Depth stream provisioning failed for %s: %s",
                        self.config.subscription_id,
                        exc,
                    )
                    break
                except IBMarketDataError as exc:
                    unsupported_detail = _detect_dom_unsupported(exc)
                    if unsupported_detail:
                        LOGGER.warning(
                            "Depth stream unsupported for %s (%s): %s",
                            self.config.subscription_id,
                            self.config.symbol,
                            unsupported_detail,
                        )
                        placeholder = self.service._build_placeholder_snapshot(
                            self.config,
                            kind="dom",
                            reason="ib_dom_unsupported",
                        )
                        async with self.service._state_lock:
                            self.service._latest_dom[
                                self.config.subscription_id
                            ] = dict(placeholder)
                        await self.service._publish(
                            self.config.dom_channel_name(self.service.settings),
                            placeholder,
                        )
                        await self.service._disable_dom_capability(
                            self.config.subscription_id
                        )
                        self.config.enable_dom = False
                        break
                    LOGGER.exception(
                        "Depth stream failed for %s", self.config.subscription_id
                    )
                    if not self.config.should_auto_restart(self.service.settings):
                        break
                    await asyncio.sleep(
                        max(0.1, self.config.restart_delay(self.service.settings))
                    )
                    continue
                except Exception:
                    LOGGER.exception("Depth stream failed for %s", self.config.subscription_id)
                    if not self.config.should_auto_restart(self.service.settings):
                        break
                    await asyncio.sleep(
                        max(0.1, self.config.restart_delay(self.service.settings))
                    )
                    continue
                else:
                    if not self.config.should_auto_restart(self.service.settings):
                        break
                    await asyncio.sleep(
                        max(0.1, self.config.restart_delay(self.service.settings))
                    )
        finally:
            self.dom_task = None

    async def _run_price_stream(self) -> None:
        snapshot_flag = False
        while True:
            client = await self.service._ensure_ib_client()
            try:
                contract = await self.ensure_contract()
                async with aclosing(
                    client.stream_real_time_price(contract, snapshot=snapshot_flag)
                ) as stream:
                    async for tick in stream:
                        await self.service._handle_price_tick(self, tick)
            except asyncio.CancelledError:
                raise
            except MarketDataServiceError as exc:
                LOGGER.error(
                    "Real-time price stream provisioning failed for %s: %s",
                    self.config.subscription_id,
                    exc,
                )
                break
            except Exception:
                LOGGER.exception("Real-time price stream failed for %s", self.config.subscription_id)
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))
                continue
            else:
                if not self.config.should_auto_restart(self.service.settings):
                    break
                await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))


class MarketDataService:
    """Coordinate market data subscriptions and Redis publications."""

    def __init__(
        self,
        settings: MarketDataServiceSettings,
        *,
        ib_client_factory: Callable[[], IBAsyncClient] | None = None,
        publisher: PubSubChannel | None = None,
        persistence: ParquetPersistenceWorker | None = None,
        historical_provider: HistoricalDataProvider | None = None,
        contract_resolver: Callable[[MarketDataSubscription], Awaitable[Any] | Any] | None = None,
    ) -> None:
        self.settings = settings
        self._ib_client_factory = ib_client_factory
        self._publisher = publisher
        self._persistence = persistence
        self._contract_resolver = contract_resolver or self._default_contract_factory
        self._historical_provider = historical_provider
        self._ib_client: Any | None = None
        self._ib_lock = asyncio.Lock()
        self._persistence_started = False
        self._persistence_lock = asyncio.Lock()
        self._subscriptions: dict[str, _SubscriptionHandle] = {}
        self._subscription_owners: dict[str, dict[str, int]] = {}
        self._subscriptions_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._latest_dom: dict[str, Mapping[str, Any]] = {}
        self._latest_price: dict[str, Mapping[str, Any]] = {}
        self._latest_bar: dict[str, Mapping[str, Any]] = {}
        self._historical_bars: dict[str, list[Mapping[str, Any]]] = {}
        self._bar_watermarks: dict[str, str] = {}
        self._passive_configs: dict[str, _PassiveSubscriptionRecord] = {}
        self._dom_processors: dict[str, DOMAnalyticsProcessor] = {}
        self._price_normalizer = PriceNormalizer(
            rules=self.settings.price_normalization_rules
        )

    async def startup(self) -> None:
        """Optionally warm up the IB connection."""

        await self._ensure_persistence_started()
        if self._ib_client_factory is None:
            return
        await self._ensure_ib_client()

    async def shutdown(self) -> None:
        """Terminate streams and release resources."""

        async with self._subscriptions_lock:
            handles = list(self._subscriptions.values())
            self._subscriptions.clear()
            self._dom_processors.clear()
        for handle in handles:
            await handle.stop(reason="service_shutdown")
        client = self._ib_client
        self._ib_client = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to disconnect IB client during market data shutdown")
        if self._persistence is not None:
            try:
                await self._persistence.shutdown()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to shut down market data persistence worker")
            finally:
                self._persistence_started = False

    async def upsert_subscription(
        self,
        config: MarketDataSubscription,
        *,
        replace_subscription_id: str | None = None,
        owner_id: str | None = None,
    ) -> SubscriptionUpsertResult:
        """Create or update a subscription and start corresponding streams."""

        owner_key = _normalise_owner_id(owner_id)
        subscription_id = config.subscription_id

        handles_to_stop: list[tuple[_SubscriptionHandle, str]] = []
        replaced_subscription_id: str | None = None
        upgrade_handle: _SubscriptionHandle | None = None
        upgrade_features: list[str] = []
        owners_to_assign: dict[str, int] | None = None
        existing_handle_to_stop: _SubscriptionHandle | None = None
        existing_stop_reason: str = "replaced"
        plan_action: str | None = None

        async with self._subscriptions_lock:
            if replace_subscription_id and replace_subscription_id != subscription_id:
                replaced_subscription_id = replace_subscription_id
                replaced_handle = self._subscriptions.pop(replace_subscription_id, None)
                if replaced_handle is not None:
                    handles_to_stop.append((replaced_handle, "replaced_subscription"))
                    self._subscription_owners.pop(replace_subscription_id, None)
                self._passive_configs.pop(replace_subscription_id, None)

            existing_handle = self._subscriptions.get(subscription_id)
            if existing_handle is not None:
                existing_config = existing_handle.config
                owners = self._subscription_owners.setdefault(subscription_id, {})
                previous_count = owners.get(owner_key, 0)
                owners[owner_key] = previous_count + 1
                owner_added = previous_count == 0
                config.contract = existing_handle.contract or existing_config.contract
                existing_sec_type = (existing_config.sec_type or "STK").upper()
                current_sec_type = (config.sec_type or "STK").upper()
                if current_sec_type == "STK":
                    metadata_sources: list[Mapping[str, Any]] = []
                    existing_metadata = existing_config.metadata
                    if isinstance(existing_metadata, Mapping):
                        metadata_sources.append(existing_metadata)
                    new_metadata = config.metadata
                    if isinstance(new_metadata, Mapping):
                        metadata_sources.append(new_metadata)
                    merged_metadata: dict[str, Any] = {}
                    for metadata in metadata_sources:
                        merged_metadata.update(metadata)
                    contract = existing_handle.contract or existing_config.contract
                    contract_sec_type = _string_upper(getattr(contract, "secType", None))
                    sec_type_hint = contract_sec_type or (
                        existing_sec_type if existing_sec_type != "STK" else None
                    )
                    config.sec_type = _infer_security_type(
                        config.symbol,
                        sec_type_hint,
                        merged_metadata,
                    )
                if _config_signature(existing_config) == _config_signature(config):
                    disable_requested = (
                        existing_config.enable_dom and not config.enable_dom
                    ) or (
                        existing_config.enable_ticker and not config.enable_ticker
                    ) or (
                        existing_config.enable_bars and not config.enable_bars
                    )
                    self._passive_configs.pop(subscription_id, None)
                    if disable_requested:
                        owners_to_assign = dict(owners)
                        plan_action = "replace"
                        existing_handle_to_stop = existing_handle
                        existing_stop_reason = "features_disabled"
                    else:
                        upgrade_handle = existing_handle
                        if config.enable_dom and not existing_config.enable_dom:
                            upgrade_features.append("dom")
                        if config.enable_ticker and not existing_config.enable_ticker:
                            upgrade_features.append("ticker")
                        if config.enable_bars and not existing_config.enable_bars:
                            upgrade_features.append("bars")
                        metadata_changed = not _metadata_equal(
                            existing_config.metadata, config.metadata
                        )
                        existing_handle.config = config
                        plan_action = "upgrade"
                        if (
                            not upgrade_features
                            and not owner_added
                            and not metadata_changed
                        ):
                            return SubscriptionUpsertResult(
                                subscription_id=subscription_id,
                                created_new_stream=False,
                            )
                else:
                    owners_existing = self._subscription_owners.pop(
                        subscription_id, {}
                    )
                    owners_to_assign = dict(owners_existing)
                    plan_action = "replace"
                    existing_handle_to_stop = existing_handle
                    existing_stop_reason = "configuration_changed"
            else:
                plan_action = "start"
                passive_record = self._passive_configs.pop(subscription_id, None)
                owners_to_assign = (
                    dict(passive_record.owners) if passive_record is not None else {}
                )
                owners_to_assign[owner_key] = owners_to_assign.get(owner_key, 0) + 1
                self._subscription_owners.pop(subscription_id, None)

        if plan_action == "upgrade" and upgrade_handle is not None:
            if "bars" in upgrade_features:
                await self._bootstrap_subscription(upgrade_handle)
                upgrade_handle.ensure_bar_stream_started()
            if "dom" in upgrade_features:
                upgrade_handle.ensure_dom_stream_started()
            if "ticker" in upgrade_features:
                upgrade_handle.ensure_ticker_stream_started()
            return SubscriptionUpsertResult(
                subscription_id=subscription_id,
                created_new_stream=False,
            )

        owners_to_assign = owners_to_assign or {owner_key: 1}
        contract = await self._resolve_contract(config)
        new_handle = _SubscriptionHandle(self, config, contract)

        handle_to_start: _SubscriptionHandle | None = None
        created_new_stream = False
        async with self._subscriptions_lock:
            current_handle = self._subscriptions.get(subscription_id)
            if plan_action == "replace":
                if current_handle is not existing_handle_to_stop:
                    active_owners = self._subscription_owners.setdefault(
                        subscription_id, {}
                    )
                    for owner, count in owners_to_assign.items():
                        active_owners[owner] = active_owners.get(owner, 0) + count
                else:
                    self._subscriptions[subscription_id] = new_handle
                    self._subscription_owners[subscription_id] = dict(owners_to_assign)
                    self._passive_configs.pop(subscription_id, None)
                    self._dom_processors.pop(subscription_id, None)
                    handle_to_start = new_handle
                    if existing_handle_to_stop is not None:
                        handles_to_stop.append((existing_handle_to_stop, existing_stop_reason))
            else:  # start
                if current_handle is None:
                    self._subscriptions[subscription_id] = new_handle
                    self._subscription_owners[subscription_id] = dict(owners_to_assign)
                    self._passive_configs.pop(subscription_id, None)
                    self._dom_processors.pop(subscription_id, None)
                    handle_to_start = new_handle
                else:
                    active_owners = self._subscription_owners.setdefault(
                        subscription_id, {}
                    )
                    for owner, count in owners_to_assign.items():
                        active_owners[owner] = active_owners.get(owner, 0) + count

        if replaced_subscription_id and replaced_subscription_id != subscription_id:
            async with self._state_lock:
                self._latest_dom.pop(replaced_subscription_id, None)
                self._latest_price.pop(replaced_subscription_id, None)
                self._latest_bar.pop(replaced_subscription_id, None)
                self._historical_bars.pop(replaced_subscription_id, None)
                self._dom_processors.pop(replaced_subscription_id, None)

        if handle_to_start is not None:
            await self._bootstrap_subscription(handle_to_start)
            await handle_to_start.start()
            created_new_stream = True

        for previous_handle, stop_reason in handles_to_stop:
            if previous_handle is not handle_to_start:
                await previous_handle.stop(reason=stop_reason)

        return SubscriptionUpsertResult(
            subscription_id=subscription_id,
            created_new_stream=created_new_stream,
        )

    async def remove_subscription(
        self, subscription_id: str, *, owner_id: str | None = None
    ) -> None:
        """Stop and remove a subscription for a specific owner."""

        owner_key = _normalise_owner_id(owner_id)
        handle_to_stop: _SubscriptionHandle | None = None
        stop_reason: str | None = None

        async with self._subscriptions_lock:
            handle = self._subscriptions.get(subscription_id)
            if handle is not None:
                owners = self._subscription_owners.setdefault(subscription_id, {})
                current = owners.get(owner_key, 0)
                if current > 1:
                    owners[owner_key] = current - 1
                    return
                owners.pop(owner_key, None)
                if owners:
                    return
                self._subscriptions.pop(subscription_id, None)
                self._subscription_owners.pop(subscription_id, None)
                self._dom_processors.pop(subscription_id, None)
                self._passive_configs[subscription_id] = _PassiveSubscriptionRecord(
                    config=handle.config, owners={}
                )
                handle_to_stop = handle
                stop_reason = f"owner_release:{owner_key}"
            else:
                passive = self._passive_configs.get(subscription_id)
                if passive is None:
                    raise SubscriptionNotFoundError(
                        f"subscription {subscription_id} not found"
                    )
                passive_count = passive.owners.get(owner_key, 0)
                if passive_count > 1:
                    passive.owners[owner_key] = passive_count - 1
                else:
                    passive.owners.pop(owner_key, None)
                return

        if handle_to_stop is None:
            return

        await handle_to_stop.stop(reason=stop_reason or "owner_release")
        async with self._state_lock:
            self._latest_dom.pop(subscription_id, None)
            self._latest_price.pop(subscription_id, None)
            self._latest_bar.pop(subscription_id, None)
            self._historical_bars.pop(subscription_id, None)
            self._dom_processors.pop(subscription_id, None)

    async def get_latest_dom(
        self,
        subscription_id: str,
        *,
        force_refresh: bool = False,
        depth_rows: int | None = None,
    ) -> Mapping[str, Any] | None:
        if not force_refresh:
            async with self._state_lock:
                return self._latest_dom.get(subscription_id)

        config, is_active = await self._get_subscription_config(subscription_id)
        if config is None or not config.symbol:
            raise RealTimeDataUnavailableError(
                f"Subscription {subscription_id} is not registered",
                reason="subscription_missing",
            )

        depth_override = depth_rows if depth_rows is not None else config.depth_rows
        return await self._fetch_dom_snapshot(
            config=config,
            is_active=is_active,
            symbol=config.symbol,
            sec_type=config.sec_type,
            exchange=config.exchange,
            currency=config.currency,
            local_symbol=config.local_symbol,
            depth_rows=depth_override,
        )

    async def get_latest_price(
        self,
        subscription_id: str,
        *,
        force_refresh: bool = False,
        snapshot: bool | None = None,
    ) -> Mapping[str, Any] | None:
        if not force_refresh:
            async with self._state_lock:
                return self._latest_price.get(subscription_id)

        config, is_active = await self._get_subscription_config(subscription_id)
        if config is None or not config.symbol:
            raise RealTimeDataUnavailableError(
                f"Subscription {subscription_id} is not registered",
                reason="subscription_missing",
            )

        snapshot_flag = snapshot if snapshot is not None else config.ticker_snapshot
        return await self._fetch_ticker_snapshot(
            config=config,
            is_active=is_active,
            symbol=config.symbol,
            sec_type=config.sec_type,
            exchange=config.exchange,
            currency=config.currency,
            local_symbol=config.local_symbol,
            snapshot=snapshot_flag,
        )

    async def get_latest_bar(
        self,
        subscription_id: str,
        *,
        force_refresh: bool = False,
    ) -> Mapping[str, Any] | None:
        if not force_refresh:
            async with self._state_lock:
                return self._latest_bar.get(subscription_id)

        config, is_active = await self._get_subscription_config(subscription_id)
        if config is None or not config.symbol:
            raise RealTimeDataUnavailableError(
                f"Subscription {subscription_id} is not registered",
                reason="subscription_missing",
            )

        return await self._fetch_bar_snapshot(
            config=config,
            is_active=is_active,
            symbol=config.symbol,
            sec_type=config.sec_type,
            exchange=config.exchange,
            currency=config.currency,
            local_symbol=config.local_symbol,
        )

    async def get_historical_bars(self, subscription_id: str) -> list[Mapping[str, Any]] | None:
        async with self._state_lock:
            history = self._historical_bars.get(subscription_id)
            return list(history) if history is not None else None

    async def _get_subscription_config(
        self, subscription_id: str
    ) -> tuple[MarketDataSubscription | None, bool]:
        async with self._subscriptions_lock:
            handle = self._subscriptions.get(subscription_id)
            if handle is not None:
                return handle.config, True
            record = self._passive_configs.get(subscription_id)
            if record is not None:
                return record.config, False
        return None, False

    async def _disable_dom_capability(self, subscription_id: str) -> None:
        async with self._subscriptions_lock:
            handle = self._subscriptions.get(subscription_id)
            if handle is not None:
                handle.config.enable_dom = False
            record = self._passive_configs.get(subscription_id)
            if record is not None:
                record.config.enable_dom = False

    async def get_latest_bar_by_symbol(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        ensure_snapshot: bool = True,
    ) -> Mapping[str, Any] | None:
        config: MarketDataSubscription | None = None
        is_active = False
        try:
            config, is_active = await self._resolve_subscription(
                symbol,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                local_symbol=local_symbol,
                require_active=False,
            )
        except SymbolSubscriptionNotFoundError:
            pass

        if config is not None and not ensure_snapshot:
            return await self.get_latest_bar(
                config.subscription_id, force_refresh=False
            )
        if not ensure_snapshot:
            return None
        if not symbol:
            raise RealTimeDataUnavailableError(
                "Symbol is required to fetch real-time bar data",
                reason="symbol_missing",
            )
        return await self._fetch_bar_snapshot(
            config=config,
            is_active=is_active,
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
        )

    async def get_latest_dom_by_symbol(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        ensure_snapshot: bool = True,
        depth_rows: int | None = None,
    ) -> Mapping[str, Any] | None:
        config: MarketDataSubscription | None = None
        is_active = False
        try:
            config, is_active = await self._resolve_subscription(
                symbol,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                local_symbol=local_symbol,
                require_active=False,
            )
        except SymbolSubscriptionNotFoundError:
            pass

        if config is not None and not ensure_snapshot:
            return await self.get_latest_dom(
                config.subscription_id,
                force_refresh=False,
                depth_rows=depth_rows,
            )
        if not ensure_snapshot:
            return None
        if not symbol:
            raise RealTimeDataUnavailableError(
                "Symbol is required to fetch real-time DOM data",
                reason="symbol_missing",
            )
        return await self._fetch_dom_snapshot(
            config=config,
            is_active=is_active,
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
            depth_rows=depth_rows,
        )

    async def get_latest_ticker_by_symbol(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        ensure_snapshot: bool = True,
        snapshot: bool = True,
    ) -> Mapping[str, Any] | None:
        config: MarketDataSubscription | None = None
        is_active = False
        try:
            config, is_active = await self._resolve_subscription(
                symbol,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                local_symbol=local_symbol,
                require_active=False,
            )
        except SymbolSubscriptionNotFoundError:
            pass

        if config is not None and not ensure_snapshot:
            return await self.get_latest_price(
                config.subscription_id,
                force_refresh=False,
                snapshot=snapshot,
            )
        if not ensure_snapshot:
            return None
        if not symbol:
            raise RealTimeDataUnavailableError(
                "Symbol is required to fetch real-time ticker data",
                reason="symbol_missing",
            )
        return await self._fetch_ticker_snapshot(
            config=config,
            is_active=is_active,
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
            snapshot=snapshot,
        )

    async def list_active(self) -> list[MarketDataSubscription]:
        async with self._subscriptions_lock:
            return [handle.config for handle in self._subscriptions.values()]

    async def resolve_active_subscription(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
    ) -> MarketDataSubscription:
        config, _ = await self._resolve_subscription(
            symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
            require_active=True,
        )
        return config

    async def _bootstrap_subscription(self, handle: _SubscriptionHandle) -> None:
        if not handle.config.enable_bars:
            async with self._state_lock:
                self._historical_bars.setdefault(handle.config.subscription_id, [])
            return

        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        end_time = datetime.now(UTC)
        duration = _parse_duration(handle.config.resolved_bar_duration(self.settings))
        start_time = end_time - duration

        local_bars = await self._load_cached_bars(handle, timeframe, start_time, end_time)
        existing_timestamps = {record["timestamp"] for record in local_bars}
        needs_backfill = _bars_require_backfill(
            [
                _parse_iso_timestamp(record["timestamp"])
                for record in local_bars
                if record.get("timestamp")
            ],
            start_time,
            end_time,
            timeframe,
        )

        new_bars: list[dict[str, Any]] = []
        if needs_backfill:
            client = await self._ensure_ib_client()
            contract = await handle.ensure_contract()
            try:
                fetched = await client.get_historical_data(
                    contract,
                    end_datetime="",
                    duration=handle.config.resolved_bar_duration(self.settings),
                    bar_size=handle.config.resolved_bar_size(self.settings),
                    what_to_show=handle.config.resolved_bar_what_to_show(self.settings),
                    use_rth=handle.config.resolved_bar_use_rth(self.settings),
                )
            except Exception:
                LOGGER.exception(
                    "Failed to fetch historical bars for %s",
                    handle.config.subscription_id,
                )
                fetched = []

            if fetched:
                for bar in fetched:
                    record = _bar_to_dict(bar)
                    timestamp = record["timestamp"]
                    if timestamp not in existing_timestamps:
                        existing_timestamps.add(timestamp)
                        new_bars.append(record)

        combined_bars = _merge_bar_history(local_bars, new_bars)
        normalization_context = self._normalization_context(handle.config)
        normalised_combined: list[dict[str, Any]] = []
        for record in combined_bars:
            normalised, _ = self._normalise_bar_values(
                handle.config,
                dict(record),
                context=normalization_context,
            )
            normalised_combined.append(normalised)

        async with self._state_lock:
            self._historical_bars[handle.config.subscription_id] = list(normalised_combined)
            if normalised_combined:
                latest = normalised_combined[-1]
                self._latest_bar[handle.config.subscription_id] = latest
                self._bar_watermarks[handle.config.subscription_id] = latest["timestamp"]
            else:
                self._latest_bar.pop(handle.config.subscription_id, None)
                self._bar_watermarks.pop(handle.config.subscription_id, None)

        if new_bars:
            await self._persist_bars(handle, new_bars)

        if combined_bars:
            payload = self._serialize_bar_snapshot(handle, combined_bars)
            await self._publish(handle.config.bar_channel_name(self.settings), payload)

    async def _ensure_ib_client(self) -> Any:
        client = self._ib_client
        if client is not None:
            return client
        if self._ib_client_factory is None:
            raise MarketDataServiceError("IB client factory is not configured")
        async with self._ib_lock:
            if self._ib_client is None:
                client = self._ib_client_factory()
                connect = getattr(client, "connect", None)
                if connect is None:
                    raise MarketDataServiceError(
                        "IB client factory returned object without connect()"
                    )
                await connect()
                self._ib_client = client
            else:
                client = self._ib_client
        assert client is not None
        return client

    async def _resolve_contract(self, config: MarketDataSubscription) -> Any:
        contract = config.contract
        if isinstance(contract, Contract) and getattr(contract, "conId", None):
            return contract

        result = self._contract_resolver(config)
        if inspect.isawaitable(result):
            contract_candidate = await result
        else:
            contract_candidate = result

        if contract_candidate is None:
            raise MarketDataServiceError(
                f"Contract resolver returned None for {config.subscription_id}"
            )

        if not isinstance(contract_candidate, Contract):
            raise MarketDataServiceError(
                "Contract resolver returned invalid payload for "
                f"{config.subscription_id}: {type(contract_candidate)!r}"
            )

        needs_qualification = not getattr(contract_candidate, "conId", None)
        if needs_qualification:
            client = await self._ensure_ib_client()
            qualifier = getattr(client, "qualify_contract", None)
            if qualifier is None:
                LOGGER.debug(
                    "IB client does not expose qualify_contract; using contract as-is for %s",
                    config.subscription_id,
                )
            else:
                candidates = _build_contract_qualification_candidates(contract_candidate)
                snapshots = [
                    _contract_debug_snapshot(candidate) for candidate in candidates
                ]
                resolved_contract: Contract | None = None
                last_exc: Exception | None = None

                for candidate, snapshot in zip(candidates, snapshots):
                    try:
                        qualified_payload = await qualifier(candidate)
                    except Exception as exc:
                        last_exc = exc
                        LOGGER.warning(
                            "Contract qualification attempt failed for %s: %s",
                            config.subscription_id,
                            exc,
                            exc_info=LOGGER.isEnabledFor(logging.DEBUG),
                            extra={
                                "event": "market_data.contract.qualification_attempt_failed",
                                "subscription_id": config.subscription_id,
                                "snapshot": snapshot,
                            },
                        )
                        continue

                    resolved_contract = _select_qualified_contract(qualified_payload)
                    if resolved_contract is not None:
                        contract_candidate = resolved_contract
                        break

                    payload_type = type(qualified_payload).__name__
                    LOGGER.warning(
                        "IB client returned no usable contract during qualification for %s (payload type=%s)",
                        config.subscription_id,
                        payload_type,
                        extra={
                            "event": "market_data.contract.qualification_empty",
                            "subscription_id": config.subscription_id,
                            "snapshot": snapshot,
                        },
                    )

                if resolved_contract is None:
                    LOGGER.error(
                        "Unable to qualify contract for %s; attempted payloads=%s",
                        config.subscription_id,
                        snapshots,
                        exc_info=LOGGER.isEnabledFor(logging.DEBUG),
                        extra={
                            "event": "market_data.contract.qualification_failure",
                            "subscription_id": config.subscription_id,
                            "snapshots": snapshots,
                        },
                    )
                    message = (
                        "Unable to qualify contract for "
                        f"{config.subscription_id}; IB did not return a conId"
                    )
                    if config.enable_dom or config.enable_ticker or config.enable_bars:
                        message += (
                            " (required for DOM/ticker/bar subscriptions)"
                        )
                    if last_exc is not None:
                        raise MarketDataServiceError(message) from last_exc
                    raise MarketDataServiceError(message)

        config.contract = contract_candidate
        return contract_candidate

    async def _handle_bar_update(self, handle: _SubscriptionHandle, bar: HistoricalBar) -> None:
        throttle = handle.config.bar_throttle(self.settings)
        if not self._should_publish(handle, "bar", throttle):
            return
        bar_dict = _bar_to_dict(bar)
        timestamp = bar_dict["timestamp"]
        watermark = self._bar_watermarks.get(handle.config.subscription_id)
        is_new_bar = watermark is None or (timestamp is not None and timestamp > watermark)
        bar_dict, context = self._normalise_bar_values(handle.config, bar_dict)
        payload = self._serialize_bar_update(handle, bar_dict, context=context)
        async with self._state_lock:
            self._latest_bar[handle.config.subscription_id] = dict(bar_dict)
            history = self._historical_bars.setdefault(handle.config.subscription_id, [])
            if history and history[-1].get("timestamp") == timestamp:
                history[-1] = dict(bar_dict)
            else:
                history.append(dict(bar_dict))
            self._bar_watermarks[handle.config.subscription_id] = timestamp
        if is_new_bar:
            await self._persist_bars(handle, [bar_dict])
        await self._publish(handle.config.bar_channel_name(self.settings), payload)

    async def _handle_dom_snapshot(self, handle: _SubscriptionHandle, snapshot: DOMSnapshot) -> None:
        throttle = handle.config.dom_throttle(self.settings)
        if not self._should_publish(handle, "dom", throttle):
            return
        payload = self._serialize_dom_snapshot(handle, snapshot)
        async with self._state_lock:
            self._latest_dom[handle.config.subscription_id] = payload
        await self._persist_dom(handle, payload)
        metrics = self._compute_dom_metrics(handle, payload)
        if metrics:
            await self._persist_dom_metrics(handle, metrics)
        await self._publish(handle.config.dom_channel_name(self.settings), payload)

    async def _handle_price_tick(self, handle: _SubscriptionHandle, tick: RealTimePrice) -> None:
        throttle = handle.config.price_throttle(self.settings)
        if not self._should_publish(handle, "ticker", throttle):
            return
        payload = self._serialize_price_tick(handle, tick)
        async with self._state_lock:
            self._latest_price[handle.config.subscription_id] = payload
        await self._publish(handle.config.ticker_channel_name(self.settings), payload)

    async def _resolve_subscription(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        require_active: bool,
    ) -> tuple[MarketDataSubscription, bool]:
        symbol_key = symbol.strip().upper()
        if not symbol_key:
            raise SymbolSubscriptionNotFoundError("symbol must not be empty")
        sec_type_key = sec_type.upper() if sec_type else None
        exchange_key = exchange.upper() if exchange else None
        currency_key = currency.upper() if currency else None
        local_symbol_key = local_symbol.upper() if local_symbol else None

        async with self._subscriptions_lock:
            active_matches: list[MarketDataSubscription] = []
            for handle in self._subscriptions.values():
                config = handle.config
                if _config_matches(
                    config,
                    symbol_key,
                    sec_type_key,
                    exchange_key,
                    currency_key,
                    local_symbol_key,
                ):
                    active_matches.append(config)

            if require_active:
                matches = active_matches
                active_flags = [True] * len(matches)
            else:
                passive_matches: list[MarketDataSubscription] = []
                for record in self._passive_configs.values():
                    config = record.config
                    if config.subscription_id in {
                        cfg.subscription_id for cfg in active_matches
                    }:
                        continue
                    if _config_matches(
                        config,
                        symbol_key,
                        sec_type_key,
                        exchange_key,
                        currency_key,
                        local_symbol_key,
                    ):
                        passive_matches.append(config)
                matches = [*active_matches, *passive_matches]
                active_flags = [True] * len(active_matches) + [False] * len(passive_matches)

        if not matches:
            raise SymbolSubscriptionNotFoundError(
                _format_not_found_message(
                    symbol_key,
                    sec_type_key,
                    exchange_key,
                    currency_key,
                    local_symbol_key,
                )
            )
        if len(matches) > 1:
            raise SymbolSubscriptionAmbiguousError(
                _format_ambiguous_message(
                    symbol_key,
                    sec_type_key,
                    exchange_key,
                    currency_key,
                    local_symbol_key,
                    [cfg.subscription_id for cfg in matches],
                )
            )
        return matches[0], active_flags[0]

    async def _fetch_bar_snapshot(
        self,
        *,
        config: MarketDataSubscription | None,
        is_active: bool,
        symbol: str,
        sec_type: str | None,
        exchange: str | None,
        currency: str | None,
        local_symbol: str | None,
    ) -> Mapping[str, Any] | None:
        snapshot_config = config or MarketDataSubscription(
            symbol=symbol,
            sec_type=sec_type or "STK",
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
            enable_bars=True,
            enable_dom=False,
            enable_ticker=False,
            keep_up_to_date=False,
        )
        contract = await self._resolve_contract(snapshot_config)
        client = await self._ensure_ib_client()
        try:
            bars = await client.get_historical_data(
                contract,
                end_datetime="",
                duration=snapshot_config.resolved_bar_duration(self.settings),
                bar_size=snapshot_config.resolved_bar_size(self.settings),
                what_to_show=snapshot_config.resolved_bar_what_to_show(self.settings),
                use_rth=snapshot_config.resolved_bar_use_rth(self.settings),
            )
        except Exception as exc:
            LOGGER.exception(
                "Failed to fetch historical bars for symbol lookup: %s",
                snapshot_config.subscription_id,
            )
            raise RealTimeDataUnavailableError(
                (
                    "Failed to fetch real-time bars from IB for "
                    f"{snapshot_config.symbol}"
                ),
                reason="ib_request_failed",
            ) from exc

        if not bars:
            placeholder = self._build_placeholder_snapshot(
                snapshot_config,
                kind="bar",
                reason="ib_no_data",
            )
            async with self._state_lock:
                self._historical_bars[snapshot_config.subscription_id] = []
                self._latest_bar[snapshot_config.subscription_id] = dict(placeholder)
            if not is_active:
                await self._store_passive_config(snapshot_config)
            return placeholder

        normalization_context = self._normalization_context(snapshot_config)
        bar_dicts: list[dict[str, Any]] = []
        for bar in bars:
            record = _bar_to_dict(bar)
            normalised, _ = self._normalise_bar_values(
                snapshot_config,
                record,
                context=normalization_context,
            )
            bar_dicts.append(normalised)
        latest = bar_dicts[-1]
        async with self._state_lock:
            self._historical_bars[snapshot_config.subscription_id] = [
                dict(record) for record in bar_dicts
            ]
            self._latest_bar[snapshot_config.subscription_id] = dict(latest)
        if not is_active:
            await self._store_passive_config(snapshot_config)
        return latest

    async def fetch_direct_bars(
        self,
        symbol: str,
        *,
        timeframe: str,
        start: datetime | None = None,
        end: datetime | None = None,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        use_rth: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch historical bars directly from IB without persisting them."""

        start_utc = _ensure_datetime(start)
        end_utc = _ensure_datetime(end) or datetime.now(UTC)
        if start_utc and end_utc < start_utc:
            raise MarketDataServiceError("end must be greater than or equal to start")

        timeframe_token = _normalise_query_timeframe(timeframe)
        fetch_start = start_utc or end_utc - _default_lookup_window(timeframe_token)

        try:
            config, _ = await self._resolve_subscription(
                symbol,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                local_symbol=local_symbol,
                require_active=False,
            )
        except SymbolSubscriptionError as exc:
            raise MarketDataServiceError(str(exc)) from exc

        contract = await self._resolve_contract(config)
        client = await self._ensure_ib_client()

        duration = _duration_from_bounds(fetch_start, end_utc)
        bar_size = _timeframe_to_ib_bar_size(timeframe_token)
        end_stamp = _format_ib_timestamp(end_utc)
        use_regular_trading_hours = (
            config.resolved_bar_use_rth(self.settings)
            if use_rth is None
            else use_rth
        )

        try:
            bars = await client.get_historical_data(
                contract,
                end_datetime=end_stamp,
                duration=duration,
                bar_size=bar_size,
                what_to_show=config.resolved_bar_what_to_show(self.settings),
                use_rth=use_regular_trading_hours,
            )
        except Exception as exc:  # pragma: no cover - network failures
            raise MarketDataServiceError("Failed to fetch historical bars from IB") from exc

        filtered: list[dict[str, Any]] = []
        for bar in bars:
            timestamp = _ensure_datetime(getattr(bar, "time", None))
            if timestamp is None:
                continue
            if start_utc and timestamp < start_utc:
                continue
            if timestamp > end_utc:
                continue
            record = _bar_to_dict(bar)
            record["symbol"] = symbol
            filtered.append(record)

        filtered.sort(key=lambda item: item["timestamp"])
        normalization_context = self._normalization_context(config)
        for record in filtered:
            self._normalise_bar_values(
                config,
                record,
                context=normalization_context,
            )
        return filtered

    async def _fetch_dom_snapshot(
        self,
        *,
        config: MarketDataSubscription | None,
        is_active: bool,
        symbol: str,
        sec_type: str | None,
        exchange: str | None,
        currency: str | None,
        local_symbol: str | None,
        depth_rows: int | None,
    ) -> Mapping[str, Any] | None:
        snapshot_config = config or MarketDataSubscription(
            symbol=symbol,
            sec_type=sec_type or "STK",
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
            enable_dom=True,
            enable_ticker=False,
            enable_bars=False,
            depth_rows=depth_rows,
        )
        if depth_rows is not None and snapshot_config.depth_rows != depth_rows:
            snapshot_config.depth_rows = depth_rows
        contract = await self._resolve_contract(snapshot_config)
        client = await self._ensure_ib_client()
        try:
            async with aclosing(
                client.stream_market_depth(
                    contract,
                    depth=snapshot_config.depth_rows
                    or self.settings.default_depth_rows,
                )
            ) as stream:
                try:
                    snapshot = await stream.__anext__()
                except StopAsyncIteration:
                    snapshot = None
        except IBMarketDataError as exc:
            unsupported_detail = _detect_dom_unsupported(exc)
            if unsupported_detail:
                LOGGER.warning(
                    "Depth snapshot unsupported for %s (%s): %s",
                    snapshot_config.subscription_id,
                    snapshot_config.symbol,
                    unsupported_detail,
                )
                placeholder = self._build_placeholder_snapshot(
                    snapshot_config,
                    kind="dom",
                    reason="ib_dom_unsupported",
                )
                async with self._state_lock:
                    self._latest_dom[snapshot_config.subscription_id] = dict(
                        placeholder
                    )
                snapshot_config.enable_dom = False
                await self._disable_dom_capability(snapshot_config.subscription_id)
                if not is_active:
                    await self._store_passive_config(snapshot_config)
                return placeholder
            LOGGER.exception(
                "Failed to fetch DOM snapshot for symbol lookup: %s",
                snapshot_config.subscription_id,
            )
            raise RealTimeDataUnavailableError(
                f"Failed to fetch DOM snapshot from IB for {snapshot_config.symbol}",
                reason="ib_request_failed",
            ) from exc
        except Exception as exc:
            LOGGER.exception(
                "Failed to fetch DOM snapshot for symbol lookup: %s",
                snapshot_config.subscription_id,
            )
            raise RealTimeDataUnavailableError(
                f"Failed to fetch DOM snapshot from IB for {snapshot_config.symbol}",
                reason="ib_request_failed",
            ) from exc

        if snapshot is None:
            placeholder = self._build_placeholder_snapshot(
                snapshot_config,
                kind="dom",
                reason="ib_no_data",
            )
            async with self._state_lock:
                self._latest_dom[snapshot_config.subscription_id] = dict(placeholder)
            if not is_active:
                await self._store_passive_config(snapshot_config)
            return placeholder

        payload = self._serialize_dom_snapshot(
            _SubscriptionHandle(self, snapshot_config, contract),
            snapshot,
        )
        async with self._state_lock:
            self._latest_dom[snapshot_config.subscription_id] = payload
        if not is_active:
            await self._store_passive_config(snapshot_config)
        return payload

    async def _fetch_ticker_snapshot(
        self,
        *,
        config: MarketDataSubscription | None,
        is_active: bool,
        symbol: str,
        sec_type: str | None,
        exchange: str | None,
        currency: str | None,
        local_symbol: str | None,
        snapshot: bool,
    ) -> Mapping[str, Any] | None:
        snapshot_config = config or MarketDataSubscription(
            symbol=symbol,
            sec_type=sec_type or "STK",
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
            enable_ticker=True,
            enable_dom=False,
            enable_bars=False,
            ticker_snapshot=snapshot,
        )
        if snapshot is not None:
            snapshot_config.ticker_snapshot = snapshot
        contract = await self._resolve_contract(snapshot_config)
        contract_snapshot = _contract_debug_snapshot(contract)
        log_extra = {
            "subscription_id": snapshot_config.subscription_id,
            "symbol": snapshot_config.symbol,
            "sec_type": snapshot_config.sec_type,
            "exchange": snapshot_config.exchange,
            "currency": snapshot_config.currency,
            "local_symbol": snapshot_config.local_symbol,
            "snapshot_request": snapshot_config.ticker_snapshot,
            "is_active_subscription": is_active,
            "contract": contract_snapshot,
        }
        LOGGER.debug(
            "Starting IB ticker snapshot request",
            extra=log_extra,
        )
        client = await self._ensure_ib_client()
        async with aclosing(
            client.stream_real_time_price(
                contract,
                snapshot=snapshot_config.ticker_snapshot,
            )
        ) as stream:
            try:
                tick = await stream.__anext__()
            except StopAsyncIteration:
                LOGGER.warning(
                    "IB returned no ticker data for snapshot request",
                    extra=log_extra,
                )
                tick = None
            except Exception as exc:
                LOGGER.exception(
                    "Failed to fetch ticker snapshot for symbol",
                    extra=log_extra,
                )
                raise RealTimeDataUnavailableError(
                    f"Failed to fetch ticker snapshot from IB for {snapshot_config.symbol}",
                    reason="ib_request_failed",
                ) from exc

        if tick is None:
            LOGGER.warning(
                "IB returned empty ticker payload for snapshot request",
                extra=log_extra,
            )
            placeholder = self._build_placeholder_snapshot(
                snapshot_config,
                kind="ticker",
                reason="ib_no_data",
            )
            async with self._state_lock:
                self._latest_price[snapshot_config.subscription_id] = dict(placeholder)
            if not is_active:
                await self._store_passive_config(snapshot_config)
            return placeholder

        payload = self._serialize_price_tick(
            _SubscriptionHandle(self, snapshot_config, contract),
            tick,
        )
        async with self._state_lock:
            self._latest_price[snapshot_config.subscription_id] = payload
        if not is_active:
            await self._store_passive_config(snapshot_config)
        return payload

    def _build_placeholder_snapshot(
        self,
        config: MarketDataSubscription,
        *,
        kind: str,
        reason: str,
    ) -> dict[str, Any]:
        base: dict[str, Any] = {
            "subscription_id": config.subscription_id,
            "symbol": config.symbol,
            "sec_type": config.sec_type,
            "exchange": config.exchange,
            "currency": config.currency,
            "local_symbol": config.local_symbol,
            "status": "no_data",
            "reason": reason,
        }
        if kind == "bar":
            base.update(
                {
                    "timestamp": None,
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": None,
                    "volume": None,
                }
            )
        elif kind == "dom":
            depth = config.depth_rows or self.settings.default_depth_rows
            base.update(
                {
                    "timestamp": None,
                    "depth": depth,
                    "bids": [],
                    "asks": [],
                }
            )
        elif kind == "ticker":
            base.update(
                {
                    "timestamp": None,
                    "bid": None,
                    "ask": None,
                    "last": None,
                    "close": None,
                    "bid_size": None,
                    "ask_size": None,
                    "last_size": None,
                    "mid_price": None,
                    "spread": None,
                    "open": None,
                    "high": None,
                    "low": None,
                    "volume": None,
                }
            )
        return base

    async def _store_passive_config(self, config: MarketDataSubscription) -> None:
        async with self._subscriptions_lock:
            if config.subscription_id in self._subscriptions:
                return
            owners = dict(self._subscription_owners.get(config.subscription_id, {}))
            self._passive_configs[config.subscription_id] = _PassiveSubscriptionRecord(
                config=config, owners=owners
            )

    def _default_contract_factory(self, config: MarketDataSubscription) -> Any:
        if config.contract is not None:
            return config.contract

        metadata_input = config.metadata or {}
        metadata = metadata_input if isinstance(metadata_input, Mapping) else {}

        symbol = (config.symbol or "").upper()
        inferred_sec_type = _infer_security_type(symbol, config.sec_type, metadata)
        config.sec_type = inferred_sec_type

        def metadata_value(*keys: str) -> Any | None:
            for key in keys:
                if key in metadata and metadata[key] is not None:
                    return metadata[key]
            return None

        sec_type = inferred_sec_type

        con_id_raw = metadata_value("con_id", "conId")
        if isinstance(con_id_raw, str):
            con_id_raw = con_id_raw.strip() or None
        con_id_value: int | str | None = None
        if con_id_raw is not None:
            try:
                con_id_value = int(con_id_raw) if isinstance(con_id_raw, int) else int(str(con_id_raw))
            except (TypeError, ValueError):
                con_id_value = str(con_id_raw)

        exchange_value = (
            config.exchange
            or metadata_value("exchange")
            or self._default_exchange_for(sec_type)
        )
        exchange = _string_upper(exchange_value) or ""

        currency_value = (
            config.currency
            or metadata_value("currency")
            or self._default_currency_for(sec_type)
        )
        currency = _string_upper(currency_value) or ""

        local_symbol = config.local_symbol or metadata_value("local_symbol", "localSymbol")
        if isinstance(local_symbol, str):
            local_symbol = local_symbol.upper()
        else:
            local_symbol = None

        if sec_type == "FUT" and local_symbol:
            simplified_local = re.sub(r"\s+", "", local_symbol)
            simplified_symbol = re.sub(r"\s+", "", symbol)
            if simplified_local == simplified_symbol or not any(char.isdigit() for char in simplified_local):
                local_symbol = None

        primary_exchange = metadata_value("primary_exchange", "primaryExchange")
        primary_exchange = primary_exchange.upper() if isinstance(primary_exchange, str) else None

        trading_class = metadata_value("trading_class", "tradingClass")
        trading_class = trading_class.upper() if isinstance(trading_class, str) else None

        multiplier = metadata_value("multiplier")
        multiplier = str(multiplier) if multiplier is not None else None

        expiry = metadata_value(
            "lastTradeDateOrContractMonth",
            "expiry",
            "last_trade_date",
            "lastTradeDate",
            "contract_month",
            "contractMonth",
        )
        expiry = str(expiry) if expiry is not None else ""

        if sec_type == "FUT" and not expiry:
            expiry = _infer_future_expiry(
                symbol,
                metadata,
                local_symbol=local_symbol,
            )

        strike_value = metadata_value("strike")
        try:
            strike = float(strike_value) if strike_value is not None else 0.0
        except (TypeError, ValueError):
            strike = 0.0

        right = metadata_value("right")
        right = right.upper() if isinstance(right, str) else ""

        include_expired_value = metadata_value("include_expired", "includeExpired")
        if isinstance(include_expired_value, str):
            lowered = include_expired_value.strip().lower()
            include_expired = lowered in {"1", "true", "yes", "y"}
        else:
            include_expired = bool(include_expired_value) if include_expired_value is not None else None

        sec_id_type = metadata_value("sec_id_type", "secIdType")
        sec_id = metadata_value("sec_id", "secId")

        builder_exchange = exchange
        default_future_exchange: str | None = None
        if sec_type == "FUT":
            default_future_exchange = self._default_exchange_for("FUT")
            if isinstance(default_future_exchange, str):
                default_future_exchange = default_future_exchange.upper()
        if (
            sec_type == "FUT"
            and exchange == "SMART"
            and default_future_exchange
        ):
            builder_exchange = default_future_exchange.upper()
            if (
                primary_exchange is None
                and builder_exchange.upper() == exchange
            ):
                primary_exchange = exchange
        if sec_type == "FUT":
            normalised_exchange = _normalise_index_future_exchange(symbol, builder_exchange)
            if primary_exchange is None or normalised_exchange == builder_exchange:
                builder_exchange = normalised_exchange

        config.exchange = builder_exchange or None
        config.currency = currency or None
        config.local_symbol = local_symbol or None

        if con_id_value is not None:
            contract = Contract()
            contract.conId = con_id_value
            if symbol:
                contract.symbol = symbol
            if sec_type:
                contract.secType = sec_type
            if builder_exchange:
                contract.exchange = builder_exchange
            if currency:
                contract.currency = currency
            if local_symbol:
                contract.localSymbol = local_symbol
            if primary_exchange:
                contract.primaryExchange = primary_exchange
            if expiry:
                contract.lastTradeDateOrContractMonth = expiry
            if multiplier:
                contract.multiplier = multiplier
            if trading_class:
                contract.tradingClass = trading_class
            if include_expired is not None:
                contract.includeExpired = include_expired  # type: ignore[attr-defined]
            if sec_id_type:
                contract.secIdType = sec_id_type  # type: ignore[attr-defined]
            if sec_id:
                contract.secId = sec_id  # type: ignore[attr-defined]
            return contract

        builder_kwargs: dict[str, Any] = {}
        if currency:
            builder_kwargs["currency"] = currency
        if primary_exchange:
            builder_kwargs["primaryExchange"] = primary_exchange
        if local_symbol:
            builder_kwargs["localSymbol"] = local_symbol
        if trading_class:
            builder_kwargs["tradingClass"] = trading_class
        if multiplier:
            builder_kwargs["multiplier"] = multiplier
        if include_expired is not None:
            builder_kwargs["includeExpired"] = include_expired

        if sec_type == "STK":
            return Stock(symbol, exchange=builder_exchange, **builder_kwargs)

        if sec_type in {"CASH", "FX"}:
            return Forex(symbol, exchange=builder_exchange or "IDEALPRO", **builder_kwargs)

        if sec_type == "FUT":
            return Future(
                symbol=symbol,
                lastTradeDateOrContractMonth=expiry,
                exchange=builder_exchange,
                **builder_kwargs,
            )

        if sec_type in {"OPT", "IOPT"}:
            return Option(
                symbol=symbol,
                lastTradeDateOrContractMonth=expiry,
                strike=strike,
                right=right,
                exchange=builder_exchange,
                **builder_kwargs,
            )

        if sec_type in {"FOP", "FUTOPT"}:
            return FuturesOption(
                symbol=symbol,
                lastTradeDateOrContractMonth=expiry,
                strike=strike,
                right=right,
                exchange=builder_exchange,
                **builder_kwargs,
            )

        if sec_type == "CFD":
            return CFD(symbol, exchange=builder_exchange, **builder_kwargs)

        if sec_type in {"IND", "INDEX"}:
            return Index(symbol, exchange=builder_exchange, **builder_kwargs)

        if sec_type == "CMDTY":
            return Commodity(symbol, exchange=builder_exchange, **builder_kwargs)

        if sec_type == "BOND" and sec_id_type and sec_id:
            bond_kwargs = dict(builder_kwargs)
            if builder_exchange:
                bond_kwargs.setdefault("exchange", builder_exchange)
            return Bond(secIdType=sec_id_type, secId=sec_id, **bond_kwargs)

        if sec_type == "CRYPTO":
            return Crypto(symbol, exchange=builder_exchange, **builder_kwargs)

        # Fall back to a generic contract when the security type is not recognised.
        contract = Contract()
        contract.symbol = symbol
        contract.secType = sec_type
        if builder_exchange:
            contract.exchange = builder_exchange
        if currency:
            contract.currency = currency
        if local_symbol:
            contract.localSymbol = local_symbol
        if primary_exchange:
            contract.primaryExchange = primary_exchange
        if expiry:
            contract.lastTradeDateOrContractMonth = expiry
        if multiplier:
            contract.multiplier = multiplier
        if trading_class:
            contract.tradingClass = trading_class
        if include_expired is not None:
            contract.includeExpired = include_expired  # type: ignore[attr-defined]
        if sec_id_type:
            contract.secIdType = sec_id_type  # type: ignore[attr-defined]
        if sec_id:
            contract.secId = sec_id  # type: ignore[attr-defined]
        return contract

    def _default_exchange_for(self, sec_type: str) -> str | None:
        sec_type_upper = sec_type.upper()
        if sec_type_upper == "STK":
            return self.settings.default_stock_exchange
        if sec_type_upper == "FUT":
            return self.settings.default_future_exchange or self.settings.default_stock_exchange
        if sec_type_upper in {"IND", "INDEX"}:
            return self.settings.default_index_exchange or self.settings.default_stock_exchange
        if sec_type_upper in {"CASH", "FX"}:
            return self.settings.default_forex_exchange
        return self.settings.default_stock_exchange

    def _default_currency_for(self, sec_type: str) -> str | None:
        sec_type_upper = sec_type.upper()
        if sec_type_upper == "STK":
            return self.settings.default_stock_currency
        if sec_type_upper == "FUT":
            return self.settings.default_future_currency or self.settings.default_stock_currency
        if sec_type_upper in {"IND", "INDEX"}:
            return self.settings.default_index_currency or self.settings.default_stock_currency
        if sec_type_upper in {"CASH", "FX"}:
            return self.settings.default_forex_currency
        return self.settings.default_stock_currency

    def _normalization_context(
        self,
        config: MarketDataSubscription,
        metadata: Mapping[str, Any] | None = None,
    ) -> PriceNormalizationContext:
        metadata = metadata or {}
        return self._price_normalizer.resolve(
            config.symbol,
            config.sec_type,
            metadata,
        )

    @staticmethod
    def _strip_price_annotations(metadata: dict[str, Any]) -> None:
        metadata.pop("price_scale", None)
        metadata.pop("price_scale_source", None)

    @staticmethod
    def _attach_price_annotations(
        metadata: dict[str, Any], context: PriceNormalizationContext
    ) -> None:
        metadata["price_scale"] = context.scale
        metadata["price_scale_source"] = context.source

    def _normalise_bar_values(
        self,
        config: MarketDataSubscription,
        record: dict[str, Any],
        *,
        context: PriceNormalizationContext | None = None,
    ) -> tuple[dict[str, Any], PriceNormalizationContext]:
        ctx = context or self._normalization_context(config)
        for field in ("open", "high", "low", "close", "wap"):
            value = record.get(field)
            if value is None:
                continue
            normalised = ctx.apply(value)
            if normalised is not None:
                record[field] = normalised
        return record, ctx

    @staticmethod
    def _export_bar(record: Mapping[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in record.items()}


    async def _persist_bars(
        self, handle: _SubscriptionHandle, bars: Iterable[Mapping[str, Any]]
    ) -> None:
        if self._persistence is None:
            return
        await self._ensure_persistence_started()
        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        try:
            await self._persistence.enqueue_bars(handle.config, bars, timeframe=timeframe)
        except Exception:
            LOGGER.exception(
                "Failed to enqueue bar payload for persistence on %s",
                handle.config.subscription_id,
            )
            raise

    async def _load_cached_bars(
        self,
        handle: _SubscriptionHandle,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        provider = self._historical_provider
        if provider is None:
            return []
        try:
            records = await provider.fetch_bars(
                handle.config.symbol, timeframe, start=start, end=end
            )
        except DataUnavailableError:
            return []
        except Exception:
            LOGGER.exception(
                "Failed to load cached bars for %s", handle.config.subscription_id
            )
            return []

        normalised: list[dict[str, Any]] = []
        for record in records:
            converted = _normalise_cached_bar(record)
            if converted is not None:
                normalised.append(converted)
        normalised.sort(key=lambda item: item.get("timestamp", ""))
        return normalised

    async def _persist_dom(
        self, handle: _SubscriptionHandle, payload: Mapping[str, Any]
    ) -> None:
        if self._persistence is None:
            return
        await self._ensure_persistence_started()
        try:
            await self._persistence.enqueue_dom(handle.config, payload)
        except Exception:
            LOGGER.exception(
                "Failed to enqueue DOM snapshot for persistence on %s",
                handle.config.subscription_id,
            )
            raise

    async def _persist_dom_metrics(
        self, handle: _SubscriptionHandle, metrics: Mapping[str, Any]
    ) -> None:
        if self._persistence is None:
            return
        await self._ensure_persistence_started()
        try:
            await self._persistence.enqueue_dom_metrics(handle.config, metrics)
        except Exception:
            LOGGER.exception(
                "Failed to enqueue DOM metrics for persistence on %s",
                handle.config.subscription_id,
            )
            raise

    async def _ensure_persistence_started(self) -> None:
        worker = self._persistence
        if worker is None or self._persistence_started:
            return
        async with self._persistence_lock:
            worker = self._persistence
            if worker is None or self._persistence_started:
                return
            await worker.start()
            self._persistence_started = True

    def _compute_dom_metrics(
        self, handle: _SubscriptionHandle, payload: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        processor = self._dom_processors.get(handle.config.subscription_id)
        if processor is None:
            processor = DOMAnalyticsProcessor()
            self._dom_processors[handle.config.subscription_id] = processor
        metrics = processor.update(payload)
        if not metrics:
            return None
        enriched = dict(metrics)
        enriched.setdefault("timestamp", payload.get("timestamp"))
        enriched.setdefault("symbol", handle.config.symbol)
        enriched.setdefault("subscription_id", handle.config.subscription_id)
        enriched.setdefault("sec_type", handle.config.sec_type)
        return enriched

    async def _publish(self, channel: str, payload: Mapping[str, Any]) -> None:
        if self._publisher is None:
            return
        try:
            LOGGER.debug(
                "Publishing %s payload to %s (symbol=%s)",
                payload.get("subscription_id"),
                channel,
                payload.get("symbol"),
            )
            await self._publisher.publish(channel, payload)
        except Exception:  # pragma: no cover - runtime publish failure
            LOGGER.exception("Failed to publish market data payload to %s", channel)

    def _should_publish(self, handle: _SubscriptionHandle, kind: str, throttle: float) -> bool:
        if throttle <= 0:
            return True
        now = asyncio.get_running_loop().time()
        if kind == "dom":
            last = handle.last_dom_monotonic
            if now - last >= throttle:
                handle.last_dom_monotonic = now
                return True
            return False
        if kind == "bar":
            last = handle.last_bar_monotonic
            if now - last >= throttle:
                handle.last_bar_monotonic = now
                return True
            return False
        last = handle.last_ticker_monotonic
        if now - last >= throttle:
            handle.last_ticker_monotonic = now
            return True
        return False

    def _serialize_dom_snapshot(
        self, handle: _SubscriptionHandle, snapshot: DOMSnapshot
    ) -> Mapping[str, Any]:
        bids = [_dom_level_to_dict(level) for level in snapshot.bids]
        asks = [_dom_level_to_dict(level) for level in snapshot.asks]
        metadata = dict(handle.config.metadata or {})
        self._strip_price_annotations(metadata)
        context = self._normalization_context(handle.config, metadata)
        self._attach_price_annotations(metadata, context)
        for collection in (bids, asks):
            for level in collection:
                price = level.get("price")
                normalised = context.apply(price)
                if normalised is not None:
                    level["price"] = normalised

        best_bid = bids[0] if bids else None
        best_ask = asks[0] if asks else None
        mid_price = _compute_mid_price(best_bid, best_ask)
        spread = _compute_spread(best_bid, best_ask)
        total_bid = sum(level["size"] for level in bids)
        total_ask = sum(level["size"] for level in asks)
        payload = {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "timestamp": _to_iso(snapshot.timestamp),
            "depth": max(len(bids), len(asks)),
            "bids": bids,
            "asks": asks,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "mid_price": mid_price,
            "spread": spread,
            "total_bid_size": total_bid,
            "total_ask_size": total_ask,
            "metadata": metadata,
            "exchanges": [dict(exchange) for exchange in snapshot.exchanges],
        }
        payload["price_scale"] = context.scale
        payload["price_scale_source"] = context.source
        return payload

    def _serialize_price_tick(
        self, handle: _SubscriptionHandle, tick: RealTimePrice
    ) -> Mapping[str, Any]:
        metadata = dict(handle.config.metadata or {})
        self._strip_price_annotations(metadata)
        context = self._normalization_context(handle.config, metadata)
        self._attach_price_annotations(metadata, context)

        bid = context.apply(tick.bid)
        ask = context.apply(tick.ask)
        last = context.apply(tick.last)
        close = context.apply(tick.close)
        open_price = context.apply(tick.open)
        high = context.apply(tick.high)
        low = context.apply(tick.low)
        mid_price = _compute_mid_value(bid, ask)

        best_bid = _maybe_price_dict(bid, tick.bid_size)
        best_ask = _maybe_price_dict(ask, tick.ask_size)
        spread = _compute_spread(best_bid, best_ask)
        payload = {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "timestamp": _to_iso(tick.timestamp),
            "bid": bid,
            "ask": ask,
            "last": last,
            "last_size": tick.last_size,
            "close": close,
            "bid_size": tick.bid_size,
            "ask_size": tick.ask_size,
            "open": open_price,
            "high": high,
            "low": low,
            "volume": tick.volume,
            "mid_price": mid_price,
            "spread": spread,
            "metadata": metadata,
        }
        payload["price_scale"] = context.scale
        payload["price_scale_source"] = context.source
        return payload

    def _serialize_bar_snapshot(
        self, handle: _SubscriptionHandle, bars: list[Mapping[str, Any]]
    ) -> Mapping[str, Any]:
        metadata = dict(handle.config.metadata or {})
        self._strip_price_annotations(metadata)
        context = self._normalization_context(handle.config, metadata)
        bar_payload = [self._export_bar(record) for record in bars]
        self._attach_price_annotations(metadata, context)
        return {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "timeframe": handle.config.resolved_bar_timeframe(self.settings),
            "bar_size": handle.config.resolved_bar_size(self.settings),
            "duration": handle.config.resolved_bar_duration(self.settings),
            "bars": bar_payload,
            "is_snapshot": True,
            "metadata": metadata,
        }

    def _serialize_bar_update(
        self,
        handle: _SubscriptionHandle,
        bar: Mapping[str, Any],
        *,
        context: PriceNormalizationContext | None = None,
    ) -> Mapping[str, Any]:
        metadata = dict(handle.config.metadata or {})
        self._strip_price_annotations(metadata)
        ctx = context or self._normalization_context(handle.config, metadata)
        bar_payload = self._export_bar(bar)
        self._attach_price_annotations(metadata, ctx)
        payload = {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "timeframe": handle.config.resolved_bar_timeframe(self.settings),
            "bar_size": handle.config.resolved_bar_size(self.settings),
            "duration": handle.config.resolved_bar_duration(self.settings),
            "bar": bar_payload,
            "is_snapshot": False,
            "metadata": metadata,
        }
        payload["price_scale"] = ctx.scale
        payload["price_scale_source"] = ctx.source
        return payload


def _dom_level_to_dict(level: DOMLevel) -> dict[str, Any]:
    return {
        "price": float(level.price),
        "size": float(level.size),
        "market_maker": level.market_maker,
        "position": int(level.position),
    }


def _compute_mid_price(best_bid: Mapping[str, Any] | None, best_ask: Mapping[str, Any] | None) -> float | None:
    bid = best_bid.get("price") if best_bid else None
    ask = best_ask.get("price") if best_ask else None
    return _compute_mid_value(bid, ask)


def _compute_mid_value(bid: float | None, ask: float | None) -> float | None:
    if bid is None and ask is None:
        return None
    if bid is None:
        return float(ask)
    if ask is None:
        return float(bid)
    return (float(bid) + float(ask)) / 2.0


def _compute_spread(best_bid: Mapping[str, Any] | None, best_ask: Mapping[str, Any] | None) -> float | None:
    bid = best_bid.get("price") if best_bid else None
    ask = best_ask.get("price") if best_ask else None
    if bid is None or ask is None:
        return None
    return float(ask) - float(bid)


def _maybe_price_dict(value: float | None, size: float | None = None) -> Mapping[str, Any] | None:
    if value is None:
        return None
    payload: dict[str, Any] = {"price": float(value)}
    if size is not None:
        payload["size"] = float(size)
    return payload


def _ensure_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


_TIMEFRAME_TOKEN = re.compile(r"^(?:bar_)?(?P<value>\d+)(?P<unit>[smhdwSMHDW])$")


def _normalise_query_timeframe(value: str) -> str:
    match = _TIMEFRAME_TOKEN.match(value.strip())
    if not match:
        raise MarketDataServiceError(
            (
                f"Unsupported timeframe '{value}'. Use tokens such as '1s', '5m', or include "
                "the 'bar_' prefix."
            )
        )
    return f"bar_{match.group('value')}{match.group('unit').lower()}"


def _default_lookup_window(timeframe: str) -> timedelta:
    match = _TIMEFRAME_TOKEN.match(timeframe)
    if not match:
        return timedelta(days=7)
    unit = match.group("unit").lower()
    windows = {
        "s": timedelta(hours=6),
        "m": timedelta(days=2),
        "h": timedelta(days=14),
        "d": timedelta(days=90),
        "w": timedelta(days=180),
    }
    return windows.get(unit, timedelta(days=7))


def _duration_from_bounds(start: datetime, end: datetime) -> str:
    if end < start:
        raise MarketDataServiceError("end must be greater than or equal to start")
    total_seconds = max(int((end - start).total_seconds()), 1)
    if total_seconds <= 86400:
        return f"{total_seconds} S"
    if total_seconds <= 7 * 86400:
        days = math.ceil(total_seconds / 86400)
        return f"{days} D"
    if total_seconds <= 30 * 86400:
        weeks = math.ceil(total_seconds / (7 * 86400))
        return f"{weeks} W"
    if total_seconds <= 365 * 86400:
        months = math.ceil(total_seconds / (30 * 86400))
        return f"{months} M"
    years = math.ceil(total_seconds / (365 * 86400))
    return f"{years} Y"


def _timeframe_to_ib_bar_size(timeframe: str) -> str:
    match = _TIMEFRAME_TOKEN.match(timeframe)
    if not match:
        raise MarketDataServiceError(f"Unsupported timeframe '{timeframe}'")
    value = int(match.group("value"))
    unit = match.group("unit").lower()
    if unit == "s":
        singular, plural = "sec", "secs"
    elif unit == "m":
        singular, plural = "min", "mins"
    elif unit == "h":
        singular, plural = "hour", "hours"
    elif unit == "d":
        singular, plural = "day", "days"
    elif unit == "w":
        singular, plural = "week", "weeks"
    else:
        raise MarketDataServiceError(f"Unsupported timeframe unit '{unit}'")
    suffix = singular if value == 1 else plural
    return f"{value} {suffix}"


def _format_ib_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    else:
        value = value.astimezone(UTC)
    return value.strftime("%Y%m%d-%H:%M:%S")


def _to_iso(timestamp: datetime) -> str:
    return timestamp.isoformat()


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            LOGGER.debug("Invalid ISO timestamp encountered: %s", value)
            return None
    return None


def _bar_to_dict(bar: HistoricalBar) -> dict[str, Any]:
    return {
        "timestamp": _to_iso(bar.time),
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
        "volume": float(bar.volume),
        "wap": float(bar.wap) if bar.wap is not None else None,
        "count": int(bar.count) if bar.count is not None else None,
}


_DURATION_PATTERN = re.compile(r"^\s*(?P<value>\d+)\s*(?P<unit>[A-Za-z]+)\s*$")


def _parse_duration(raw: str | None) -> timedelta:
    if not raw:
        return timedelta(days=1)
    match = _DURATION_PATTERN.match(raw)
    if not match:
        LOGGER.debug("Unsupported IB duration format: %s", raw)
        return timedelta(days=1)
    value = int(match.group("value"))
    unit_key = match.group("unit").lower()
    unit_map = {
        "s": 1,
        "sec": 1,
        "secs": 1,
        "second": 1,
        "seconds": 1,
        "m": 60,
        "min": 60,
        "mins": 60,
        "minute": 60,
        "minutes": 60,
        "h": 3600,
        "hr": 3600,
        "hrs": 3600,
        "hour": 3600,
        "hours": 3600,
        "d": 86400,
        "day": 86400,
        "days": 86400,
        "w": 604800,
        "week": 604800,
        "weeks": 604800,
    }
    seconds = unit_map.get(unit_key)
    if seconds is None:
        LOGGER.debug("Unsupported IB duration unit: %s", raw)
        return timedelta(days=1)
    return timedelta(seconds=value * seconds)


_TIMEFRAME_REGEX = re.compile(r"^bar_(?P<value>\d+)(?P<unit>[smhdw])$", re.IGNORECASE)


def _timeframe_interval(timeframe: str) -> timedelta:
    match = _TIMEFRAME_REGEX.match(timeframe.strip())
    if not match:
        return timedelta(seconds=1)
    value = int(match.group("value"))
    unit = match.group("unit").lower()
    factors = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
    }
    seconds = factors.get(unit, 1) * max(1, value)
    return timedelta(seconds=seconds)


def _bars_require_backfill(
    timestamps: list[datetime | None],
    start: datetime,
    end: datetime,
    timeframe: str,
) -> bool:
    filtered = [ts for ts in timestamps if ts is not None]
    if not filtered:
        return True
    filtered.sort()
    interval = _timeframe_interval(timeframe)
    tolerance = interval * 2 if interval > timedelta(0) else timedelta(seconds=2)

    first = filtered[0]
    if first - start > tolerance:
        return True
    last = filtered[-1]
    if end - last > tolerance:
        return True
    previous = first
    for current in filtered[1:]:
        if current - previous > tolerance:
            return True
        previous = current
    return False


def _merge_bar_history(
    local_bars: list[Mapping[str, Any]],
    new_bars: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for sequence in (local_bars, new_bars):
        for record in sequence:
            timestamp = record.get("timestamp")
            if not timestamp:
                continue
            merged[str(timestamp)] = dict(record)
    return [merged[key] for key in sorted(merged)]


def _normalise_cached_bar(record: Mapping[str, Any]) -> dict[str, Any] | None:
    timestamp = record.get("timestamp")
    if isinstance(timestamp, datetime):
        timestamp_str = timestamp.isoformat()
    elif isinstance(timestamp, str):
        timestamp_str = timestamp
    else:
        return None

    return {
        "timestamp": timestamp_str,
        "open": float(record.get("open", 0.0)),
        "high": float(record.get("high", 0.0)),
        "low": float(record.get("low", 0.0)),
        "close": float(record.get("close", 0.0)),
        "volume": float(record.get("volume", 0.0)),
        "wap": record.get("wap"),
        "count": record.get("count"),
    }


def _config_matches(
    config: MarketDataSubscription,
    symbol: str,
    sec_type: str | None,
    exchange: str | None,
    currency: str | None,
    local_symbol: str | None,
) -> bool:
    if config.symbol.upper() != symbol:
        return False
    if sec_type is not None and config.sec_type != sec_type:
        return False
    if exchange is not None and (config.exchange or None) != exchange:
        return False
    if currency is not None and (config.currency or None) != currency:
        return False
    if local_symbol is not None and (config.local_symbol.upper() if config.local_symbol else None) != local_symbol:
        return False
    return True


def _format_not_found_message(
    symbol: str,
    sec_type: str | None,
    exchange: str | None,
    currency: str | None,
    local_symbol: str | None,
) -> str:
    qualifiers = _format_qualifiers(sec_type, exchange, currency, local_symbol)
    if qualifiers:
        return f"No subscription matches symbol {symbol}{qualifiers}"
    return f"No subscription matches symbol {symbol}"


def _format_ambiguous_message(
    symbol: str,
    sec_type: str | None,
    exchange: str | None,
    currency: str | None,
    local_symbol: str | None,
    matches: list[str],
) -> str:
    qualifiers = _format_qualifiers(sec_type, exchange, currency, local_symbol)
    hint = ", ".join(sorted(matches))
    if qualifiers:
        return (
            f"Multiple subscriptions match symbol {symbol}{qualifiers}; "
            "please specify exchange/currency/local_symbol. Matches: "
            f"{hint}"
        )
    return (
        f"Multiple subscriptions match symbol {symbol}; "
        "please specify exchange/currency/local_symbol. Matches: "
        f"{hint}"
    )


def _format_qualifiers(
    sec_type: str | None,
    exchange: str | None,
    currency: str | None,
    local_symbol: str | None,
) -> str:
    parts: list[str] = []
    if sec_type:
        parts.append(f"sec_type={sec_type}")
    if exchange:
        parts.append(f"exchange={exchange}")
    if currency:
        parts.append(f"currency={currency}")
    if local_symbol:
        parts.append(f"local_symbol={local_symbol}")
    if not parts:
        return ""
    return " (" + ", ".join(parts) + ")"
