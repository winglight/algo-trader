"""Market Data subscription orchestration built on top of IB client streams."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import inspect
from collections import deque
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from contextlib import AsyncExitStack, suppress, aclosing, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
import math
from pathlib import Path
import random
from time import monotonic
import re
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

import httpx
from algo_trader_broker_sdk.errors import BrokerError, is_transport_failure
from ati_shared_sdk.common.broker.instrument_query import BrokerContract as Contract, contract_descriptor
from ati_shared_sdk.common.broker.instrument_factory import BrokerContractFactory

from ati_shared_sdk.common.market_history_bounds import (
    intraday_history_request_bounds, historical_bar_is_complete,
)
from .daily_sessions import (
    DailySession, aggregate_paxos_days, is_paxos_daily, native_daily_session,
    paxos_daily_session, paxos_native_day_is_closed,
)
from ati_shared_sdk.common.runtime_control import invoke_runtime_action
from ati_shared_sdk.common.broker import (
    BrokerCapabilityError,
    BrokerConnectionError,
    BrokerClientSupervisor,
    BrokerRunnerClient,
    DOMLevel,
    DOMSnapshot,
    HistoricalBar,
    RealTimePrice,
)
IBMarketDataError = BrokerCapabilityError
from ati_shared_sdk.common.broker.contracts import (
    ContractDefaults,
    ContractParams,
    FUTURE_EXCHANGE_FALLBACKS,
    FUTURE_SYMBOL_CODE_PATTERN,
    INDEX_FUTURE_DEFAULT_EXCHANGES,
    INDEX_FUTURE_EXCHANGE_OVERRIDES,
    INDEX_FUTURE_ROOTS,
    INDEX_FUTURE_SYMBOLS,
    infer_security_type,
    normalize_contract_local_symbol,
    normalize_index_future_exchange,
    resolve_index_future_root,
)
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.redis_client.serialization import deserialize_message, serialize_message
from .config import (
    MarketDataServiceSettings,
    MarketDataSubscription,
    _coerce_supported_bar_timeframe,
)
from .builtin_indicators import BuiltInIndicatorEngine
from .dom_metrics import DOMAnalyticsProcessor, cme_session_id
from .pricing import PriceNormalizationContext, PriceNormalizer
from .storage import DataUnavailableError, HistoricalDataProvider
from ati_shared_sdk.common.market_data.aggregation import (
    floor_timestamp,
    normalize_interval_token,
    resolve_interval_spec,
)
from ati_shared_sdk.common.market_hours import is_market_open, next_market_open
from ati_shared_sdk.common.market_data.equity_calendar import EQUITY_LEGACY_ETH, equity_eth_profile
from ati_shared_sdk.common.schemas import InstrumentRefV1
from .persistence import ParquetPersistenceWorker
from .perpetual import PerpetualMarketDataCache, PerpetualMarketDataError
from ati_shared_sdk.common.market_data.history_chunks import (
    is_index_future_symbol,
    iter_chunk_ranges,
    iter_future_chunk_ranges,
)

LOGGER = logging.getLogger(__name__)

_INDEX_FUTURE_SYMBOLS: frozenset[str] = frozenset(INDEX_FUTURE_SYMBOLS)
_INDEX_FUTURE_DEFAULT_EXCHANGES: dict[str, str] = dict(INDEX_FUTURE_DEFAULT_EXCHANGES)
_INDEX_FUTURE_EXCHANGE_OVERRIDES: dict[str, str | None] = dict(INDEX_FUTURE_EXCHANGE_OVERRIDES)
_INDEX_FUTURE_ROOTS: tuple[str, ...] = tuple(INDEX_FUTURE_ROOTS)
_FUTURE_EXCHANGE_FALLBACKS: dict[str, tuple[str, ...]] = dict(FUTURE_EXCHANGE_FALLBACKS)
_FUTURE_SYMBOL_CODE_PATTERN = FUTURE_SYMBOL_CODE_PATTERN
_DEFAULT_OWNER_ID = "__default__"
_RECOVERY_STATE_PATH = Path("logs/market_data_service.recovery_state.json")
_SYSTEM_NOTIFICATION_REDIS_KEY = "notifications:system"
_SYSTEM_NOTIFICATION_EVENT_CHANNEL = "notifications"
_SYSTEM_NOTIFICATION_TTL_SECONDS = 24 * 60 * 60
_SYSTEM_NOTIFICATION_MAX_SIZE = 500
_LATEST_PRICE_BAR_TIMEFRAME = "bar_5s"
_LATEST_PRICE_SNAPSHOT_TIMEOUT_SECONDS = 15.0
_LATEST_PRICE_HISTORY_TIMEOUT_SECONDS = 8.0
_PRICE_ENTITLEMENT_ERROR_CODE = "broker_market_data_not_subscribed"
_PRICE_ENTITLEMENT_MAX_CONTRACTS = 1024


class _CachedPriceEntitlementError(BrokerCapabilityError):
    """A new local subscription encountered a known broker rejection."""


@dataclass(slots=True)
class _CompetingLiveSessionState:
    subscription_id: str
    symbol: str
    stream: str
    first_seen_at: datetime
    last_seen_at: datetime
    error_count: int = 0
    last_error: str | None = None


@dataclass(slots=True)
class _RecoveryAttemptState:
    last_service_restart_requested_at: datetime | None = None
    last_service_restart_reason: str | None = None
    service_restart_pending_escalation: bool = False
    service_restart_confirmed: bool = False
    last_ib_restart_requested_at: datetime | None = None
    last_ib_restart_reason: str | None = None
    last_broker_runner_restart_requested_at: datetime | None = None
    last_broker_runner_restart_reason: str | None = None


@dataclass(slots=True, frozen=True)
class _LiveRequestKey:
    stream: str
    symbol: str
    timeframe: str | None = None


@dataclass(slots=True)
class _LiveRequestClaim:
    condition: asyncio.Condition
    active_count: int = 0


def _resolve_bar_interval_metadata(
    *,
    timeframe: str | None,
    bar_size: str | None,
    timestamp: Any,
) -> tuple[str | None, int | None, datetime | None, datetime | None]:
    interval_token = normalize_interval_token(timeframe) or normalize_interval_token(
        bar_size
    )
    if not interval_token:
        return None, None, None, None

    try:
        interval_spec = resolve_interval_spec(interval_token)
    except ValueError:
        return interval_token, None, None, None

    interval_seconds = max(int(interval_spec.seconds), 1)
    parsed_timestamp = _parse_iso_timestamp(timestamp)
    if parsed_timestamp is None:
        return interval_token, interval_seconds, None, None

    start_ts = floor_timestamp(parsed_timestamp, interval_seconds)
    end_ts = start_ts + timedelta(seconds=interval_seconds)
    return interval_token, interval_seconds, start_ts, end_ts


def _normalise_owner_id(owner_id: str | None) -> str:
    if isinstance(owner_id, str):
        token = owner_id.strip()
        if token:
            return token
    return _DEFAULT_OWNER_ID


def _restart_reason_family(reason: str | None) -> str | None:
    token = _normalise_string(reason)
    if token in {
        "stream_restart_exhausted",
        "persistent_stream_stale",
        "ib_healthcheck_failure",
    }:
        return "ib_market_data_recovery"
    return None


def _metadata_equal(left: Mapping[str, Any] | None, right: Mapping[str, Any] | None) -> bool:
    if left is None or right is None:
        return left == right
    return dict(left) == dict(right)


def _clone_owner_state_map(
    owners: Mapping[str, SubscriptionFeatureState] | None,
) -> dict[str, SubscriptionFeatureState]:
    if not owners:
        return {}
    return {owner: state.clone() for owner, state in owners.items()}


def _merge_owner_maps(
    *owner_maps: Mapping[str, SubscriptionFeatureState] | None,
) -> dict[str, SubscriptionFeatureState]:
    merged: dict[str, SubscriptionFeatureState] = {}
    for mapping in owner_maps:
        if not mapping:
            continue
        for owner, state in mapping.items():
            target = merged.setdefault(owner, SubscriptionFeatureState())
            target.extend(state)
    return merged


def _aggregate_feature_flags(
    owners: Mapping[str, SubscriptionFeatureState],
) -> tuple[bool, bool, bool, bool]:
    dom_required = any(state.dom > 0 for state in owners.values())
    ticker_required = any(state.ticker > 0 for state in owners.values())
    latest_price_required = any(state.latest_price > 0 for state in owners.values())
    bars_required = any(state.bars > 0 for state in owners.values())
    return dom_required, ticker_required, latest_price_required, bars_required


def _collect_stream_subscribers(
    owners: Mapping[str, SubscriptionFeatureState],
    feature_attr: str,
    stream_key: str,
) -> tuple[list[dict[str, Any]], int]:
    subscribers: list[dict[str, Any]] = []
    total_references = 0
    for owner_id, state in owners.items():
        stream_attachments: list[dict[str, Any]] = []
        for attachment in state._references:
            if not getattr(attachment, feature_attr):
                continue
            stream_attachments.append(
                {
                    "owner_id": attachment.owner_id,
                    "name": attachment.name,
                    "source": attachment.source,
                    "subscribed_at": _serialize_datetime(attachment.subscribed_at),
                    "last_seen_at": _serialize_datetime(attachment.last_seen_at),
                    "pushed_at": _serialize_datetime(attachment.pushed_at),
                        "features": {
                            "dom": bool(attachment.enable_dom),
                            "ticker": bool(attachment.enable_ticker),
                            "latest_price": bool(attachment.enable_latest_price),
                            "bars": bool(attachment.enable_bars),
                        },
                    "metadata": dict(attachment.metadata),
                }
            )
        if not stream_attachments:
            continue
        reference_count = len(stream_attachments)
        total_references += reference_count
        latest_attachment = stream_attachments[-1]
        latest_subscribed_at = max(
            (
                value
                for value in (
                    _parse_iso_timestamp(attachment.get("subscribed_at"))
                    for attachment in stream_attachments
                )
                if value is not None
            ),
            default=None,
        )
        latest_pushed_at = max(
            (
                value
                for value in (
                    _parse_iso_timestamp(attachment.get("pushed_at"))
                    for attachment in stream_attachments
                )
                if value is not None
            ),
            default=None,
        )
        metadata_union: dict[str, Any] = {}
        for metadata in state.metadata_items():
            metadata_union.update(metadata)
        resolved_source = None
        for attachment in reversed(stream_attachments):
            candidate = _normalise_string(attachment.get("source"))
            if candidate:
                resolved_source = candidate
                break
        subscriber_entry: dict[str, Any] = {
            "owner_id": owner_id,
            "name": latest_attachment.get("name"),
            "reference_count": reference_count,
            "subscribed_at": _serialize_datetime(latest_subscribed_at),
            "pushed_at": _serialize_datetime(latest_pushed_at),
                "features": {
                    "dom": bool(state.dom),
                    "ticker": bool(state.ticker),
                    "latest_price": bool(state.latest_price),
                    "bars": bool(state.bars),
                },
            "attachments": stream_attachments,
        }
        if resolved_source:
            subscriber_entry["source"] = resolved_source
            metadata_union.setdefault("source", resolved_source)
        if metadata_union:
            subscriber_entry["metadata"] = metadata_union
        if stream_key == "bars":
            timeframe_value = _normalise_string(
                metadata_union.get("timeframe")
                if isinstance(metadata_union, Mapping)
                else None
            ) or _normalise_string(
                metadata_union.get("bar_timeframe")
                if isinstance(metadata_union, Mapping)
                else None
            )
            if timeframe_value:
                subscriber_entry["timeframe"] = timeframe_value
            LOGGER.debug(
                "Bars subscriber timeframe resolved",
                extra={
                    "event": "market.subscription.bar_subscriber.timeframe",
                    "owner_id": owner_id,
                    "source": subscriber_entry.get("source"),
                    "timeframe": timeframe_value,
                },
            )
        subscribers.append(subscriber_entry)
    return subscribers, total_references


def _aggregate_owner_metadata(
    handle: "_SubscriptionHandle | None",
    owners: Mapping[str, SubscriptionFeatureState],
) -> dict[str, Any]:
    streams: dict[str, Any] = {}
    stream_specs = (
        ("bars", "bar_request_id", "enable_bars"),
        ("dom", "dom_request_id", "enable_dom"),
        ("latest_price", "ticker_request_id", "enable_latest_price"),
        ("ticker", "ticker_request_id", "enable_ticker"),
    )
    config = getattr(handle, "config", None) if handle else None
    for stream_key, request_attr, feature_attr in stream_specs:
        subscribers, total_references = _collect_stream_subscribers(
            owners, feature_attr, stream_key
        )
        request_id = getattr(handle, request_attr, None) if handle else None
        enabled: bool | None = None
        if config is not None:
            try:
                value = getattr(config, feature_attr)
            except AttributeError:
                value = None
            if value is not None:
                enabled = bool(value)
        block: dict[str, Any] = {
            "request_id": request_id,
            "enabled": enabled,
            "owner_count": len(subscribers),
            "subscribers": subscribers,
        }
        if total_references:
            block["total_references"] = total_references
        streams[stream_key] = block
    return streams


def _flatten_subscription_metadata(
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not metadata:
        return {}
    flattened: dict[str, Any] = {}
    for key, value in metadata.items():
        if (
            key in {"dom", "ticker", "latest_price", "bars"}
            and isinstance(value, Mapping)
            and "subscribers" in value
        ):
            subscribers = value.get("subscribers", [])
            if isinstance(subscribers, Iterable):
                for entry in subscribers:
                    if not isinstance(entry, Mapping):
                        continue
                    entry_metadata = entry.get("metadata")
                    if isinstance(entry_metadata, Mapping):
                        flattened.update(entry_metadata)
                    attachments = entry.get("attachments")
                    if isinstance(attachments, Iterable):
                        for attachment in attachments:
                            if not isinstance(attachment, Mapping):
                                continue
                            attachment_source = _normalise_string(
                                attachment.get("source")
                            )
                            if attachment_source:
                                flattened["source"] = attachment_source
                            attachment_metadata = attachment.get("metadata")
                            if isinstance(attachment_metadata, Mapping):
                                flattened.update(attachment_metadata)
            continue
        if isinstance(value, Mapping):
            flattened[key] = dict(value)
        else:
            flattened[key] = value
    return flattened


def _subscription_contract_hint(config: MarketDataSubscription) -> Contract | None:
    """Recover a specific native identity without applying generic venue defaults."""
    if _is_default_index_future_root_config(config):
        # Root subscriptions deliberately rediscover the current front month.
        return None
    metadata = _flatten_subscription_metadata(config.metadata)
    descriptor = contract_descriptor(config.contract)
    identity = metadata.get("contractIdentity")
    fields = dict(descriptor) if descriptor is not None else (
        dict(identity) if isinstance(identity, Mapping) else {}
    )
    aliases = {
        "secType": ("sec_type",),
        "localSymbol": ("local_symbol",),
        "conId": ("contractId", "contract_id", "con_id"),
        "tradingClass": ("trading_class",),
        "lastTradeDateOrContractMonth": ("expiry", "last_trade_date", "contractMonth", "contract_month"),
        "primaryExchange": ("primary_exchange",),
    }
    if not fields:
        for key, names in aliases.items():
            for name in (key, *names):
                if metadata.get(name) not in (None, ""):
                    fields[key] = metadata[name]
                    break
        if not config.local_symbol and not any(fields.get(key) for key in (
            "conId", "localSymbol", "lastTradeDateOrContractMonth", "tradingClass"
        )):
            return None
    for key, names in aliases.items():
        if fields.get(key) in (None, ""):
            for name in names:
                if fields.get(name) not in (None, ""):
                    fields[key] = fields[name]
                    break
    for key, value in (
        ("symbol", config.symbol),
        ("secType", infer_security_type(config.symbol, config.sec_type, metadata)),
        ("exchange", config.exchange), ("currency", config.currency),
        ("localSymbol", config.local_symbol),
    ):
        if fields.get(key) in (None, "") and value not in (None, ""):
            fields[key] = value
    return Contract(fields)


def _serialize_datetime(value: datetime | str | int | float | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        timestamp = value if value.tzinfo else value.replace(tzinfo=UTC)
        return timestamp.astimezone(UTC).isoformat()
    if isinstance(value, (int, float)):
        seconds = float(value)
        if abs(seconds) > 1_000_000_000_000:
            seconds /= 1000.0
        return datetime.fromtimestamp(seconds, tz=UTC).isoformat()
    if isinstance(value, str):
        token = value.strip()
        return token or None
    return None


def _recovery_attempt_state_to_dict(state: _RecoveryAttemptState) -> dict[str, Any]:
    return {
        "last_service_restart_requested_at": _serialize_datetime(
            state.last_service_restart_requested_at
        ),
        "last_service_restart_reason": state.last_service_restart_reason,
        "service_restart_pending_escalation": bool(
            state.service_restart_pending_escalation
        ),
        "service_restart_confirmed": bool(state.service_restart_confirmed),
        "last_ib_restart_requested_at": _serialize_datetime(
            state.last_ib_restart_requested_at
        ),
        "last_ib_restart_reason": state.last_ib_restart_reason,
        "last_broker_runner_restart_requested_at": _serialize_datetime(
            state.last_broker_runner_restart_requested_at
        ),
        "last_broker_runner_restart_reason": state.last_broker_runner_restart_reason,
    }


def _derive_owner_name(
    owner_id: str, metadata: Mapping[str, Any] | None
) -> str | None:
    if metadata:
        for key in ("name", "display_name", "owner_name", "ownerId", "owner_id"):
            candidate = metadata.get(key)
            normalised = _normalise_string(candidate)
            if normalised:
                return normalised
    owner_token = _normalise_string(owner_id)
    return owner_token


def _derive_attachment_source(
    owner_id: str,
    metadata: Mapping[str, Any] | None,
    name: str | None = None,
) -> str | None:
    if metadata:
        for key in ("source", "strategy_id", "strategyId", "strategyID"):
            candidate = metadata.get(key)
            normalised = _normalise_string(candidate)
            if normalised:
                return normalised
    name_token = _normalise_string(name)
    if name_token:
        return name_token
    return None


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
    for fname in fields:
        value = getattr(contract, fname, None)
        if value not in (None, ""):
            snapshot[fname] = value
    return snapshot


def _is_default_index_future_root_config(config: MarketDataSubscription) -> bool:
    symbol = str(config.symbol or "").strip().upper()
    if not symbol or symbol not in INDEX_FUTURE_SYMBOLS:
        return False
    return normalize_contract_local_symbol(config.local_symbol) is None


def _strip_stale_index_future_contract_metadata(
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    cleaned = dict(metadata or {})
    for key in (
        "localSymbol",
        "local_symbol",
        "ibLocalSymbol",
        "ib_local_symbol",
        "conId",
        "con_id",
        "expiry",
        "lastTradeDateOrContractMonth",
        "lastTradeDate",
        "last_trade_date",
        "contractMonth",
        "contract_month",
    ):
        cleaned.pop(key, None)
    return cleaned


def _option_reference_price_from_snapshot(snapshot: Mapping[str, Any] | None) -> float | None:
    if not isinstance(snapshot, Mapping):
        return None
    for key in ("last", "markPrice", "midpoint", "close", "bid", "ask"):
        value = snapshot.get(key)
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            return float(value)
    return None


def _parse_option_expiry(value: str) -> date | None:
    token = str(value or "").strip()
    if not token:
        return None
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(token, fmt).date()
        except ValueError:
            continue
    return None


def _calculate_dte_days(expiry: str) -> int | None:
    parsed = _parse_option_expiry(expiry)
    if parsed is None:
        return None
    return max((parsed - datetime.now(UTC).date()).days, 0)


def _normalize_option_rights(value: str | None) -> tuple[str, ...]:
    token = _string_upper(value)
    if token in {"C", "CALL"}:
        return ("C",)
    if token in {"P", "PUT"}:
        return ("P",)
    return ("C", "P")


def _select_option_parameter_entry(
    items: Sequence[Mapping[str, Any]],
    *,
    preferred_exchange: str | None,
) -> Mapping[str, Any]:
    normalized_exchange = _string_upper(preferred_exchange)
    ranked = sorted(
        items,
        key=lambda item: (
            0 if normalized_exchange and _string_upper(item.get("exchange")) == normalized_exchange else 1,
            -len(list(item.get("expirations") or [])),
            -len(list(item.get("strikes") or [])),
        ),
    )
    return ranked[0]


def _select_option_expirations(
    expirations: Sequence[str],
    *,
    target_dte_days: int,
    min_dte_days: int,
    max_dte_days: int,
) -> list[str]:
    ranked: list[tuple[int, str]] = []
    for expiry in expirations:
        dte = _calculate_dte_days(expiry)
        if dte is None:
            continue
        if dte < min_dte_days or dte > max_dte_days:
            continue
        ranked.append((abs(dte - target_dte_days), expiry))
    ranked.sort(key=lambda item: item[0])
    if ranked:
        return [ranked[0][1]]

    fallback: list[tuple[int, str]] = []
    for expiry in expirations:
        dte = _calculate_dte_days(expiry)
        if dte is None:
            continue
        fallback.append((abs(dte - target_dte_days), expiry))
    fallback.sort(key=lambda item: item[0])
    return [fallback[0][1]] if fallback else []


def _select_nearby_strikes(
    strikes: Sequence[float],
    *,
    reference_price: float | None,
    count: int,
) -> list[float]:
    if not strikes:
        return []
    unique = sorted(set(float(item) for item in strikes if math.isfinite(float(item))))
    if not unique:
        return []
    if reference_price is None:
        midpoint_index = len(unique) // 2
        start = max(0, midpoint_index - count)
        end = min(len(unique), midpoint_index + count + 1)
        return unique[start:end]
    ranked = sorted(unique, key=lambda item: abs(item - reference_price))
    chosen = sorted(ranked[: max(1, (count * 2) + 1)])
    return chosen


def _bounded_timeout(value: float | None, *, fallback: float, minimum: float, maximum: float) -> float:
    try:
        numeric = float(value or 0.0)
    except (TypeError, ValueError):
        numeric = 0.0
    if numeric <= 0:
        numeric = fallback
    return max(minimum, min(maximum, numeric))


def _option_snapshot_has_signal(snapshot: Mapping[str, Any] | None) -> bool:
    if not isinstance(snapshot, Mapping):
        return False
    direct_fields = (
        snapshot.get("bid"),
        snapshot.get("ask"),
        snapshot.get("last"),
        snapshot.get("close"),
        snapshot.get("markPrice"),
        snapshot.get("volume"),
        snapshot.get("callOpenInterest"),
        snapshot.get("putOpenInterest"),
        snapshot.get("impliedVolatility"),
    )
    if any(value is not None for value in direct_fields):
        return True
    model_greeks = snapshot.get("modelGreeks")
    if isinstance(model_greeks, Mapping):
        return any(value is not None for value in model_greeks.values())
    return False


def _infer_security_type(
    symbol: str, sec_type: str | None, metadata: Mapping[str, Any]
) -> str:
    return infer_security_type(symbol, sec_type, metadata)


def _detect_dom_unsupported(exc: BaseException) -> str | None:
    if isinstance(exc, BrokerCapabilityError) and exc.code == "dom_not_supported":
        return str(exc)
    markers = (
        "dom_not_supported",
        "Error 10092",
        "Error 10089",
        "deep market data is not supported",
        "Error 309",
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


def _is_non_retryable_broker_capability(exc: BaseException) -> bool:
    """Return true for stable adapter capability rejections.

    These errors describe the selected adapter contract, not a temporary
    connection failure. Retrying them creates an error loop and can exhaust
    upstream websocket/session limits.
    """

    if not isinstance(exc, BrokerCapabilityError):
        return False
    code = str(getattr(exc, "code", "") or "").strip().lower()
    return code == "unsupported_broker_capability" or code.endswith("_not_supported")


def _derive_latest_price_from_ticker_payload(
    payload: Mapping[str, Any],
) -> tuple[float | None, str | None]:
    candidates: tuple[tuple[str, str], ...] = (
        ("last", "last"),
        ("mid_price", "mid"),
        ("close", "close"),
        ("bid", "bid"),
        ("ask", "ask"),
    )
    for field, source in candidates:
        value = payload.get(field)
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            return float(value), source
    return None, None


def _build_latest_price_payload(
    payload: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    price, price_source = _derive_latest_price_from_ticker_payload(payload)
    metadata = payload.get("metadata")
    metadata_dict = dict(metadata) if isinstance(metadata, Mapping) else None
    result: dict[str, Any] = {
        "status": payload.get("status", "ok"),
        "reason": payload.get("reason"),
        "subscription_id": payload.get("subscription_id"),
        "symbol": payload.get("symbol"),
        "sec_type": payload.get("sec_type"),
        "exchange": payload.get("exchange"),
        "currency": payload.get("currency"),
        "local_symbol": payload.get("local_symbol") or payload.get("localSymbol"),
        "contract_id": payload.get("contract_id") or payload.get("con_id"),
        "timestamp": payload.get("timestamp"),
        "observed_at": (observed_at or datetime.now(UTC)).isoformat(),
        "price": price,
        "price_source": price_source,
        "bid": payload.get("bid"),
        "ask": payload.get("ask"),
        "last": payload.get("last"),
        "close": payload.get("close"),
        "mid_price": payload.get("mid_price"),
        "spread": payload.get("spread"),
        "open": payload.get("open"),
        "high": payload.get("high"),
        "low": payload.get("low"),
        "volume": payload.get("volume"),
        "metadata": metadata_dict,
    }
    return result


def _build_latest_price_payload_from_bar(
    payload: Mapping[str, Any],
    *,
    observed_at: datetime | None = None,
    subscription_id: str | None = None,
) -> dict[str, Any]:
    bar_payload = payload.get("bar")
    bar = bar_payload if isinstance(bar_payload, Mapping) else payload
    close = bar.get("close")
    price = (
        float(close) if isinstance(close, (int, float)) and math.isfinite(float(close)) else None
    )
    metadata = payload.get("metadata")
    metadata_dict = dict(metadata) if isinstance(metadata, Mapping) else {}
    timeframe = payload.get("timeframe")
    interval = payload.get("interval")
    if timeframe is not None:
        metadata_dict.setdefault("timeframe", timeframe)
    if interval is not None:
        metadata_dict.setdefault("interval", interval)
    source_interval = normalize_interval_token(str(interval or timeframe or "5s")) or "5s"
    result: dict[str, Any] = {
        "status": payload.get("status", "ok"),
        "reason": payload.get("reason"),
        "subscription_id": subscription_id or payload.get("subscription_id"),
        "symbol": payload.get("symbol"),
        "sec_type": payload.get("sec_type"),
        "exchange": payload.get("exchange"),
        "currency": payload.get("currency"),
        "local_symbol": payload.get("local_symbol") or payload.get("localSymbol"),
        "contract_id": payload.get("contract_id") or payload.get("con_id"),
        "timestamp": bar.get("end") or bar.get("timestamp") or payload.get("timestamp"),
        # Preserve the interval boundaries.  Risk evaluation must know
        # whether a completed bar straddled the position entry; using only
        # the bar close timestamp makes a 19:00:00-19:00:05 bar look entirely
        # post-entry when the fill happened at 19:00:03.
        "start": bar.get("start") or bar.get("timestamp"),
        "end": bar.get("end"),
        "observed_at": (observed_at or datetime.now(UTC)).isoformat(),
        "price": price,
        "price_source": f"bar_close_{source_interval}" if price is not None else None,
        "bid": None,
        "ask": None,
        "last": price,
        "close": price,
        "mid_price": None,
        "spread": None,
        "open": bar.get("open"),
        "high": bar.get("high"),
        "low": bar.get("low"),
        "volume": bar.get("volume"),
        "metadata": metadata_dict or None,
    }
    return result


def _latest_price_bar_config(config: MarketDataSubscription) -> MarketDataSubscription:
    metadata = dict(config.metadata or {})
    metadata.setdefault("latest_price_source", "bar_close_5s")
    return replace(
        config,
        enable_bars=True,
        enable_ticker=False,
        bar_timeframe=_LATEST_PRICE_BAR_TIMEFRAME,
        bar_duration="1800 S",
        keep_up_to_date=True,
        metadata=metadata,
    )


def _latest_price_latency_snapshot(
    payload: Mapping[str, Any] | None,
    *,
    now: datetime,
) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {
            "observed_at": None,
            "source_timestamp": None,
            "freshness_seconds": None,
            "source_lag_seconds": None,
        }

    observed_at = _parse_iso_timestamp(payload.get("observed_at"))
    source_timestamp = _parse_iso_timestamp(payload.get("timestamp"))
    freshness_seconds = (
        max(0.0, (now - observed_at).total_seconds()) if observed_at is not None else None
    )
    source_lag_seconds = None
    if observed_at is not None and source_timestamp is not None:
        source_lag_seconds = max(0.0, (observed_at - source_timestamp).total_seconds())
    return {
        "observed_at": _serialize_datetime(observed_at),
        "source_timestamp": _serialize_datetime(source_timestamp),
        "freshness_seconds": round(freshness_seconds, 3) if freshness_seconds is not None else None,
        "source_lag_seconds": round(source_lag_seconds, 3) if source_lag_seconds is not None else None,
    }


def _latest_price_effective_staleness_seconds(
    payload: Mapping[str, Any] | None,
    *,
    now: datetime,
) -> float | None:
    if not isinstance(payload, Mapping):
        return None
    observed_at = _parse_iso_timestamp(payload.get("observed_at"))
    source_timestamp = _parse_iso_timestamp(payload.get("timestamp"))
    price_source = _normalise_string(payload.get("price_source"))
    if price_source is not None and price_source.lower().startswith("bar_close"):
        # A historical bar can be replayed with a new transport observation
        # time after a stream restart.  Its market timestamp is the only safe
        # freshness signal for watchdog and force-refresh decisions.
        if source_timestamp is not None:
            return max(0.0, (now - source_timestamp).total_seconds())
    if observed_at is not None:
        return max(0.0, (now - observed_at).total_seconds())
    if source_timestamp is not None:
        return max(0.0, (now - source_timestamp).total_seconds())
    return None


def _normalise_error_text(value: Any) -> str:
    """Return a lowercase representation of an error message."""

    if isinstance(value, BaseException):
        text = str(value)
    else:
        text = str(value or "")
    return text.strip().lower()


def _subscription_stream_label(config: MarketDataSubscription) -> str:
    streams: list[str] = []
    if bool(getattr(config, "enable_bars", False)):
        streams.append("bars")
    if bool(getattr(config, "enable_latest_price", False)):
        streams.append("latest_price")
    if bool(getattr(config, "enable_ticker", False)):
        streams.append("ticker")
    if bool(getattr(config, "enable_dom", False)):
        streams.append("dom")
    return ",".join(streams) or "unknown"


@asynccontextmanager
async def _optional_semaphore(
    semaphore: asyncio.Semaphore | None,
) -> Any:
    if semaphore is None:
        yield
        return
    async with semaphore:
        yield


class _HistoricalRequestGate:
    """Bound IB historical request concurrency while prioritising live streams."""

    def __init__(self, limit: int) -> None:
        self._limit = max(1, int(limit))
        self._condition = asyncio.Condition()
        self._active = 0
        self._pending_priority = 0

    @asynccontextmanager
    async def acquire(self, *, priority: bool = False) -> Any:
        async with self._condition:
            if priority:
                self._pending_priority += 1
            try:
                await self._condition.wait_for(
                    lambda: self._active < self._limit
                    and (priority or self._pending_priority == 0)
                )
                self._active += 1
            finally:
                if priority:
                    self._pending_priority = max(0, self._pending_priority - 1)
        try:
            yield
        finally:
            async with self._condition:
                self._active = max(0, self._active - 1)
                self._condition.notify_all()


@asynccontextmanager
async def _optional_historical_gate(
    gate: _HistoricalRequestGate | None,
    *,
    priority: bool = False,
) -> Any:
    if gate is None:
        yield
        return
    async with gate.acquire(priority=priority):
        yield


def _is_dom_qualification_error(message: Any) -> bool:
    text = _normalise_error_text(message)
    if not text:
        return False
    tokens = ("qualify", "conid", "subscribe")
    return any(token in text for token in tokens)


def _is_contract_qualification_service_unavailable(exc: BaseException) -> bool:
    if isinstance(
        exc,
        (
            BrokerConnectionError,
            asyncio.TimeoutError,
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
            httpx.ReadTimeout,
            httpx.RemoteProtocolError,
        ),
    ):
        return True
    text = _normalise_error_text(exc)
    if not text:
        return False
    tokens = (
        "name or service not known",
        "temporary failure in name resolution",
        "nodename nor servname provided",
        "connection refused",
        "all connection attempts failed",
        "network is unreachable",
    )
    return any(token in text for token in tokens)


def _is_broker_runner_request_unavailable(exc: BaseException) -> bool:
    if _is_contract_qualification_service_unavailable(exc):
        return True
    text = _normalise_error_text(exc)
    if not text:
        return False
    tokens = (
        "readtimeout",
        "connecttimeout",
        "pooltimeout",
        "remoteprotocolerror",
        "broker runner unavailable",
        "broker-runner unavailable",
        "server disconnected",
        "connection reset",
    )
    return any(token in text for token in tokens)


def _is_dom_reset_error(message: Any) -> bool:
    text = _normalise_error_text(message)
    if not text:
        return False
    tokens = ("error 317", "market depth data has been reset")
    return any(token in text for token in tokens)


def _is_bar_stream_reset_error(message: Any) -> bool:
    text = _normalise_error_text(message)
    if not text:
        return False
    tokens = ("error 366", "no historical data query found")
    return any(token in text for token in tokens)


def _is_competing_live_session_error(message: Any) -> bool:
    text = _normalise_error_text(message)
    if not text:
        return False
    tokens = (
        "error 10197",
        "competing live session",
        "trading tws session is connected from a different ip address",
    )
    return any(token in text for token in tokens)


def _is_ib_gateway_host_resolution_error(message: Any) -> bool:
    text = _normalise_error_text(message)
    if not text:
        return False
    tokens = ("name or service not known", "gaierror", "temporary failure in name resolution")
    return any(token in text for token in tokens)


def _competing_session_backoff_seconds(
    *,
    failures: int,
    default_delay: float,
) -> float:
    attempt = max(1, int(failures))
    capped_power = min(attempt - 1, 5)
    penalty = 5.0 * (2 ** capped_power)
    return max(default_delay, min(120.0, penalty))


def _is_historical_pacing_violation(exc: BaseException) -> bool:
    current: BaseException | None = exc
    while current is not None:
        lowered = str(current).lower()
        if "historical data request pacing violation" in lowered:
            return True
        current = current.__cause__ or current.__context__
    return False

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
    fallbacks: tuple[str, ...] | list[str] = _FUTURE_EXCHANGE_FALLBACKS.get(exchange or "", ())

    root = resolve_index_future_root(
        _string_upper(getattr(contract, "symbol", None)) or ""
    )
    default_exchange = _INDEX_FUTURE_DEFAULT_EXCHANGES.get(root or "", "")

    # 保持标准候选集逻辑：不为 MET 注入 CMECRYPTO，优先使用 CME/GLOBEX/CFE 既有映射

    if exchange == "SMART" and default_exchange:
        # Preserve the default CME/CBOT routing for SMART-routed index futures while still
        # allowing the explicit CFE fallback that is required for VIX contracts. SMART
        # VIX futures will not have a default exchange mapping and therefore keep only
        # the CFE fallback.
        if not fallbacks:
            fallbacks = (default_exchange,)
        else:
            if isinstance(fallbacks, tuple):
                fallbacks = list(fallbacks)
            if default_exchange not in fallbacks:
                fallbacks.append(default_exchange)

    if not fallbacks and default_exchange and default_exchange != exchange:
        fallbacks = (default_exchange,)

    for alt_exchange in fallbacks:
        alt_exchange_upper = _string_upper(alt_exchange)
        if not alt_exchange_upper or alt_exchange_upper == exchange:
            continue
        variant = copy.copy(contract)
        variant.exchange = alt_exchange_upper
        existing_primary = getattr(contract, "primaryExchange", None)
        if not existing_primary:
            variant.primaryExchange = None  # type: ignore[attr-defined]
        add_variations(variant)

    return candidates


def _select_qualified_contract(payload: Any) -> Contract | None:
    value = contract_descriptor(payload)
    if value is not None:
        return value
    if isinstance(payload, (list, tuple)):
        for item in payload:
            value = contract_descriptor(item)
            if value is not None:
                return value
    return None

__all__ = [
    "MarketDataServiceError",
    "ContractQualificationError",
    "ContractQualificationServiceUnavailableError",
    "SubscriptionNotFoundError",
    "SymbolSubscriptionError",
    "SymbolSubscriptionNotFoundError",
    "SymbolSubscriptionAmbiguousError",
    "RealTimeDataUnavailableError",
    "MarketDataService",
]


class MarketDataServiceError(RuntimeError):
    """Base exception raised when coordinating subscriptions fails."""


class ContractQualificationError(MarketDataServiceError):
    """Raised when a contract cannot be qualified by the IB API."""


class ContractQualificationServiceUnavailableError(ContractQualificationError):
    """Raised when contract qualification cannot reach the broker service."""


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
class _OwnerAttachment:
    owner_id: str
    enable_dom: bool
    enable_ticker: bool
    enable_latest_price: bool
    enable_bars: bool
    metadata: dict[str, Any]
    name: str
    source: str | None
    subscribed_at: datetime
    last_seen_at: datetime
    pushed_at: datetime | None = None

    def copy(self) -> "_OwnerAttachment":
        return _OwnerAttachment(
            owner_id=self.owner_id,
            enable_dom=self.enable_dom,
            enable_ticker=self.enable_ticker,
            enable_latest_price=self.enable_latest_price,
            enable_bars=self.enable_bars,
            metadata=dict(self.metadata),
            name=self.name,
            source=self.source,
            subscribed_at=self.subscribed_at,
            last_seen_at=self.last_seen_at,
            pushed_at=self.pushed_at,
        )

    @property
    def timeframe(self) -> str | None:
        metadata = self.metadata
        if not isinstance(metadata, Mapping):
            return None
        for key in ("timeframe", "bar_timeframe", "barTimeframe"):
            value = _normalise_string(metadata.get(key))
            if value:
                return value
        return None

    @property
    def active_features(self) -> frozenset[str]:
        """Return a frozenset of enabled features for the attachment."""

        features: list[str] = []
        if self.enable_dom:
            features.append("dom")
        if self.enable_ticker:
            features.append("ticker")
        if self.enable_latest_price:
            features.append("latest_price")
        if self.enable_bars:
            features.append("bars")
        return frozenset(features)

    @property
    def has_active_features(self) -> bool:
        return bool(
            self.enable_dom
            or self.enable_ticker
            or self.enable_latest_price
            or self.enable_bars
        )

    def disable_features(self, streams: Iterable[str]) -> bool:
        """Disable the specified feature streams on this attachment.

        Returns ``True`` when any feature flag was flipped to ``False``.
        """

        updated = False
        if not streams:
            return updated
        for stream in streams:
            raw_value = _normalise_string(stream)
            if raw_value is None:
                continue
            normalised = raw_value.lower()
            if normalised == "dom" and self.enable_dom:
                self.enable_dom = False
                updated = True
            elif normalised == "ticker" and self.enable_ticker:
                self.enable_ticker = False
                updated = True
            elif normalised == "latest_price" and self.enable_latest_price:
                self.enable_latest_price = False
                updated = True
            elif normalised == "bars" and self.enable_bars:
                self.enable_bars = False
                updated = True
        return updated


@dataclass(slots=True)
class SubscriptionFeatureState:
    """Track per-owner stream requirements and attachment metadata."""

    dom: int = 0
    ticker: int = 0
    latest_price: int = 0
    bars: int = 0
    _references: list[_OwnerAttachment] = field(default_factory=list)

    def __eq__(self, other: object) -> bool:  # type: ignore[override]
        if isinstance(other, SubscriptionFeatureState):
            return (
                self.dom == other.dom
                and self.ticker == other.ticker
                and self.latest_price == other.latest_price
                and self.bars == other.bars
                and self._references == other._references
            )
        if isinstance(other, int):
            return self.reference_count == other
        return NotImplemented

    def add_reference(self, owner_id: str, config: MarketDataSubscription) -> None:
        metadata_input = config.metadata
        metadata_mapping = dict(metadata_input) if isinstance(metadata_input, Mapping) else {}
        name = _derive_owner_name(owner_id, metadata_mapping) or owner_id
        source = _derive_attachment_source(owner_id, metadata_mapping, name)
        timeframe_hint = _normalise_string(
            metadata_mapping.get("timeframe")
            or metadata_mapping.get("bar_timeframe")
            or metadata_mapping.get("barTimeframe")
            or getattr(config, "bar_timeframe", None)
            or getattr(config, "timeframe", None)
        )
        target_index: int | None = None
        for index in range(len(self._references) - 1, -1, -1):
            candidate = self._references[index]
            if candidate.owner_id != owner_id:
                continue
            if bool(config.enable_bars):
                candidate_timeframe = candidate.timeframe
                if timeframe_hint or candidate_timeframe:
                    if candidate_timeframe != timeframe_hint:
                        continue
            target_index = index
            break
        if target_index is None:
            now = datetime.now(UTC)
            attachment = _OwnerAttachment(
                owner_id=owner_id,
                enable_dom=bool(config.enable_dom),
                enable_ticker=bool(config.enable_ticker),
                enable_latest_price=bool(getattr(config, "enable_latest_price", False)),
                enable_bars=bool(config.enable_bars),
                metadata=metadata_mapping,
                name=name,
                source=source,
                subscribed_at=now,
                last_seen_at=now,
            )
            self._references.append(attachment)
            if attachment.enable_dom:
                self.dom += 1
            if attachment.enable_ticker:
                self.ticker += 1
            if attachment.enable_latest_price:
                self.latest_price += 1
            if attachment.enable_bars:
                self.bars += 1
        else:
            existing = self._references[target_index]
            prev_dom = existing.enable_dom
            prev_ticker = existing.enable_ticker
            prev_latest_price = existing.enable_latest_price
            prev_bars = existing.enable_bars
            new_dom = bool(config.enable_dom)
            new_ticker = bool(config.enable_ticker)
            new_latest_price = bool(getattr(config, "enable_latest_price", False))
            new_bars = bool(config.enable_bars)
            if new_dom != prev_dom:
                if new_dom:
                    self.dom += 1
                elif self.dom > 0:
                    self.dom -= 1
            if new_ticker != prev_ticker:
                if new_ticker:
                    self.ticker += 1
                elif self.ticker > 0:
                    self.ticker -= 1
            if new_latest_price != prev_latest_price:
                if new_latest_price:
                    self.latest_price += 1
                elif self.latest_price > 0:
                    self.latest_price -= 1
            if new_bars != prev_bars:
                if new_bars:
                    self.bars += 1
                elif self.bars > 0:
                    self.bars -= 1
            existing.enable_dom = new_dom
            existing.enable_ticker = new_ticker
            existing.enable_latest_price = new_latest_price
            existing.enable_bars = new_bars
            existing.metadata = metadata_mapping
            existing.name = name
            existing.source = source
            existing.last_seen_at = datetime.now(UTC)

    def _match_reference_index(
        self,
        *,
        source: str | None = None,
        timeframe: str | None = None,
        streams: Iterable[str] | None = None,
    ) -> int | None:
        if not self._references:
            return None
        target_source = _normalise_string(source)
        target_timeframe = _normalise_string(timeframe)
        target_streams = {
            token.lower()
            for token in (_normalise_string(stream) or "" for stream in (streams or ()))
            if token
        }
        for index in range(len(self._references) - 1, -1, -1):
            candidate = self._references[index]
            if target_source is not None:
                if _normalise_string(candidate.source) != target_source:
                    continue
            if target_timeframe is not None and candidate.timeframe != target_timeframe:
                continue
            if target_streams:
                candidate_features = candidate.active_features
                if "bars" in target_streams and "bars" not in candidate_features:
                    continue
                if "dom" in target_streams and "dom" not in candidate_features:
                    continue
                if "ticker" in target_streams and "ticker" not in candidate_features:
                    continue
                if "latest_price" in target_streams and "latest_price" not in candidate_features:
                    continue
            return index
        return None

    def remove_reference(
        self,
        *,
        source: str | None = None,
        timeframe: str | None = None,
        streams: Iterable[str] | None = None,
    ) -> _OwnerAttachment | None:
        if not self._references:
            return None
        target_index = self._match_reference_index(
            source=source,
            timeframe=timeframe,
            streams=streams,
        )
        if target_index is None:
            return None
        attachment = self._references.pop(target_index)
        if attachment.enable_dom and self.dom > 0:
            self.dom -= 1
        if attachment.enable_ticker and self.ticker > 0:
            self.ticker -= 1
        if attachment.enable_latest_price and self.latest_price > 0:
            self.latest_price -= 1
        if attachment.enable_bars and self.bars > 0:
            self.bars -= 1
        return attachment

    def disable_streams(
        self,
        streams: Iterable[str],
        *,
        source: str | None = None,
        timeframe: str | None = None,
    ) -> bool:
        """Disable feature flags on an attachment without removing it entirely."""

        if not self._references:
            return False

        normalised_streams = {
            token.lower()
            for token in (_normalise_string(stream) or "" for stream in streams)
            if token
        }
        features = {
            key
            for key in ("dom", "ticker", "latest_price", "bars")
            if key in normalised_streams
        }
        if not features:
            return False

        target_index = self._match_reference_index(
            source=source,
            timeframe=timeframe,
            streams=features,
        )
        if target_index is None:
            return False

        attachment = self._references[target_index]
        before_features = attachment.active_features
        if not attachment.disable_features(features):
            return False

        if "dom" in before_features and not attachment.enable_dom and self.dom > 0:
            self.dom -= 1
        if "ticker" in before_features and not attachment.enable_ticker and self.ticker > 0:
            self.ticker -= 1
        if (
            "latest_price" in before_features
            and not attachment.enable_latest_price
            and self.latest_price > 0
        ):
            self.latest_price -= 1
        if "bars" in before_features and not attachment.enable_bars and self.bars > 0:
            self.bars -= 1

        if not attachment.has_active_features:
            self._references.pop(target_index)

        return True

    def extend(self, other: "SubscriptionFeatureState") -> None:
        for reference in other._references:
            clone = reference.copy()
            self._references.append(clone)
            if clone.enable_dom:
                self.dom += 1
            if clone.enable_ticker:
                self.ticker += 1
            if clone.enable_latest_price:
                self.latest_price += 1
            if clone.enable_bars:
                self.bars += 1

    def clone(self) -> "SubscriptionFeatureState":
        clone = SubscriptionFeatureState(
            dom=self.dom,
            ticker=self.ticker,
            latest_price=self.latest_price,
            bars=self.bars,
        )
        clone._references = [reference.copy() for reference in self._references]
        return clone

    @property
    def is_empty(self) -> bool:
        return not self._references

    @property
    def reference_count(self) -> int:
        return len(self._references)

    def record_activity(self, stream: str | None, *, timestamp: datetime | None = None) -> None:
        if not self._references:
            return
        stream_token = _normalise_string(stream)
        activity_time = timestamp or datetime.now(UTC)
        for attachment in self._references:
            if stream_token is None:
                attachment.pushed_at = activity_time
                continue
            if stream_token == "dom" and attachment.enable_dom:
                attachment.pushed_at = activity_time
            elif stream_token == "ticker" and attachment.enable_ticker:
                attachment.pushed_at = activity_time
            elif stream_token == "latest_price" and attachment.enable_latest_price:
                attachment.pushed_at = activity_time
            elif stream_token == "bars" and attachment.enable_bars:
                attachment.pushed_at = activity_time

    def remove_expired_references(
        self, *, owner_id: str, cutoff: datetime
    ) -> list[_OwnerAttachment]:
        if not self._references:
            return []
        removed: list[_OwnerAttachment] = []
        retained: list[_OwnerAttachment] = []
        for attachment in self._references:
            if attachment.owner_id == owner_id and attachment.last_seen_at < cutoff:
                removed.append(attachment)
                continue
            retained.append(attachment)
        if not removed:
            return []
        self._references = retained
        self._recount_features()
        return removed

    def _recount_features(self) -> None:
        self.dom = sum(1 for reference in self._references if reference.enable_dom)
        self.ticker = sum(1 for reference in self._references if reference.enable_ticker)
        self.latest_price = sum(
            1 for reference in self._references if reference.enable_latest_price
        )
        self.bars = sum(1 for reference in self._references if reference.enable_bars)

    def metadata_items(self) -> Iterable[Mapping[str, Any]]:
        for reference in self._references:
            if reference.metadata:
                yield reference.metadata

    @property
    def latest_attachment(self) -> _OwnerAttachment | None:
        if not self._references:
            return None
        return self._references[-1]


@dataclass(slots=True)
class _PassiveSubscriptionRecord:
    config: MarketDataSubscription
    owners: dict[str, SubscriptionFeatureState] = field(default_factory=dict)


@dataclass(slots=True)
class ActiveSubscriptionSnapshot:
    """Representation of an active subscription and its owner attachments."""

    config: MarketDataSubscription
    owners: dict[str, dict[str, Any]] = field(default_factory=dict)
    streams: dict[str, Any] = field(default_factory=dict)
    confirmed_conditional_close: dict[str, Any] | None = None


def _bar_timeframe_from_subscription_id(subscription_id: str) -> str | None:
    token = str(subscription_id or "").strip()
    if "|bar_" not in token:
        return None
    timeframe = token.rsplit("|", 1)[-1]
    return _coerce_supported_bar_timeframe(timeframe)


def _infer_snapshot_bar_timeframe(
    config: MarketDataSubscription,
    *,
    subscription_id: str,
    owners: Mapping[str, SubscriptionFeatureState],
) -> str | None:
    for value in (
        config.bar_timeframe,
        (config.metadata or {}).get("bar_timeframe")
        if isinstance(config.metadata, Mapping)
        else None,
        (config.metadata or {}).get("timeframe")
        if isinstance(config.metadata, Mapping)
        else None,
    ):
        if isinstance(value, str):
            timeframe = _coerce_supported_bar_timeframe(value)
            if timeframe:
                return timeframe
    for state in owners.values():
        for attachment in state._references:
            if not attachment.enable_bars:
                continue
            timeframe = _coerce_supported_bar_timeframe(attachment.timeframe)
            if timeframe:
                return timeframe
    return _bar_timeframe_from_subscription_id(subscription_id)


def _copy_subscription_config_for_snapshot(
    config: MarketDataSubscription,
    *,
    subscription_id: str,
    owners: Mapping[str, SubscriptionFeatureState],
) -> MarketDataSubscription:
    changes: dict[str, Any] = {}
    if config.enable_bars and not config.bar_timeframe:
        inferred_timeframe = _infer_snapshot_bar_timeframe(
            config,
            subscription_id=subscription_id,
            owners=owners,
        )
        if inferred_timeframe:
            changes["bar_timeframe"] = inferred_timeframe
            if not config.bar_size:
                changes["bar_size"] = inferred_timeframe
    return replace(config, **changes)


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
    daily_chart_quotes: asyncio.Queue[tuple[datetime, float]] | None = field(default=None, init=False, repr=False)
    forming_bar: Mapping[str, Any] | None = field(default=None, init=False, repr=False)
    last_bar_monotonic: float = 0.0
    last_dom_monotonic: float = 0.0
    last_ticker_monotonic: float = 0.0
    started_at: float | None = field(default=None, init=False, repr=False)
    bar_started_at: float | None = field(default=None, init=False, repr=False)
    dom_started_at: float | None = field(default=None, init=False, repr=False)
    ticker_started_at: float | None = field(default=None, init=False, repr=False)
    bar_request_id: int | None = field(default=None, init=False, repr=False)
    dom_request_id: int | None = field(default=None, init=False, repr=False)
    ticker_request_id: int | None = field(default=None, init=False, repr=False)
    unsupported_streams: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    blocked_streams: dict[str, str] = field(default_factory=dict, init=False, repr=False)

    def _enabled_features(self) -> list[str]:
        features: list[str] = []
        if self.config.enable_bars:
            features.append("bars")
        if self.config.enable_dom:
            features.append("dom")
        if self.config.enable_ticker:
            features.append("ticker")
        if getattr(self.config, "enable_latest_price", False):
            features.append("latest_price")
        return features

    async def ensure_contract(self) -> Any:
        """Ensure a resolved contract is available for streaming."""

        contract = self.contract or self.config.contract
        if contract is None:
            contract = await self.service._resolve_contract(self.config)
        self.contract = contract
        self.config.contract = contract
        return contract

    def _mark_stream_started(self, stream: str) -> None:
        now = monotonic()
        if stream == "bars":
            self.bar_started_at = now
        elif stream == "dom":
            self.dom_started_at = now
        elif stream in {"ticker", "latest_price"}:
            self.ticker_started_at = now
        self.service._deadlines.notify()

    def _mark_stream_stopped(self, stream: str) -> None:
        if stream == "bars":
            self.bar_started_at = None
        elif stream == "dom":
            self.dom_started_at = None
        elif stream in {"ticker", "latest_price"}:
            self.ticker_started_at = None
        self.service._deadlines.notify()
        self.service._broker_health_changed.set()

    def stream_started_at(self, stream: str) -> float | None:
        if stream == "bars":
            return self.bar_started_at
        if stream == "dom":
            return self.dom_started_at
        if stream in {"ticker", "latest_price"}:
            return self.ticker_started_at
        return self.started_at

    def ensure_bar_stream_started(self) -> None:
        if (
            self.config.enable_bars
            and self.bar_task is None
            and "bars" not in self.unsupported_streams
        ):
            self._mark_stream_started("bars")
            self.bar_task = asyncio.create_task(
                self._run_bar_stream(), name=f"md-bar-{self.config.subscription_id}"
            )

    def ensure_dom_stream_started(self) -> None:
        # An idempotent owner/lease refresh is not a source recovery. Preserve
        # explicit depth intent, but do not reissue a permanently rejected
        # request until start()/a real dependency change clears the block.
        if (
            self.config.enable_dom
            and self.dom_task is None
            and "dom" not in self.blocked_streams
            and "dom" not in self.unsupported_streams
        ):
            self._mark_stream_started("dom")
            self.dom_task = asyncio.create_task(
                self._run_dom_stream(), name=f"md-dom-{self.config.subscription_id}"
            )

    def ensure_ticker_stream_started(self) -> None:
        latest_price = getattr(self.config, "enable_latest_price", False)
        stream = "latest_price" if latest_price else "ticker"
        if (
            (self.config.enable_ticker or latest_price)
            and self.ticker_task is None
            and stream not in self.blocked_streams
            and "ticker" not in self.unsupported_streams
            and "latest_price" not in self.unsupported_streams
        ):
            self._mark_stream_started("ticker")
            self.ticker_task = asyncio.create_task(
                self._run_price_stream(), name=f"md-price-{self.config.subscription_id}"
            )

    def _stream_task_attr(self, stream: str) -> str:
        attr = {
            "bars": "bar_task",
            "dom": "dom_task",
            "ticker": "ticker_task",
            "latest_price": "ticker_task",
        }.get(stream)
        if attr is None:
            raise ValueError(f"Unsupported stream type: {stream}")
        return attr

    def owns_stream_task(
        self,
        stream: str,
        task: asyncio.Task[Any] | None = None,
    ) -> bool:
        current_task = task or _safe_current_task()
        if current_task is None:
            return False
        return getattr(self, self._stream_task_attr(stream)) is current_task

    async def _stop_stream_task(self, stream: str, *, timeout: float = 5.0) -> bool:
        attr = self._stream_task_attr(stream)
        task = getattr(self, attr)
        if task is None:
            return True
        if not task.done():
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if not done:
                LOGGER.warning(
                    "Timed out waiting for %s stream to stop for %s",
                    stream,
                    self.config.subscription_id,
                    extra={
                        "event": "market.subscription.stream_stop_timeout",
                        "subscription_id": self.config.subscription_id,
                        "symbol": self.config.symbol,
                        "stream": stream,
                        "timeout_seconds": timeout,
                        "forced_detach": True,
                    },
                )
                task.add_done_callback(lambda finished: None if finished.cancelled() else finished.exception())
            else:
                with suppress(asyncio.CancelledError):
                    task.result()
        if getattr(self, attr) is task:
            setattr(self, attr, None)
        if getattr(self, attr) is None:
            if stream == "bars":
                self.forming_bar = None
            self._mark_stream_stopped(stream)
        return True

    async def stop_bar_stream(self) -> bool:
        return await self._stop_stream_task("bars")

    async def stop_dom_stream(self) -> bool:
        return await self._stop_stream_task("dom")

    async def stop_ticker_stream(self) -> bool:
        return await self._stop_stream_task("ticker")

    async def start(self, *, start_bars: bool = True) -> None:
        self.blocked_streams.clear()
        self.unsupported_streams.clear()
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
        if start_bars:
            self.ensure_bar_stream_started()
        self.ensure_dom_stream_started()
        self.ensure_ticker_stream_started()

    async def stop(self, *, reason: str | None = None) -> bool:
        stop_results = {
            "bars": await self.stop_bar_stream(),
            "dom": await self.stop_dom_stream(),
            "ticker": await self.stop_ticker_stream(),
        }
        all_stopped = all(stop_results.values())
        duration = None
        if self.started_at is not None:
            duration = monotonic() - self.started_at
        event_name = "market.subscription.stopped"
        if (reason or "") == "configuration_changed":
            event_name = "market.subscription.replaced"
        log_payload: dict[str, Any] = {
            "event": event_name,
            "subscription_id": self.config.subscription_id,
            "symbol": self.config.symbol,
            "features": self._enabled_features(),
            "reason": reason or "unspecified",
        }
        if duration is not None:
            log_payload["duration_seconds"] = round(duration, 6)
        pending_streams = [stream for stream, stopped in stop_results.items() if not stopped]
        if pending_streams:
            log_payload["pending_streams"] = pending_streams
        LOGGER.info(event_name, extra=log_payload)
        if all_stopped:
            self.started_at = None
            self.bar_started_at = None
            self.dom_started_at = None
            self.ticker_started_at = None
        return all_stopped

    def _await_source(self, stream, exc):
        self.blocked_streams[stream] = str(exc)
        if isinstance(exc, _CachedPriceEntitlementError):
            return
        LOGGER.error('Market stream awaits an actual source change | subscription=%s stream=%s error=%s',
            self.config.subscription_id, stream, exc)
        if self.service.change_signals is not None:
            for owner in self.service._subscription_owners.get(self.config.subscription_id, {}):
                self.service.change_signals.notify('market.subscription.lost', owner)

    async def _close_bar_stream(self, stream) -> None:
        if self.owns_stream_task("bars"):
            self.bar_request_id = None
            self.forming_bar = None
        await _close_async_iterator(stream)

    async def _run_bar_stream(self) -> None:
        daily_chart_task = None
        try:
            LOGGER.info(
                "Live bar stream task entered",
                extra={
                    "event": "market.subscription.bar_stream.task_entered",
                    "subscription_id": self.config.subscription_id,
                    "symbol": self.config.symbol,
                },
            )
            while True:
                self.bar_request_id = None
                try:
                    paused, pause_seconds = self.service._live_market_data_paused(
                        symbol=self.config.symbol,
                        exchange=self.config.exchange,
                        sec_type=self.config.sec_type,
                        extended_hours=not self.config.resolved_bar_use_rth(self.service.settings),
                    )
                    if paused:
                        LOGGER.info(
                            "Bar stream paused outside market hours for %s (retry_in=%.1fs)",
                            self.config.subscription_id,
                            pause_seconds,
                        )
                        await asyncio.sleep(pause_seconds)
                        continue
                    client = await self.service._ensure_ib_client()
                    if client is None:
                        self._await_source('bars', MarketDataServiceError('Broker Runner unavailable'))
                        break

                    contract = await self.ensure_contract()
                    timeframe = self.config.resolved_bar_timeframe(
                        self.service.settings
                    )
                    use_rth = self.config.resolved_bar_use_rth(self.service.settings)
                    daily_session = None
                    futures_preview = timeframe == "bar_5m" and self.config.sec_type in {"FUT", "FUTURE"}
                    ibkr_updates = (self.config.keep_up_to_date and (timeframe == "bar_1d" or futures_preview)
                                    and await self.service._active_broker_adapter_id() == "ibkr_paper")
                    if ibkr_updates and timeframe == "bar_1d":
                        daily_session = self.service._native_daily_session(self.config, timeframe, use_rth)
                        if (
                            daily_chart_task is None
                            and is_paxos_daily(timeframe, self.config.sec_type, self.config.exchange)
                        ):
                            self.daily_chart_quotes = asyncio.Queue(maxsize=1)
                            daily_chart_task = asyncio.create_task(
                                self.service._run_paxos_daily_chart(self, client, contract, self.daily_chart_quotes)
                            )
                    # Exit the claim before waiting for the old remote owner to
                    # close, so a stalled DELETE cannot block a replacement.
                    async with AsyncExitStack() as cleanup, self.service._claim_live_request(
                        stream="bars",
                        symbol=self.config.symbol,
                        timeframe=timeframe,
                    ):
                        await asyncio.sleep(random.uniform(0.25, 0.5))
                        historical_gate = getattr(
                            self.service, "_historical_gate", None
                        )
                        async with _optional_historical_gate(
                            historical_gate,
                            priority=True,
                        ):
                            stream = await _resolve_async_iterator(
                                client.stream_historical_bars(
                                    contract,
                                    end_datetime="",
                                    duration=_live_bar_stream_duration(timeframe),
                                    bar_size=self.config.resolved_bar_size(
                                        self.service.settings
                                    ),
                                    what_to_show=self.config.resolved_bar_what_to_show(
                                        self.service.settings
                                    ),
                                    use_rth=use_rth,
                                    keep_up_to_date=self.config.keep_up_to_date,
                                    emit_history=False,
                                    **({"include_open": True} if daily_session or (ibkr_updates and futures_preview) else {}),
                                )
                            )
                        cleanup.push_async_callback(self._close_bar_stream, stream)
                        LOGGER.info(
                            "Live bar stream subscribed",
                            extra={
                                "event": "market.subscription.bar_stream.subscribed",
                                "subscription_id": self.config.subscription_id,
                                "symbol": self.config.symbol,
                                "timeframe": timeframe,
                                "duration": _live_bar_stream_duration(timeframe),
                            },
                        )
                        self.bar_request_id = getattr(stream, "req_id", None)
                        async for bar in stream:
                            if not self.owns_stream_task("bars"):
                                break
                            if daily_session:
                                await self.service._handle_bar_update(self, bar, daily_session=daily_session)
                            else:
                                await self.service._handle_bar_update(self, bar)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not self.config.should_auto_restart(self.service.settings) or not (is_transport_failure(exc) or isinstance(exc, httpx.TransportError)):
                        self._await_source('bars', exc)
                        if daily_chart_task is not None:
                            await daily_chart_task
                        break
                    LOGGER.warning('Native stream transport disconnected for %s: %s', self.config.subscription_id, exc)
                    await asyncio.sleep(max(.1, self.config.restart_delay(self.service.settings)))
                    continue
                else:
                    if not self.config.should_auto_restart(self.service.settings):
                        break
                    await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))
        finally:
            self.daily_chart_quotes = None
            if daily_chart_task is not None:
                daily_chart_task.cancel()
                with suppress(asyncio.CancelledError):
                    await daily_chart_task
            current_task = _safe_current_task()
            if self.bar_task is current_task:
                self.bar_request_id = None
                self.forming_bar = None
                self.bar_task = None
                self._mark_stream_stopped("bars")

    async def _run_dom_stream(self) -> None:
        depth = self.config.depth_rows or self.service.settings.default_depth_rows
        gate = getattr(self.service, "_dom_stream_semaphore", None)
        if gate is None:
            # Backward compatibility if semaphore is not initialized
            class _Dummy:
                async def acquire(self) -> None:  # pragma: no cover - defensive
                    return None

                def release(self) -> None:  # pragma: no cover - defensive
                    return None

            gate = _Dummy()

        await gate.acquire()
        try:
            # Track whether any DOM snapshot has been successfully received
            # during the lifetime of this stream task. If IB reports a
            # permission/unsupported error after we have already seen data,
            # treat it as transient and auto-restart instead of disabling DOM.
            had_data = False
            competing_session_failures = 0
            while True:
                self.dom_request_id = None
                try:
                    paused, pause_seconds = self.service._live_market_data_paused(
                        symbol=self.config.symbol,
                        exchange=self.config.exchange,
                        sec_type=self.config.sec_type,
                    )
                    if paused:
                        LOGGER.info(
                            "Depth stream paused outside market hours for %s (retry_in=%.1fs)",
                            self.config.subscription_id,
                            pause_seconds,
                        )
                        await asyncio.sleep(pause_seconds)
                        continue
                    client = await self.service._ensure_ib_client()
                    if client is None:
                        self._await_source('dom', MarketDataServiceError('Broker Runner unavailable'))
                        break

                    contract = await self.ensure_contract()
                    async with self.service._claim_live_request(
                        stream="dom",
                        symbol=self.config.symbol,
                    ):
                        stream = await _resolve_async_iterator(
                            client.stream_market_depth(contract, depth=depth)
                        )
                        try:
                            self.dom_request_id = getattr(stream, "req_id", None)
                            async for snapshot in stream:
                                if not self.owns_stream_task("dom"):
                                    break
                                had_data = True
                                await self.service._handle_dom_snapshot(self, snapshot)
                        finally:
                            self.dom_request_id = None
                            await _close_async_iterator(stream)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not self.config.should_auto_restart(self.service.settings) or not (is_transport_failure(exc) or isinstance(exc, httpx.TransportError)):
                        self._await_source('dom', exc)
                        break
                    LOGGER.warning('Native stream transport disconnected for %s: %s', self.config.subscription_id, exc)
                    await asyncio.sleep(max(.1, self.config.restart_delay(self.service.settings)))
                    continue
                else:
                    competing_session_failures = 0
                    if not self.config.should_auto_restart(self.service.settings):
                        break

                    # If the stream closed without yielding any data, it might indicate
                    # a contract issue or temporary exchange disconnection.
                    # Force re-qualification to potentially pick up a fallback exchange.
                    if not had_data:
                        LOGGER.warning(
                            "Depth stream closed without data for %s; forcing contract re-qualification",
                            self.config.subscription_id,
                        )
                        self.contract = None
                        self.config.contract = None
                        # Backoff slightly more to avoid tight loops on connection errors
                        await asyncio.sleep(
                            max(1.0, self.config.restart_delay(self.service.settings))
                        )
                    else:
                        await asyncio.sleep(
                            max(0.1, self.config.restart_delay(self.service.settings))
                        )
        finally:
            with suppress(Exception):
                gate.release()
            self.dom_request_id = None
            current_task = _safe_current_task()
            if self.dom_task is current_task:
                self.dom_task = None
            self._mark_stream_stopped("dom")

    async def _run_price_stream(self) -> None:
        snapshot_flag = False
        had_data = False
        competing_session_failures = 0
        try:
            while True:
                self.ticker_request_id = None
                try:
                    paused, pause_seconds = self.service._live_market_data_paused(
                        symbol=self.config.symbol,
                        exchange=self.config.exchange,
                        sec_type=self.config.sec_type,
                        extended_hours=(self.config.enable_latest_price
                                        and not self.config.resolved_bar_use_rth(self.service.settings)),
                    )
                    if paused:
                        await self.service._publish_closed_market_price_snapshot(self)
                        LOGGER.info(
                            "Price stream paused outside market hours for %s (retry_in=%.1fs)",
                            self.config.subscription_id,
                            pause_seconds,
                        )
                        await asyncio.sleep(pause_seconds)
                        continue
                    client = await self.service._ensure_ib_client()
                    if client is None:
                        self._await_source(('latest_price' if self.config.enable_latest_price else 'ticker'), MarketDataServiceError('Broker Runner unavailable'))
                        break

                    contract = await self.ensure_contract()
                    latest_price_from_bars = bool(
                        getattr(self.config, "enable_latest_price", False)
                        and not self.config.enable_ticker
                        and not await self.service._broker_uses_realtime_latest_price()
                    )
                    stream_name = (
                        "latest_price"
                        if getattr(self.config, "enable_latest_price", False)
                        else "ticker"
                    )
                    async with self.service._claim_live_request(
                        stream=stream_name,
                        symbol=self.config.symbol,
                        timeframe=(
                            _LATEST_PRICE_BAR_TIMEFRAME
                            if latest_price_from_bars
                            else None
                        ),
                    ):
                        if latest_price_from_bars:
                            bar_config = _latest_price_bar_config(self.config)
                            stream = await _resolve_async_iterator(
                                client.stream_historical_bars(
                                    contract,
                                    end_datetime="",
                                    duration=_live_bar_stream_duration(
                                        _LATEST_PRICE_BAR_TIMEFRAME
                                    ),
                                    bar_size=bar_config.resolved_bar_size(
                                        self.service.settings
                                    ),
                                    what_to_show=bar_config.resolved_bar_what_to_show(
                                        self.service.settings
                                    ),
                                    use_rth=bar_config.resolved_bar_use_rth(
                                        self.service.settings
                                    ),
                                    keep_up_to_date=True,
                                    emit_history=False,
                                )
                            )
                            try:
                                self.ticker_request_id = getattr(stream, "req_id", None)
                                async for bar in stream:
                                    if not self.owns_stream_task("ticker"):
                                        break
                                    had_data = True
                                    await self.service._handle_latest_price_bar(self, bar)
                            finally:
                                self.ticker_request_id = None
                                await _close_async_iterator(stream)
                        else:
                            async with self.service._real_time_price_request(
                                client, contract, snapshot=snapshot_flag,
                            ) as stream:
                                self.ticker_request_id = getattr(stream, "req_id", None)
                                try:
                                    async for tick in stream:
                                        if not self.owns_stream_task("ticker"):
                                            break
                                        had_data = True
                                        await self.service._handle_price_tick(self, tick)
                                finally:
                                    self.ticker_request_id = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if not self.config.should_auto_restart(self.service.settings) or not (is_transport_failure(exc) or isinstance(exc, httpx.TransportError)):
                        self._await_source(('latest_price' if self.config.enable_latest_price else 'ticker'), exc)
                        break
                    LOGGER.warning('Native stream transport disconnected for %s: %s', self.config.subscription_id, exc)
                    await asyncio.sleep(max(.1, self.config.restart_delay(self.service.settings)))
                    continue
                else:
                    if not self.config.should_auto_restart(self.service.settings):
                        break

                    competing_session_failures = 0
                    if not had_data:
                        LOGGER.warning(
                            "Price stream closed without data for %s; forcing contract re-qualification",
                            self.config.subscription_id,
                        )
                        self.contract = None
                        self.config.contract = None
                        await asyncio.sleep(
                            max(1.0, self.config.restart_delay(self.service.settings))
                        )
                    else:
                        await asyncio.sleep(max(0.1, self.config.restart_delay(self.service.settings)))
        finally:
            self.ticker_request_id = None
            current_task = _safe_current_task()
            if self.ticker_task is current_task:
                self.ticker_task = None
            self._mark_stream_stopped("ticker")


class MarketDataService:
    """Coordinate market data subscriptions and Redis publications."""

    def __init__(
        self,
        settings: MarketDataServiceSettings,
        *,
        ib_client_factory: Callable[[], BrokerRunnerClient] | None = None,
        publisher: PubSubChannel | None = None,
        persistence: ParquetPersistenceWorker | None = None,
        historical_provider: HistoricalDataProvider | None = None,
        contract_resolver: Callable[[MarketDataSubscription], Awaitable[Any] | Any] | None = None,
        contract_factory: BrokerContractFactory | None = None,
        ib_client_supervisor: BrokerClientSupervisor | None = None,
        redis_manager: RedisClientManager | None = None,
    ) -> None:
        self.settings = settings
        self._ib_client_factory = ib_client_factory
        self._publisher = publisher
        self._persistence = persistence
        self._redis_manager = redis_manager
        self._contract_resolver = contract_resolver or self._default_contract_factory
        defaults = ContractDefaults(
            stock_exchange=settings.default_stock_exchange,
            stock_currency=settings.default_stock_currency,
            future_exchange=settings.default_future_exchange,
            future_currency=settings.default_future_currency,
            index_exchange=settings.default_index_exchange,
            index_currency=settings.default_index_currency,
            forex_exchange=settings.default_forex_exchange,
            forex_currency=settings.default_forex_currency,
        )
        self._contract_factory = contract_factory or BrokerContractFactory(defaults)
        self._historical_provider = historical_provider
        self._ib_client: Any | None = None
        self._broker_manifest_cache: Mapping[str, Any] | None = None
        # Share only in-flight discovery, never completed front-month identities.
        self._contract_qualification_epoch = 0
        self._price_entitlement_rejections: dict[int, tuple[str, dict[str, Any]]] = {}
        self._contract_qualification_tasks: dict[tuple[Any, ...], asyncio.Task[Any]] = {}
        self._contract_qualification_waiters: dict[asyncio.Task[Any], int] = {}
        self._ib_lock = asyncio.Lock()
        self._ib_supervisor = ib_client_supervisor
        self._resubscription_registered = False
        self._persistence_started = False
        self._persistence_lock = asyncio.Lock()
        self._persistence_degraded = False
        self._subscriptions: dict[str, _SubscriptionHandle] = {}
        self._subscription_owners: dict[str, dict[str, SubscriptionFeatureState]] = {}
        self._subscriptions_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._payload_changed = asyncio.Event()
        from .subscription_events import SubscriptionPayloadEvents
        self._subscription_payload_events = SubscriptionPayloadEvents()
        self._latest_dom: dict[str, Mapping[str, Any]] = {}
        self._latest_ticker: dict[str, Mapping[str, Any]] = {}
        self._latest_price: dict[str, Mapping[str, Any]] = {}
        self._native_latest_price: dict[str, Mapping[str, Any]] = {}
        self.change_signals = None
        self._latest_bar: dict[str, Mapping[str, Any]] = {}
        self._perpetual_market_data: PerpetualMarketDataCache | None = None
        self._historical_bars: dict[str, deque[Mapping[str, Any]]] = {}
        self._bar_watermarks: dict[str, str] = {}
        self._bar_publish_logged: set[str] = set()
        self._bar_closed_publish_logged: set[tuple[str, str | None]] = set()
        self._bar_close_confirmation_tasks: dict[str, asyncio.Task[None]] = {}
        self._bar_close_confirmation_targets: dict[str, datetime] = {}
        self._passive_configs: dict[str, _PassiveSubscriptionRecord] = {}
        self._passive_marks: dict[str, datetime] = {}
        self._dom_processors: dict[str, DOMAnalyticsProcessor] = {}
        self._builtin_indicators = BuiltInIndicatorEngine(
            max_points=max(
                100,
                int(getattr(settings, "max_in_memory_bars", 10_000) or 10_000),
            )
        )
        self._dom_unsupported: set[str] = set()
        self._price_normalizer = PriceNormalizer(
            rules=self.settings.price_normalization_rules
        )
        self._stream_watchdog_task: asyncio.Task[None] | None = None
        self._ib_health_task: asyncio.Task[None] | None = None
        self._broker_health_changed = asyncio.Event()
        self._closing = False
        from .deadlines import MarketDeadlines
        self._deadlines = MarketDeadlines(self)
        self._ib_startup_task: asyncio.Task[None] | None = None
        self._qualification_recovery_task: asyncio.Task[None] | None = None
        self._bootstrap_tasks: dict[str, asyncio.Task[None]] = {}
        self._ib_health_failures: int = 0
        self._last_ib_alert_at: datetime | None = None
        self._ib_competing_sessions: dict[
            tuple[str, str], _CompetingLiveSessionState
        ] = {}
        self._stream_resubscribe_attempts: dict[str, dict[str, int]] = {}
        self._stream_push_marks: dict[str, dict[str, datetime]] = {}
        self._stream_restart_counts: dict[str, dict[str, int]] = {}
        self._stream_restart_marks: dict[str, dict[str, datetime]] = {}
        self._stream_stale_log_marks: dict[str, dict[str, datetime]] = {}
        self._stream_deferred_log_marks: dict[str, dict[str, datetime]] = {}
        self._stream_stale_escalation_marks: dict[str, dict[str, datetime]] = {}
        self._latest_price_snapshot_fallback_marks: dict[str, datetime] = {}
        self._stream_stale_restart_disabled_symbols = frozenset(
            str(symbol).strip().upper()
            for symbol in getattr(
                self.settings,
                "stream_watchdog_stale_restart_disabled_symbols",
                (),
            )
            if str(symbol).strip()
        )
        self._service_restart_lock = asyncio.Lock()
        self._last_service_restart_at: float | None = None
        self._broker_runner_restart_lock = asyncio.Lock()
        self._last_broker_runner_restart_at: float | None = None
        self._ib_restart_lock = asyncio.Lock()
        self._last_recovery_notification_at: dict[str, datetime] = {}
        self._live_request_locks: dict[_LiveRequestKey, asyncio.Lock] = {}
        self._live_request_claims: dict[_LiveRequestKey, _LiveRequestClaim] = {}
        self._recovery_state_lock = asyncio.Lock()
        self._recovery_state_path = _RECOVERY_STATE_PATH
        # Initialize DOM concurrency gate if configured (> 0). Older code paths
        # expect attribute absence to mean "no gating", so keep None when disabled.
        try:
            max_dom = int(getattr(self.settings, "max_concurrent_dom_streams", 0) or 0)
        except Exception:  # pragma: no cover - defensive
            max_dom = 0
        self._dom_stream_semaphore = asyncio.Semaphore(max_dom) if max_dom > 0 else None
        try:
            max_hist = int(getattr(self.settings, "ib_historical_concurrency", 0) or 0)
        except Exception:  # pragma: no cover - defensive
            max_hist = 0
        self._historical_gate = _HistoricalRequestGate(max_hist) if max_hist > 0 else None

    async def startup(self) -> None:
        """Start persistence and kick off IB warmup without blocking HTTP startup."""

        self._closing = False
        await self._ensure_persistence_started()
        supervisor = self._ib_supervisor
        if supervisor is not None:
            if not self._resubscription_registered:
                supervisor.add_resub_task(self._resubscribe_active_streams)
                self._resubscription_registered = True
        elif self._ib_client_factory is not None:
            self._ensure_ib_startup_task()
        if supervisor is not None:
            self._ensure_ib_startup_task()
        self._ensure_stream_watchdog()
        self._ensure_ib_health_monitor()

    async def shutdown(self) -> None:
        """Terminate streams and release resources."""
        self._closing = True
        for name in ('_stream_watchdog_task', '_ib_health_task'):
            task = getattr(self, name)
            setattr(self, name, None)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        async with self._subscriptions_lock:
            handles = list(self._subscriptions.values())
            self._subscriptions.clear()
            self._dom_processors.clear()
        for handle in handles:
            await handle.stop(reason="service_shutdown")
        supervisor = self._ib_supervisor
        client = self._ib_client
        self._ib_client = None
        self._contract_qualification_epoch += 1
        qualification_tasks = list(self._contract_qualification_waiters)
        for task in qualification_tasks:
            task.cancel()
        if qualification_tasks:
            await asyncio.gather(*qualification_tasks, return_exceptions=True)
        startup_task = self._ib_startup_task
        recovery_task = self._qualification_recovery_task
        self._qualification_recovery_task = None
        if recovery_task is not None and not recovery_task.done():
            recovery_task.cancel()
            with suppress(asyncio.CancelledError):
                await recovery_task
        self._ib_startup_task = None
        if startup_task is not None and not startup_task.done():
            startup_task.cancel()
            with suppress(asyncio.CancelledError):
                await startup_task
        bootstrap_tasks = list(self._bootstrap_tasks.values())
        self._bootstrap_tasks.clear()
        for task in bootstrap_tasks:
            task.cancel()
        for task in bootstrap_tasks:
            with suppress(asyncio.CancelledError):
                await task
        confirmation_tasks = list(self._bar_close_confirmation_tasks.values())
        self._bar_close_confirmation_tasks.clear()
        self._bar_close_confirmation_targets.clear()
        for task in confirmation_tasks:
            task.cancel()
        for task in confirmation_tasks:
            with suppress(asyncio.CancelledError):
                await task
        if supervisor is not None:
            try:
                await supervisor.stop()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception(
                    "Failed to stop IB client supervisor during market data shutdown"
                )
        elif client is not None:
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

    def _ensure_ib_startup_task(self) -> None:
        task = self._ib_startup_task
        if task is not None and not task.done():
            return
        self._ib_startup_task = asyncio.create_task(
            self._warmup_ib_client(),
            name="market_data.ib_startup",
        )

    async def _warmup_ib_client(self) -> None:
        try:
            supervisor = self._ib_supervisor
            if supervisor is not None:
                await supervisor.start()
            elif self._ib_client_factory is None:
                return
            await self._ensure_ib_client()
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Failed to warm up IB client during market data startup")
        finally:
            current_task = asyncio.current_task()
            if self._ib_startup_task is current_task:
                self._ib_startup_task = None

    async def get_scanner_parameters(self) -> str:
        """Fetch scanner parameters from IB."""
        client = await self._ensure_ib_client()
        if client is None:
            raise MarketDataServiceError("IB client unavailable for scanner parameters")

        modern_method = getattr(client, "request_scanner_parameters", None)
        if callable(modern_method):
            result = modern_method()
            if inspect.isawaitable(result):
                result = await result
            return str(result)

        raise MarketDataServiceError("Broker Runner does not expose scanner parameter requests")

    async def run_scanner(
        self,
        subscription: Mapping[str, Any],
        filter_options: list[dict[str, Any]] | None = None,
    ) -> list[Any]:
        """Run a scanner subscription."""
        client = await self._ensure_ib_client()
        if client is None:
            raise MarketDataServiceError("IB client unavailable for scanner execution")

        normalized_filters: list[dict[str, Any]] = []
        if filter_options:
            for item in filter_options:
                if not isinstance(item, Mapping):
                    continue
                tag = item.get("tag")
                value = item.get("value")
                if tag is None or value is None:
                    continue
                normalized_tag = str(tag).strip()
                if not normalized_tag:
                    continue
                normalized_filters.append({"tag": normalized_tag, "value": value})

        modern_method = getattr(client, "request_scanner_data", None)
        if callable(modern_method):
            result = modern_method(subscription, tag_filters=normalized_filters)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, list):
                return result
            return list(result or [])

        raise MarketDataServiceError("Broker Runner does not expose scanner execution")

    async def get_option_chain(
        self,
        *,
        symbol: str,
        sec_type: str = "STK",
        exchange: str | None = None,
        currency: str | None = None,
        target_dte_days: int = 7,
        min_dte_days: int = 3,
        max_dte_days: int = 14,
        strike_count: int = 3,
        include_quotes: bool = True,
        right: str | None = None,
    ) -> dict[str, Any]:
        """Build a normalized option chain snapshot for an underlying symbol."""
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise MarketDataServiceError("symbol must not be empty for option chain queries")

        base_timeout = _bounded_timeout(
            getattr(self.settings, "ib_connection_timeout", None),
            fallback=8.0,
            minimum=3.0,
            maximum=20.0,
        )
        qualification_timeout = _bounded_timeout(
            base_timeout / 2.0,
            fallback=4.0,
            minimum=2.0,
            maximum=8.0,
        )
        option_parameter_timeout = _bounded_timeout(
            base_timeout,
            fallback=6.0,
            minimum=3.0,
            maximum=10.0,
        )
        snapshot_timeout = _bounded_timeout(
            base_timeout / 3.0,
            fallback=2.0,
            minimum=1.0,
            maximum=3.0,
        )
        notes: list[str] = []
        try:
            client = await asyncio.wait_for(self._ensure_ib_client(), timeout=base_timeout)
        except Exception as exc:
            raise MarketDataServiceError(
                f"IB client unavailable for option chain query {normalized_symbol}: {exc}"
            ) from exc
        if client is None:
            raise MarketDataServiceError(
                f"IB client unavailable for option chain query {normalized_symbol}"
            )

        underlying_config = MarketDataSubscription(
            symbol=normalized_symbol,
            sec_type=(sec_type or "STK").upper(),
            exchange=exchange,
            currency=currency,
            enable_dom=False,
            enable_ticker=False,
            enable_bars=False,
            ticker_snapshot=True,
        )
        try:
            underlying_contract = await asyncio.wait_for(
                self._resolve_contract(underlying_config),
                timeout=qualification_timeout,
            )
        except Exception as exc:
            raise MarketDataServiceError(
                f"Failed to resolve underlying contract for {normalized_symbol}: {exc}"
            ) from exc

        try:
            qualified_underlying = await asyncio.wait_for(
                client.qualify_contract(underlying_contract),
                timeout=qualification_timeout,
            )
        except Exception as exc:
            raise MarketDataServiceError(
                f"Failed to qualify underlying contract for {normalized_symbol}: {exc}"
            ) from exc

        try:
            underlying_snapshot = await asyncio.wait_for(
                client.request_market_snapshot(
                    qualified_underlying,
                    snapshot_timeout=snapshot_timeout,
                ),
                timeout=snapshot_timeout + 1.0,
            )
        except Exception as exc:
            raise MarketDataServiceError(
                f"Failed to load underlying snapshot for {normalized_symbol}: {exc}"
            ) from exc
        reference_price = _option_reference_price_from_snapshot(underlying_snapshot)
        if reference_price is None:
            raise MarketDataServiceError(
                f"Underlying snapshot for {normalized_symbol} did not include a usable reference price"
            )

        try:
            option_parameters = await asyncio.wait_for(
                client.request_option_parameters(
                    symbol=normalized_symbol,
                    con_id=int(getattr(qualified_underlying, "conId", 0) or 0),
                    sec_type=(
                        getattr(qualified_underlying, "secType", underlying_config.sec_type)
                        or underlying_config.sec_type
                    ),
                    exchange=(exchange or "").strip().upper(),
                ),
                timeout=option_parameter_timeout,
            )
        except Exception as exc:
            raise MarketDataServiceError(
                f"Failed to fetch option parameter set for {normalized_symbol}: {exc}"
            ) from exc
        if not option_parameters:
            raise MarketDataServiceError(f"No option parameter set available for {normalized_symbol}")

        selected_parameter = _select_option_parameter_entry(option_parameters, preferred_exchange=exchange)
        expirations = list(selected_parameter.get("expirations") or [])
        selected_expiries = _select_option_expirations(
            expirations,
            target_dte_days=max(1, int(target_dte_days)),
            min_dte_days=max(0, int(min_dte_days)),
            max_dte_days=max(max_dte_days, min_dte_days),
        )
        if not selected_expiries:
            raise MarketDataServiceError(
                f"No option expiry matched the requested DTE window for {normalized_symbol}"
            )

        strikes = [
            float(value)
            for value in list(selected_parameter.get("strikes") or [])
            if isinstance(value, (int, float))
        ]
        selected_strikes = _select_nearby_strikes(
            strikes,
            reference_price=reference_price,
            count=max(1, int(strike_count)),
        )
        if not selected_strikes:
            raise MarketDataServiceError(f"No option strikes available for {normalized_symbol}")

        rights = _normalize_option_rights(right)
        contracts: list[dict[str, Any]] = []
        quote_semaphore = asyncio.Semaphore(4)

        async def _build_option_contract_snapshot(
            expiry: str,
            strike: float,
            item_right: str,
        ) -> dict[str, Any] | None:
            contract_params = ContractParams(
                symbol=normalized_symbol,
                sec_type="OPT",
                exchange=str(selected_parameter.get("exchange") or exchange or "SMART"),
                currency=(currency or getattr(qualified_underlying, "currency", None) or "USD"),
                last_trade_date_or_contract_month=expiry,
                strike=float(strike),
                right=item_right,
                multiplier=str(selected_parameter.get("multiplier") or "100"),
                trading_class=str(selected_parameter.get("tradingClass") or ""),
                metadata={
                    "exchange": str(selected_parameter.get("exchange") or exchange or "SMART"),
                    "currency": currency or getattr(qualified_underlying, "currency", None) or "USD",
                    "tradingClass": str(selected_parameter.get("tradingClass") or ""),
                    "multiplier": str(selected_parameter.get("multiplier") or "100"),
                },
            )
            built_contract = self._contract_factory.build(contract_params).contract
            try:
                qualified_contract = await asyncio.wait_for(
                    client.qualify_contract(built_contract),
                    timeout=qualification_timeout,
                )
            except Exception as exc:
                raise MarketDataServiceError(
                    f"Failed to qualify option contract {normalized_symbol} {expiry} {strike} {item_right}: {exc}"
                ) from exc

            snapshot: dict[str, Any] = {}
            if include_quotes:
                try:
                    async with quote_semaphore:
                        snapshot = await asyncio.wait_for(
                            client.request_option_snapshot(
                                qualified_contract,
                                snapshot_timeout=snapshot_timeout,
                            ),
                            timeout=snapshot_timeout + 1.0,
                        )
                except Exception as exc:
                    raise MarketDataServiceError(
                        f"Failed to load option snapshot {normalized_symbol} {expiry} {strike} {item_right}: {exc}"
                    ) from exc
                if not _option_snapshot_has_signal(snapshot):
                    raise MarketDataServiceError(
                        f"Option snapshot returned no market data for {normalized_symbol} {expiry} {strike} {item_right}"
                    )

            return {
                **_contract_debug_snapshot(qualified_contract),
                "expiry": expiry,
                "dte_days": _calculate_dte_days(expiry),
                "strike": float(strike),
                "right": item_right,
                "snapshot": snapshot,
            }

        tasks = [
            _build_option_contract_snapshot(expiry, strike, item_right)
            for expiry in selected_expiries
            for strike in selected_strikes
            for item_right in rights
        ]
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=False)
            contracts = [item for item in results if item is not None]

        return {
            "symbol": normalized_symbol,
            "generated_at": datetime.now(UTC).isoformat(),
            "source": "ib",
            "live_data": True,
            "underlying": {
                "contract": _contract_debug_snapshot(qualified_underlying),
                "snapshot": underlying_snapshot,
                "reference_price": reference_price,
            },
            "parameter_set": selected_parameter,
            "selected_expiries": selected_expiries,
            "selected_strikes": selected_strikes,
            "contracts": contracts,
            "notes": notes,
        }

    async def get_option_snapshot(
        self,
        *,
        symbol: str,
        expiry: str,
        strike: float,
        right: str,
        exchange: str | None = None,
        currency: str | None = None,
        multiplier: str | None = None,
        trading_class: str | None = None,
    ) -> dict[str, Any]:
        """Fetch a normalized option snapshot for a single contract."""

        base_timeout = _bounded_timeout(
            getattr(self.settings, "ib_connection_timeout", None),
            fallback=8.0,
            minimum=3.0,
            maximum=20.0,
        )
        qualification_timeout = _bounded_timeout(
            base_timeout / 2.0,
            fallback=4.0,
            minimum=2.0,
            maximum=8.0,
        )
        snapshot_timeout = _bounded_timeout(
            base_timeout / 3.0,
            fallback=2.0,
            minimum=1.0,
            maximum=3.0,
        )
        normalized_symbol = str(symbol or "").strip().upper()
        normalized_expiry = str(expiry or "").strip()
        normalized_right = str(right or "").strip().upper()
        try:
            client = await asyncio.wait_for(self._ensure_ib_client(), timeout=base_timeout)
        except Exception as exc:
            raise MarketDataServiceError(
                f"IB client unavailable for option snapshot {normalized_symbol} {normalized_expiry} {strike} {normalized_right}: {exc}"
            ) from exc
        if client is None:
            raise MarketDataServiceError("IB client unavailable for option snapshot queries")

        contract_params = ContractParams(
            symbol=normalized_symbol,
            sec_type="OPT",
            exchange=exchange or "SMART",
            currency=currency or "USD",
            last_trade_date_or_contract_month=normalized_expiry,
            strike=float(strike),
            right=normalized_right,
            multiplier=multiplier,
            trading_class=trading_class,
            metadata={
                "exchange": exchange or "SMART",
                "currency": currency or "USD",
                "tradingClass": trading_class,
                "multiplier": multiplier,
            },
        )
        built_contract = self._contract_factory.build(contract_params).contract
        try:
            qualified_contract = await asyncio.wait_for(
                client.qualify_contract(built_contract),
                timeout=qualification_timeout,
            )
        except Exception as exc:
            raise MarketDataServiceError(
                f"Failed to qualify option contract {symbol} {expiry} {strike} {right}: {exc}"
            ) from exc
        try:
            snapshot = await asyncio.wait_for(
                client.request_option_snapshot(
                    qualified_contract,
                    snapshot_timeout=snapshot_timeout,
                ),
                timeout=snapshot_timeout + 1.0,
            )
        except Exception as exc:
            raise MarketDataServiceError(
                f"Failed to fetch option snapshot {normalized_symbol} {normalized_expiry} {strike} {normalized_right}: {exc}"
            ) from exc
        if not _option_snapshot_has_signal(snapshot):
            raise MarketDataServiceError(
                f"Option snapshot returned no market data for {normalized_symbol} {normalized_expiry} {strike} {normalized_right}"
            )
        return {
            "symbol": normalized_symbol,
            "contract": _contract_debug_snapshot(qualified_contract),
            "snapshot": snapshot,
            "generated_at": datetime.now(UTC).isoformat(),
            "source": "ib",
            "live_data": True,
        }

    async def upsert_subscription(
        self,
        config: MarketDataSubscription,
        *,
        replace_subscription_id: str | None = None,
        owner_id: str | None = None,
        force_restart: bool = False,
    ) -> SubscriptionUpsertResult:
        """Create or update a subscription and start corresponding streams."""

        # Keep contract discovery within the caller's request budget. A broker
        # outage must produce a retryable 503 instead of holding subscription
        # creation until the gateway/client disconnects.
        qualification_timeout = _bounded_timeout(
            getattr(self.settings, "ib_connection_timeout", None),
            fallback=8.0, minimum=2.0, maximum=8.0,
        )
        try:
            async with asyncio.timeout(qualification_timeout):
                try:
                    await self._prepare_adapter_qualified_contract(config, recover=False)
                except ContractQualificationServiceUnavailableError as error:
                    cause = error.__cause__
                    if isinstance(cause, BrokerConnectionError) and cause.details.get("recovery_managed_by_runner") is True:
                        raise
                    LOGGER.info("Retrying subscription contract qualification for %s", config.subscription_id)
                    await asyncio.sleep(0.2)
                    await self._prepare_adapter_qualified_contract(config)
        except asyncio.TimeoutError as exc:
            LOGGER.warning(
                "market.contract.qualification.timeout",
                extra={"event": "market.contract.qualification.timeout",
                       "symbol": config.symbol, "operation": "subscription_start",
                       "timeout_seconds": qualification_timeout,
                       "stage": "adapter_contract_qualification"},
            )
            raise ContractQualificationServiceUnavailableError(
                f"Broker contract qualification timed out for {config.subscription_id}; retry when broker is available"
            ) from exc

        owner_key = _normalise_owner_id(owner_id)
        subscription_id = config.subscription_id
        requested_bars = bool(config.enable_bars)
        requested_latest_price = bool(config.enable_latest_price)
        if subscription_id in self._dom_unsupported:
            config.enable_dom = False

        handles_to_stop: list[tuple[_SubscriptionHandle, str]] = []
        replaced_subscription_id: str | None = None
        upgrade_handle: _SubscriptionHandle | None = None
        upgrade_features: list[str] = []
        owners_to_assign: dict[str, SubscriptionFeatureState] | None = None
        existing_handle_to_stop: _SubscriptionHandle | None = None
        existing_stop_reason = "replaced"
        plan_action: str | None = None

        async with self._subscriptions_lock:
            merged_replacement_owners: dict[str, SubscriptionFeatureState] | None = None
            if replace_subscription_id and replace_subscription_id != subscription_id:
                replaced_subscription_id = replace_subscription_id
                replaced_handle = self._subscriptions.pop(replace_subscription_id, None)
                if replaced_handle is not None:
                    handles_to_stop.append((replaced_handle, "replaced_subscription"))
                replaced_owners = self._subscription_owners.pop(replace_subscription_id, None)
                replaced_passive = self._passive_configs.pop(replace_subscription_id, None)
                merged_replacement_owners = _merge_owner_maps(
                    replaced_owners,
                    replaced_passive.owners if replaced_passive else None,
                )

            passive_record = self._passive_configs.get(subscription_id)
            existing_handle = self._subscriptions.get(subscription_id)

            baseline_owners = _merge_owner_maps(
                self._subscription_owners.get(subscription_id, {}),
                merged_replacement_owners,
                passive_record.owners if passive_record else None,
            )

            owner_state = baseline_owners.setdefault(
                owner_key, SubscriptionFeatureState()
            )
            owner_state.add_reference(owner_key, config)

            (
                dom_required,
                ticker_required,
                latest_price_required,
                bars_required,
            ) = _aggregate_feature_flags(baseline_owners)
            metadata_summary = _aggregate_owner_metadata(existing_handle, baseline_owners)
            config.enable_dom = dom_required
            config.enable_ticker = ticker_required
            config.enable_latest_price = latest_price_required
            config.enable_bars = bars_required
            config.metadata = metadata_summary or None
            if config.enable_bars and not config.bar_timeframe:
                config.bar_timeframe = config.resolved_bar_timeframe(self.settings)

            if existing_handle is not None:
                existing_config = existing_handle.config
                if bars_required and not requested_bars:
                    config.bar_channel = existing_config.bar_channel
                    config.bar_throttle_seconds = existing_config.bar_throttle_seconds
                    config.bar_size = existing_config.bar_size
                    config.bar_duration = existing_config.bar_duration
                    config.bar_what_to_show = existing_config.bar_what_to_show
                    config.bar_use_rth = existing_config.bar_use_rth
                    config.keep_up_to_date = existing_config.keep_up_to_date
                    config.bar_timeframe = existing_config.bar_timeframe
                if _is_default_index_future_root_config(config):
                    config.contract = None
                    config.metadata = _strip_stale_index_future_contract_metadata(config.metadata)
                elif config.contract is None:
                    config.contract = existing_handle.contract or existing_config.contract
                existing_sec_type = (existing_config.sec_type or "STK").upper()
                current_sec_type = (config.sec_type or "STK").upper()
                if current_sec_type == "STK":
                    merged_metadata: dict[str, Any] = {}
                    if isinstance(existing_config.metadata, Mapping):
                        merged_metadata.update(
                            _flatten_subscription_metadata(existing_config.metadata)
                        )
                    if isinstance(config.metadata, Mapping):
                        merged_metadata.update(
                            _flatten_subscription_metadata(config.metadata)
                        )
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
                    self._passive_configs.pop(subscription_id, None)
                    upgrade_handle = existing_handle
                    upgrade_features = []
                    if config.enable_dom and not existing_config.enable_dom:
                        upgrade_features.append("dom")
                    if (
                        config.enable_ticker or getattr(config, "enable_latest_price", False)
                    ) and not (
                            existing_config.enable_ticker
                            or getattr(existing_config, "enable_latest_price", False)
                    ):
                        upgrade_features.append("ticker")
                    if config.enable_bars and not existing_config.enable_bars:
                        upgrade_features.append("bars")
                    metadata_changed = not _metadata_equal(
                        existing_config.metadata, config.metadata
                    )
                    existing_handle.config = config
                    self._subscription_owners[subscription_id] = baseline_owners
                    if force_restart:
                        plan_action = "restart"
                    elif (
                        not upgrade_features
                        and requested_latest_price
                        and self._latest_price_stream_needs_recovery(
                            existing_handle,
                            stale_after_seconds=10.0,
                        )
                    ):
                        plan_action = "recover_stale_latest_price"
                    elif not upgrade_features and not metadata_changed:
                        self._ensure_handle_streams(existing_handle)
                        self._ensure_stream_watchdog()
                        return SubscriptionUpsertResult(
                            subscription_id=subscription_id,
                            created_new_stream=False,
                        )
                    else:
                        plan_action = "upgrade"
                else:
                    owners_to_assign = _clone_owner_state_map(baseline_owners)
                    self._subscription_owners.pop(subscription_id, None)
                    plan_action = "replace"
                    existing_handle_to_stop = existing_handle
                    existing_stop_reason = "configuration_changed"
            else:
                plan_action = "start"
                owners_to_assign = _clone_owner_state_map(baseline_owners)
                self._passive_configs.pop(subscription_id, None)
                self._subscription_owners.pop(subscription_id, None)

        if plan_action == "upgrade" and upgrade_handle is not None:
            if "bars" in upgrade_features:
                self._ensure_bootstrap_task(
                    upgrade_handle,
                    reason="subscription_upgrade",
                )
            self._ensure_handle_streams(
                upgrade_handle,
                start_bars="bars" not in upgrade_features,
            )
            self._ensure_stream_watchdog()
            return SubscriptionUpsertResult(
                subscription_id=subscription_id,
                created_new_stream=False,
            )

        if plan_action == "recover_stale_latest_price" and upgrade_handle is not None:
            await self._restart_stream(upgrade_handle, "latest_price")
            self._ensure_stream_watchdog()
            return SubscriptionUpsertResult(
                subscription_id=subscription_id,
                created_new_stream=False,
            )

        if plan_action == "restart" and upgrade_handle is not None:
            restart_streams = tuple(
                stream
                for stream, enabled in self._active_streams_for_handle(
                    upgrade_handle,
                    baseline_owners,
                ).items()
                if enabled
            )
            escalated = await self._record_external_stream_restart_attempts(
                upgrade_handle,
                restart_streams,
                reason="subscription_force_restart",
            )
            if escalated:
                self._ensure_stream_watchdog()
                return SubscriptionUpsertResult(
                    subscription_id=subscription_id,
                    created_new_stream=False,
                )
            try:
                await upgrade_handle.stop(reason="restart_request")
            except Exception:
                LOGGER.exception(
                    "Failed to stop subscription %s during restart",
                    subscription_id,
                )
            if upgrade_handle.config.enable_bars:
                self._ensure_bootstrap_task(
                    upgrade_handle,
                    reason="subscription_restart",
                )
            self._forget_price_entitlement_rejection(upgrade_handle.contract)
            await upgrade_handle.start(start_bars=True)
            self._ensure_stream_watchdog()
            return SubscriptionUpsertResult(
                subscription_id=subscription_id,
                created_new_stream=False,
            )

        if plan_action not in {"start", "replace"}:
            return SubscriptionUpsertResult(
                subscription_id=subscription_id,
                created_new_stream=False,
            )

        owners_to_assign = owners_to_assign or {}
        try:
            contract = await asyncio.wait_for(
                self._resolve_contract(config), timeout=qualification_timeout,
            )
        except asyncio.TimeoutError as exc:
            raise ContractQualificationServiceUnavailableError(
                f"Broker contract resolution timed out for {config.subscription_id}; retry when broker is available"
            ) from exc
        new_handle = _SubscriptionHandle(self, config, contract)

        handle_to_start: _SubscriptionHandle | None = None
        created_new_stream = False
        async with self._subscriptions_lock:
            current_handle = self._subscriptions.get(subscription_id)
            if plan_action == "replace":
                if current_handle is not existing_handle_to_stop:
                    merged = _merge_owner_maps(
                        self._subscription_owners.get(subscription_id, {}),
                        owners_to_assign,
                    )
                    self._subscription_owners[subscription_id] = merged
                else:
                    self._subscriptions[subscription_id] = new_handle
                    self._subscription_owners[subscription_id] = _clone_owner_state_map(
                        owners_to_assign
                    )
                    self._passive_configs.pop(subscription_id, None)
                    self._dom_processors.pop(subscription_id, None)
                    self._cancel_bar_close_confirmation_task(subscription_id)
                    handle_to_start = new_handle
                    if existing_handle_to_stop is not None:
                        handles_to_stop.append((existing_handle_to_stop, existing_stop_reason))
            else:  # start
                if current_handle is None:
                    self._subscriptions[subscription_id] = new_handle
                    self._subscription_owners[subscription_id] = _clone_owner_state_map(
                        owners_to_assign
                    )
                    self._passive_configs.pop(subscription_id, None)
                    self._dom_processors.pop(subscription_id, None)
                    handle_to_start = new_handle
                else:
                    merged = _merge_owner_maps(
                        self._subscription_owners.get(subscription_id, {}),
                        owners_to_assign,
                    )
                    self._subscription_owners[subscription_id] = merged

        if replaced_subscription_id and replaced_subscription_id != subscription_id:
            self._cancel_bar_close_confirmation_task(replaced_subscription_id)
            self._clear_subscription_stream_tracking(replaced_subscription_id)
            async with self._state_lock:
                self._latest_dom.pop(replaced_subscription_id, None)
                self._latest_ticker.pop(replaced_subscription_id, None)
                self._latest_price.pop(replaced_subscription_id, None)
                self._latest_bar.pop(replaced_subscription_id, None)
                self._historical_bars.pop(replaced_subscription_id, None)
                self._bar_closed_publish_logged = {
                    key
                    for key in self._bar_closed_publish_logged
                    if key[0] != replaced_subscription_id
                }
                self._dom_processors.pop(replaced_subscription_id, None)

        if handle_to_start is not None:
            if plan_action == "start":
                # Passive subscriptions can be reactivated under the same ID.
                # Never carry freshness/restart marks from the previous handle.
                self._clear_subscription_stream_tracking(subscription_id)
            self._ensure_bootstrap_task(
                handle_to_start,
                reason="subscription_start",
            )
            if force_restart:
                self._forget_price_entitlement_rejection(handle_to_start.contract)
            await handle_to_start.start(start_bars=True)
            self._ensure_stream_watchdog()
            created_new_stream = True

        for previous_handle, stop_reason in handles_to_stop:
            if previous_handle is not handle_to_start:
                self._cancel_bootstrap_task(previous_handle.config.subscription_id)
                await previous_handle.stop(reason=stop_reason)

        return SubscriptionUpsertResult(
            subscription_id=subscription_id,
            created_new_stream=created_new_stream,
        )

    def _latest_price_stream_needs_recovery(
        self,
        handle: _SubscriptionHandle,
        *,
        stale_after_seconds: float,
    ) -> bool:
        """Decide whether an idempotent start needs to repair the live stream."""

        if "latest_price" in handle.blocked_streams:
            return False
        task = handle.ticker_task
        if task is None or task.done():
            return True
        if self._display_only_quote(handle, self._subscription_owners.get(handle.config.subscription_id, {})):
            return False
        last_push = self._stream_push_marks.get(
            handle.config.subscription_id,
            {},
        ).get("latest_price")
        if last_push is not None:
            return (
                datetime.now(UTC) - last_push
            ).total_seconds() > stale_after_seconds
        started_at = handle.stream_started_at("latest_price")
        return bool(
            started_at is not None
            and monotonic() - started_at > stale_after_seconds
        )

    def _clear_subscription_stream_tracking(self, subscription_id: str) -> None:
        """Discard runtime-only watchdog state when a subscription lifecycle ends."""
        self._subscription_payload_events.notify(subscription_id)

        for marks in (
            self._stream_resubscribe_attempts,
            self._stream_push_marks,
            self._stream_restart_counts,
            self._stream_restart_marks,
            self._stream_stale_log_marks,
            self._stream_deferred_log_marks,
            self._stream_stale_escalation_marks,
            self._native_latest_price,
        ):
            marks.pop(subscription_id, None)
        self._latest_price_snapshot_fallback_marks.pop(subscription_id, None)
        for key in tuple(self._ib_competing_sessions):
            if key[0] == subscription_id:
                self._ib_competing_sessions.pop(key, None)

    async def remove_subscription(
        self,
        subscription_id: str,
        *,
        owner_id: str | None = None,
        timeframe: str | None = None,
        streams: Iterable[str] | None = None,
        source: str | None = None,
    ) -> None:
        """Stop and remove a subscription for a specific owner."""

        owner_key = _normalise_owner_id(owner_id)
        normalised_streams: tuple[str, ...] = ()
        if streams is not None:
            normalised_streams = tuple(
                token
                for token in (
                    (_normalise_string(stream) or "").lower()
                    for stream in streams
                )
                if token
            )
            if not normalised_streams:
                raise SubscriptionNotFoundError(
                    f"subscription {subscription_id} not found"
                )
        handle_to_stop: _SubscriptionHandle | None = None
        handle_for_disable: _SubscriptionHandle | None = None
        stop_reason: str | None = None
        features_to_disable: list[str] = []

        async with self._subscriptions_lock:
            handle = self._subscriptions.get(subscription_id)
            if handle is not None:
                owners = self._subscription_owners.get(subscription_id, {})
                owner_state = owners.get(owner_key)
                if owner_state is None or owner_state.reference_count == 0:
                    passive_record = self._passive_configs.get(subscription_id)
                    if passive_record is None:
                        raise SubscriptionNotFoundError(f"subscription {subscription_id} not found")
                    passive_owner_state = passive_record.owners.get(owner_key)
                    if passive_owner_state is None or passive_owner_state.reference_count == 0:
                        raise SubscriptionNotFoundError(f"subscription {subscription_id} not found")
                    if normalised_streams:
                        disabled_passive = passive_owner_state.disable_streams(
                            normalised_streams,
                            source=source,
                            timeframe=timeframe,
                        )
                        if not disabled_passive:
                            raise SubscriptionNotFoundError(
                                f"subscription {subscription_id} not found"
                            )
                    else:
                        removed_passive = passive_owner_state.remove_reference(
                            source=source,
                            timeframe=timeframe,
                            streams=normalised_streams,
                        )
                        if removed_passive is None:
                            raise SubscriptionNotFoundError(
                                f"subscription {subscription_id} not found"
                            )
                    if passive_owner_state.is_empty:
                        passive_record.owners.pop(owner_key, None)
                    if passive_record.owners:
                        (
                            dom_required,
                            ticker_required,
                            latest_price_required,
                            bars_required,
                        ) = _aggregate_feature_flags(passive_record.owners)
                        passive_record.config.enable_dom = dom_required
                        passive_record.config.enable_ticker = ticker_required
                        passive_record.config.enable_latest_price = latest_price_required
                        passive_record.config.enable_bars = bars_required
                        proxy_handle = SimpleNamespace(
                            config=passive_record.config,
                            bar_request_id=None,
                            dom_request_id=None,
                            ticker_request_id=None,
                        )
                        metadata_summary = _aggregate_owner_metadata(
                            proxy_handle, passive_record.owners
                        )
                        passive_record.config.metadata = metadata_summary or None
                    else:
                        passive_record.config.enable_dom = False
                        passive_record.config.enable_ticker = False
                        passive_record.config.enable_latest_price = False
                        passive_record.config.enable_bars = False
                        passive_record.config.metadata = None
                    return

                if normalised_streams:
                    disabled = owner_state.disable_streams(
                        normalised_streams, source=source, timeframe=timeframe
                    )
                    if not disabled:
                        raise SubscriptionNotFoundError(
                            f"subscription {subscription_id} not found"
                        )
                else:
                    removed = owner_state.remove_reference(
                        source=source,
                        timeframe=timeframe,
                        streams=normalised_streams,
                    )
                    if removed is None:
                        raise SubscriptionNotFoundError(
                            f"subscription {subscription_id} not found"
                        )
                if owner_state.is_empty:
                    owners.pop(owner_key, None)
                if not owners:
                    self._subscriptions.pop(subscription_id, None)
                    self._subscription_owners.pop(subscription_id, None)
                    self._dom_processors.pop(subscription_id, None)
                    handle.config.enable_dom = False
                    handle.config.enable_ticker = False
                    handle.config.enable_latest_price = False
                    handle.config.enable_bars = False
                    handle.config.metadata = None
                    self._passive_configs[subscription_id] = _PassiveSubscriptionRecord(
                        config=handle.config,
                        owners={},
                    )
                    handle_to_stop = handle
                    stop_reason = f"owner_release:{owner_key}"
                else:
                    (
                        dom_required,
                        ticker_required,
                        latest_price_required,
                        bars_required,
                    ) = _aggregate_feature_flags(owners)
                    metadata_summary = _aggregate_owner_metadata(handle, owners)
                    if not bars_required and handle.config.enable_bars:
                        features_to_disable.append("bars")
                    if not dom_required and handle.config.enable_dom:
                        features_to_disable.append("dom")
                    if (
                        not ticker_required
                        and not latest_price_required
                        and handle.config.enable_ticker
                    ):
                        features_to_disable.append("ticker")
                    handle.config.enable_dom = dom_required
                    handle.config.enable_ticker = ticker_required
                    handle.config.enable_latest_price = latest_price_required
                    handle.config.enable_bars = bars_required
                    handle.config.metadata = metadata_summary or None
                    self._subscription_owners[subscription_id] = owners
                    handle_for_disable = handle
            else:
                passive = self._passive_configs.get(subscription_id)
                if passive is None:
                    raise SubscriptionNotFoundError(
                        f"subscription {subscription_id} not found"
                    )
                owner_state = passive.owners.get(owner_key)
                if owner_state is None:
                    raise SubscriptionNotFoundError(
                        f"subscription {subscription_id} not found"
                    )
                if normalised_streams:
                    disabled = owner_state.disable_streams(
                        normalised_streams, source=source, timeframe=timeframe
                    )
                    if not disabled:
                        raise SubscriptionNotFoundError(
                            f"subscription {subscription_id} not found"
                        )
                else:
                    removed = owner_state.remove_reference(
                        source=source,
                        timeframe=timeframe,
                        streams=normalised_streams,
                    )
                    if removed is None:
                        raise SubscriptionNotFoundError(
                            f"subscription {subscription_id} not found"
                        )
                if owner_state.is_empty:
                    passive.owners.pop(owner_key, None)
                if passive.owners:
                    (
                        dom_required,
                        ticker_required,
                        latest_price_required,
                        bars_required,
                    ) = _aggregate_feature_flags(passive.owners)
                    passive.config.enable_dom = dom_required
                    passive.config.enable_ticker = ticker_required
                    passive.config.enable_latest_price = latest_price_required
                    passive.config.enable_bars = bars_required
                    proxy_handle = SimpleNamespace(
                        config=passive.config,
                        bar_request_id=None,
                        dom_request_id=None,
                        ticker_request_id=None,
                    )
                    metadata_summary = _aggregate_owner_metadata(
                        proxy_handle, passive.owners
                    )
                    passive.config.metadata = metadata_summary or None
                else:
                    passive.config.enable_dom = False
                    passive.config.enable_ticker = False
                    passive.config.enable_latest_price = False
                    passive.config.enable_bars = False
                    passive.config.metadata = None
                return

        if handle_to_stop is not None:
            self._cancel_bootstrap_task(subscription_id)
            self._cancel_bar_close_confirmation_task(subscription_id)
            await handle_to_stop.stop(reason=stop_reason or "owner_release")
            self._clear_subscription_stream_tracking(subscription_id)
            async with self._state_lock:
                self._latest_dom.pop(subscription_id, None)
                self._latest_ticker.pop(subscription_id, None)
                self._latest_price.pop(subscription_id, None)
                self._latest_bar.pop(subscription_id, None)
                self._historical_bars.pop(subscription_id, None)
                self._bar_closed_publish_logged = {
                    key
                    for key in self._bar_closed_publish_logged
                    if key[0] != subscription_id
                }
                self._dom_processors.pop(subscription_id, None)
            return

        if handle_for_disable is None or not features_to_disable:
            return

        await self._stop_disabled_stream_tasks(
            handle_for_disable,
            streams=features_to_disable,
        )

    async def _stop_disabled_stream_tasks(
        self,
        handle: _SubscriptionHandle,
        *,
        streams: Iterable[str],
    ) -> None:
        for feature in streams:
            if feature == "bars":
                await handle.stop_bar_stream()
            elif feature == "dom":
                await handle.stop_dom_stream()
            elif feature == "ticker":
                await handle.stop_ticker_stream()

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

    async def get_latest_ticker(
        self,
        subscription_id: str,
        *,
        force_refresh: bool = False,
        snapshot: bool | None = None,
    ) -> Mapping[str, Any] | None:
        if not force_refresh:
            async with self._state_lock:
                return self._latest_ticker.get(subscription_id)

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

    async def get_latest_price(
        self,
        subscription_id: str,
        *,
        force_refresh: bool = False,
        snapshot: bool | None = None,
    ) -> Mapping[str, Any] | None:
        async with self._state_lock:
            payload = self._latest_price.get(subscription_id)
            cached_payload = dict(payload) if payload is not None else None
        if not force_refresh:
            return cached_payload
        if cached_payload is not None and cached_payload.get("price") is not None:
            effective_staleness_seconds = _latest_price_effective_staleness_seconds(
                cached_payload,
                now=datetime.now(UTC),
            )
            if (
                effective_staleness_seconds is not None
                and effective_staleness_seconds <= 10.0
            ):
                return cached_payload

        config, is_active = await self._get_subscription_config(subscription_id)
        if config is None or not config.symbol:
            raise RealTimeDataUnavailableError(
                f"Subscription {subscription_id} is not registered",
                reason="subscription_missing",
            )
        return await self._fetch_latest_price_snapshot(
            config=config,
            is_active=is_active,
            symbol=config.symbol,
            sec_type=config.sec_type,
            exchange=config.exchange,
            currency=config.currency,
            local_symbol=config.local_symbol,
        )

    async def _fetch_latest_price_snapshot(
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
        # Historical requests may wait for pacing/concurrency gates or the
        # broker's 300-second history timeout. Interactive price reads must
        # finish before the gateway's downstream request timeout (20 seconds).
        snapshot_sec_type = config.sec_type if config else infer_security_type(symbol, sec_type, {})
        snapshot_config = config or MarketDataSubscription(
            symbol=symbol,
            sec_type=snapshot_sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
            # A symbol-only equity lookup has no subscription session to inherit.
            bar_use_rth=False if snapshot_sec_type == "STK" else None,
            enable_latest_price=True,
            enable_dom=False,
            enable_ticker=False,
            enable_bars=False,
        )
        subscription_id = snapshot_config.subscription_id
        try:
            async with asyncio.timeout(_LATEST_PRICE_SNAPSHOT_TIMEOUT_SECONDS):
                async with self._live_request_lock(
                    stream="latest_price_snapshot", symbol=subscription_id,
                ):
                    async with self._state_lock:
                        cached = self._latest_price.get(subscription_id)
                        cached = dict(cached) if cached is not None else None
                    age = _latest_price_effective_staleness_seconds(
                        cached, now=datetime.now(UTC),
                    )
                    if (
                        cached is not None
                        and cached.get("price") is not None
                        and age is not None
                        and age <= 10.0
                    ):
                        return cached
                    try:
                        async with asyncio.timeout(_LATEST_PRICE_HISTORY_TIMEOUT_SECONDS):
                            history = await self._fetch_latest_price_bar_snapshot(
                                config=snapshot_config, is_active=is_active, symbol=symbol,
                                sec_type=sec_type, exchange=exchange,
                                currency=currency, local_symbol=local_symbol,
                            )
                    except TimeoutError:
                        history = None
                        history_timed_out = True
                        LOGGER.warning(
                            "Latest price history timed out for %s; requesting ticker snapshot", symbol,
                        )
                    else:
                        history_timed_out = False
                        if history is not None and history.get("reason") != "ib_no_data":
                            return history
                    ticker = await self._fetch_ticker_snapshot(
                        config=snapshot_config, is_active=is_active, symbol=symbol,
                        sec_type=sec_type, exchange=exchange, currency=currency,
                        local_symbol=local_symbol, snapshot=True,
                    )
                    if ticker is not None:
                        price = _build_latest_price_payload(ticker, observed_at=datetime.now(UTC))
                        if price.get("price") is not None:
                            return price
                    if history_timed_out:
                        raise RealTimeDataUnavailableError(
                            f"No broker price available for {symbol}", reason="broker_no_data",
                        )
                    return history
        except TimeoutError as exc:
            raise RealTimeDataUnavailableError(
                f"Latest price snapshot timed out for {symbol}", reason="broker_request_timeout",
            ) from exc

    async def _fetch_latest_price_bar_snapshot(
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
            enable_latest_price=True,
            enable_dom=False,
            enable_ticker=False,
            enable_bars=False,
        )
        await self._prepare_adapter_qualified_contract(snapshot_config)
        bar_snapshot_config = replace(
            _latest_price_bar_config(snapshot_config),
            keep_up_to_date=False,
        )
        try:
            contract = await self._resolve_contract(bar_snapshot_config)
        except ContractQualificationServiceUnavailableError as exc:
            raise RealTimeDataUnavailableError(
                f"Broker client unavailable for latest price snapshot {snapshot_config.symbol}",
                reason="broker_unavailable",
            ) from exc
        except MarketDataServiceError as exc:
            if "Failed to start broker runner supervisor" not in str(exc):
                raise
            raise RealTimeDataUnavailableError(
                f"Broker client unavailable for latest price snapshot {snapshot_config.symbol}",
                reason="broker_unavailable",
            ) from exc
        client = await self._ensure_ib_client()
        if client is None:
            if self.settings.allow_degraded_mode:
                placeholder = self._build_placeholder_snapshot(
                    bar_snapshot_config,
                    kind="bar",
                    reason="ib_unavailable",
                )
                latest_price_placeholder = _build_latest_price_payload_from_bar(
                    placeholder,
                    observed_at=datetime.now(UTC),
                    subscription_id=snapshot_config.subscription_id,
                )
                async with self._state_lock:
                    self._latest_price[snapshot_config.subscription_id] = latest_price_placeholder
                if not is_active:
                    await self._store_passive_config(snapshot_config)
                return latest_price_placeholder
            raise RealTimeDataUnavailableError(
                "Broker client unavailable for latest price snapshot",
                reason="broker_unavailable",
            )

        if self._uses_latest_price_snapshot(snapshot_config):
            try:
                ticker = await client.request_market_snapshot(contract)
            except Exception as exc:
                LOGGER.exception(
                    "Failed to fetch adapter latest price snapshot for symbol lookup: %s",
                    snapshot_config.subscription_id,
                )
                raise RealTimeDataUnavailableError(
                    f"Failed to fetch latest price snapshot from broker for {snapshot_config.symbol}",
                    reason="broker_request_failed",
                ) from exc
            ticker_payload = {
                **dict(ticker),
                "subscription_id": snapshot_config.subscription_id,
                "symbol": snapshot_config.symbol,
                "sec_type": snapshot_config.sec_type,
                "exchange": snapshot_config.exchange,
                "currency": snapshot_config.currency,
                "local_symbol": snapshot_config.local_symbol,
            }
            latest_price_payload = _build_latest_price_payload(
                ticker_payload,
                observed_at=datetime.now(UTC),
            )
            latest_price_payload['delivery_kind'] = 'READ'
            async with self._state_lock:
                self._latest_price[snapshot_config.subscription_id] = latest_price_payload
            if not is_active:
                await self._store_passive_config(snapshot_config)
            return latest_price_payload

        timeframe = _LATEST_PRICE_BAR_TIMEFRAME
        async with self._live_request_lock(
            stream="latest_price",
            symbol=snapshot_config.symbol,
            timeframe=timeframe,
        ):
            if self._has_live_request_claim(
                stream="latest_price",
                symbol=snapshot_config.symbol,
                timeframe=timeframe,
            ):
                payload = await self._wait_for_live_payload(
                    subscription_id=snapshot_config.subscription_id,
                    payload_kind="latest_price",
                )
                if payload is not None:
                    return payload

            historical_gate = self._historical_gate
            try:
                async with self._claim_live_request(
                    stream="historical_bars",
                    symbol=snapshot_config.symbol,
                    timeframe=timeframe,
                ):
                    async with _optional_historical_gate(historical_gate, priority=True):
                        bars = await client.get_historical_data(
                            contract,
                            end_datetime="",
                            duration=bar_snapshot_config.resolved_bar_duration(self.settings),
                            bar_size=bar_snapshot_config.resolved_bar_size(self.settings),
                            what_to_show=bar_snapshot_config.resolved_bar_what_to_show(self.settings),
                            use_rth=bar_snapshot_config.resolved_bar_use_rth(self.settings),
                        )
            except Exception as exc:
                LOGGER.exception(
                    "Failed to fetch latest price bar snapshot for symbol lookup: %s",
                    snapshot_config.subscription_id,
                )
                raise RealTimeDataUnavailableError(
                    f"Failed to fetch latest price bar snapshot from broker for {snapshot_config.symbol}",
                    reason="broker_request_failed",
                ) from exc

        if not bars:
            placeholder = self._build_placeholder_snapshot(
                bar_snapshot_config,
                kind="bar",
                reason="ib_no_data",
            )
            latest_price_placeholder = _build_latest_price_payload_from_bar(
                placeholder,
                observed_at=datetime.now(UTC),
                subscription_id=snapshot_config.subscription_id,
            )
            async with self._state_lock:
                self._latest_price[snapshot_config.subscription_id] = latest_price_placeholder
            if not is_active:
                await self._store_passive_config(snapshot_config)
            return latest_price_placeholder

        bar_handle = _SubscriptionHandle(self, bar_snapshot_config, contract)
        bar_record = _bar_to_dict(bars[-1])
        latest_bar_payload = self._serialize_bar_update(bar_handle, bar_record)
        latest_price_payload = _build_latest_price_payload_from_bar(
            latest_bar_payload,
            observed_at=datetime.now(UTC),
            subscription_id=snapshot_config.subscription_id,
        )
        latest_price_payload['delivery_kind'] = 'READ'
        async with self._state_lock:
            self._latest_price[snapshot_config.subscription_id] = latest_price_payload
        if not is_active:
            await self._store_passive_config(snapshot_config)
        return latest_price_payload

    async def get_latest_bar(
        self,
        subscription_id: str,
        *,
        force_refresh: bool = False,
    ) -> Mapping[str, Any] | None:
        if not force_refresh:
            async with self._state_lock:
                latest = self._latest_bar.get(subscription_id)
                if latest is not None:
                    return latest
                history = self._historical_bars.get(subscription_id)
                if history:
                    return history[-1]

        config, is_active = await self._get_subscription_config(subscription_id)
        if config is None or not config.symbol:
            raise RealTimeDataUnavailableError(
                f"Subscription {subscription_id} is not registered",
                reason="subscription_missing",
            )

        # A chart/cache read must not turn a cold subscription into a blocking
        # broker historical request. The owning stream fills this cache; callers
        # that intentionally want a broker snapshot opt in with force_refresh.
        if not force_refresh:
            return None

        return await self._fetch_bar_snapshot(
            config=config,
            is_active=is_active,
            symbol=config.symbol,
            timeframe=config.bar_timeframe,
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
            self._dom_unsupported.add(subscription_id)
            handle = self._subscriptions.get(subscription_id)
            if handle is not None:
                handle.config.enable_dom = False
                owners = self._subscription_owners.get(subscription_id)
                if owners:
                    for state in owners.values():
                        if state.dom:
                            state.dom = 0
                        for attachment in state._references:
                            attachment.enable_dom = False
            record = self._passive_configs.get(subscription_id)
            if record is not None:
                record.config.enable_dom = False

    async def get_latest_bar_by_symbol(
        self,
        symbol: str,
        *,
        timeframe: str | None = None,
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
                timeframe=timeframe,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                local_symbol=local_symbol,
                require_active=False,
                required_capability="bars",
            )
        except SymbolSubscriptionNotFoundError:
            pass

        if not ensure_snapshot:
            if config is not None:
                latest = await self.get_latest_bar(config.subscription_id, force_refresh=False)
                if latest is not None:
                    return latest
            # Chart backfills also retain bars without an active bars owner.
            # Only unfiltered, explicitly timed reads can use that symbol-keyed
            # dataset; it cannot prove a requested native contract identity.
            timeframe_key = _coerce_supported_bar_timeframe(timeframe) if timeframe else None
            if timeframe_key and all(value is None for value in (sec_type, exchange, currency, local_symbol)):
                manager = getattr(self, "_history_cache_manager", None)
                reader = getattr(manager, "latest_bar", None)
                if callable(reader):
                    try:
                        latest = await reader(symbol=symbol, timeframe=timeframe_key)
                        now = datetime.now(UTC)
                        if (
                            latest is not None
                            and timeframe_key == "bar_1d"
                            and (stamp := _parse_iso_timestamp(latest.get("timestamp"))) is not None
                            and stamp > now
                        ):
                            recent = await manager.read_bars(
                                symbol=symbol, timeframe=timeframe_key,
                                start=now - timedelta(days=7), end=now,
                            )
                            latest = recent[-1] if recent else None
                    except Exception as exc:
                        raise RealTimeDataUnavailableError(
                            "Historical bar cache is unavailable", reason="cache_unavailable",
                        ) from exc
                    if latest is not None:
                        return {
                            **latest, "symbol": symbol.strip().upper(),
                            "subscription_id": f"{symbol.strip().upper()}|{timeframe_key}",
                        }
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
            timeframe=timeframe,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
        )

    async def get_forming_bar(
        self, symbol: str, *, subscription_id: str | None = None, timeframe: str | None = None,
        sec_type: str | None = None, exchange: str | None = None, currency: str | None = None,
        local_symbol: str | None = None,
    ) -> Mapping[str, Any] | None:
        if subscription_id is None:
            try:
                config, _ = await self._resolve_subscription(
                    symbol, timeframe=timeframe, sec_type=sec_type, exchange=exchange,
                    currency=currency, local_symbol=local_symbol, require_active=True, required_capability="bars",
                )
            except SymbolSubscriptionNotFoundError:
                return None
            subscription_id = config.subscription_id
        handle = self._subscriptions.get(subscription_id)
        bar = handle.forming_bar if handle is not None and handle.config.enable_bars else None
        if bar is None or datetime.now(UTC) >= bar["end"]:
            return None
        return bar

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
            symbol_key = symbol.strip().upper()
            sec_type_key = sec_type.upper() if sec_type else None
            exchange_key = exchange.upper() if exchange else None
            currency_key = currency.upper() if currency else None
            local_symbol_key = normalize_contract_local_symbol(local_symbol)

            async with self._subscriptions_lock:
                active_matches: list[tuple[MarketDataSubscription, bool]] = []
                for handle in self._subscriptions.values():
                    candidate = handle.config
                    if _config_matches(
                        candidate,
                        symbol_key,
                        None,
                        sec_type_key,
                        exchange_key,
                        currency_key,
                        local_symbol_key,
                    ):
                        active_matches.append((candidate, True))

                passive_matches: list[tuple[MarketDataSubscription, bool]] = []
                for record in self._passive_configs.values():
                    candidate = record.config
                    if candidate.subscription_id in {
                        cfg.subscription_id for cfg, _ in active_matches
                    }:
                        continue
                    if _config_matches(
                        candidate,
                        symbol_key,
                        None,
                        sec_type_key,
                        exchange_key,
                        currency_key,
                        local_symbol_key,
                    ):
                        passive_matches.append((candidate, False))

            candidates = [*active_matches, *passive_matches]
            if candidates:
                dom_candidates = [entry for entry in candidates if entry[0].enable_dom]
                if dom_candidates:
                    candidates = dom_candidates

            if not candidates:
                raise SymbolSubscriptionNotFoundError(
                    _format_not_found_message(
                        symbol_key,
                        None,
                        sec_type_key,
                        exchange_key,
                        currency_key,
                        local_symbol_key,
                    )
                )
            if len(candidates) > 1:
                raise SymbolSubscriptionAmbiguousError(
                    _format_ambiguous_message(
                        symbol_key,
                        None,
                        sec_type_key,
                        exchange_key,
                        currency_key,
                        local_symbol_key,
                        [cfg.subscription_id for cfg, _ in candidates],
                    )
                )
            config, is_active = candidates[0]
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
                # Latest-price subscriptions populate the ticker cache too.
                # Keep their contract and session policy for a symbol read.
                required_capability="price_quote",
            )
        except SymbolSubscriptionNotFoundError:
            pass

        if config is not None and not ensure_snapshot:
            return await self.get_latest_ticker(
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

    async def get_latest_price_by_symbol(
        self,
        symbol: str,
        *,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        ensure_snapshot: bool = True,
        snapshot: bool = True,
        force_refresh: bool = False,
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
                required_capability="latest_price",
            )
        except SymbolSubscriptionNotFoundError:
            config = None

        if not symbol:
            raise RealTimeDataUnavailableError(
                "Symbol is required to fetch latest price data",
                reason="symbol_missing",
            )
        if config is not None:
            latest = await self.get_latest_price(
                config.subscription_id,
                force_refresh=force_refresh,
                snapshot=snapshot,
            )
            if force_refresh or not ensure_snapshot:
                return latest
            if latest is not None and latest.get("price") is not None:
                return latest
        if not ensure_snapshot:
            return None
        return await self._fetch_latest_price_snapshot(
            config=config,
            is_active=is_active,
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
        )

    def _conditional_close_source(self, handle: _SubscriptionHandle) -> dict[str, Any] | None:
        config = handle.config
        if (not config.enable_bars or self._publisher is None
                or config.resolved_bar_timeframe(self.settings) not in {"5m", "bar_5m"}
                or str(config.resolved_bar_what_to_show(self.settings)).upper() != "TRADES"):
            return None
        contract = handle.contract or config.contract
        contract_id = getattr(contract, "conId", None)
        local_symbol = normalize_contract_local_symbol(getattr(contract, "localSymbol", None))
        if (type(contract_id) is not int or contract_id <= 0 or not local_symbol
                or str(getattr(contract, "secType", "")).upper() != "FUT"):
            return None
        if config.local_symbol and normalize_contract_local_symbol(config.local_symbol) != local_symbol:
            return None
        return {"schemaVersion": "market.confirmed-close-source.v1",
                "subscriptionId": config.subscription_id, "contractId": contract_id,
                "localSymbol": local_symbol, "timeframe": "5m", "whatToShow": "TRADES"}

    async def list_active(
        self,
        *,
        subscription_ids: Iterable[str] | None = None,
        symbols: Iterable[str] | None = None,
    ) -> list[ActiveSubscriptionSnapshot]:
        requested_subscription_ids = {
            str(item or "").strip()
            for item in (subscription_ids or [])
            if str(item or "").strip()
        }
        requested_symbols = {
            str(item or "").strip().upper()
            for item in (symbols or [])
            if str(item or "").strip()
        }
        async with self._subscriptions_lock:
            snapshots: list[ActiveSubscriptionSnapshot] = []
            push_snapshot = {
                subscription_id: dict(streams)
                for subscription_id, streams in self._stream_push_marks.items()
            }
            attempt_snapshot = {
                subscription_id: dict(streams)
                for subscription_id, streams in self._stream_resubscribe_attempts.items()
            }
            restart_count_snapshot = {
                subscription_id: dict(streams)
                for subscription_id, streams in self._stream_restart_counts.items()
            }
            restart_mark_snapshot = {
                subscription_id: dict(streams)
                for subscription_id, streams in self._stream_restart_marks.items()
            }
            now = datetime.now(UTC)
            latest_price_snapshot = {
                subscription_id: dict(payload)
                for subscription_id, payload in self._latest_price.items()
            }
            for active_subscription_id, handle in self._subscriptions.items():
                handle_subscription_id = str(active_subscription_id or "").strip()
                config_subscription_id = handle.config.subscription_id
                handle_symbol = str(handle.config.symbol or "").strip().upper()
                if requested_subscription_ids and not (
                    handle_subscription_id in requested_subscription_ids
                    or config_subscription_id in requested_subscription_ids
                ):
                    continue
                if requested_symbols and handle_symbol not in requested_symbols:
                    continue
                raw_owners = self._subscription_owners.get(
                    handle_subscription_id,
                    self._subscription_owners.get(config_subscription_id, {}),
                )
                config_copy = _copy_subscription_config_for_snapshot(
                    handle.config,
                    subscription_id=handle_subscription_id or config_subscription_id,
                    owners=raw_owners,
                )
                owners: dict[str, dict[str, Any]] = {}
                snapshot_subscription_id = config_copy.subscription_id
                streams = _aggregate_owner_metadata(handle, raw_owners)
                stream_activity = self._active_streams_for_handle(handle, raw_owners)
                for stream_key, active in stream_activity.items():
                    stream_payload = streams.get(stream_key)
                    if not isinstance(stream_payload, dict):
                        continue
                    stream_started_at = handle.stream_started_at(stream_key)
                    stream_payload["diagnostics"] = {
                        "active": bool(active),
                        "running_for_seconds": (
                            round(max(0.0, monotonic() - stream_started_at), 3)
                            if stream_started_at is not None
                            else None
                        ),
                        "last_pushed_at": _serialize_datetime(
                            push_snapshot.get(
                                handle_subscription_id,
                                push_snapshot.get(snapshot_subscription_id, {}),
                            ).get(stream_key)
                        ),
                        "last_restarted_at": _serialize_datetime(
                            restart_mark_snapshot.get(
                                handle_subscription_id,
                                restart_mark_snapshot.get(snapshot_subscription_id, {}),
                            ).get(stream_key)
                        ),
                        "restart_count": int(
                            restart_count_snapshot.get(
                                handle_subscription_id,
                                restart_count_snapshot.get(snapshot_subscription_id, {}),
                            ).get(stream_key, 0)
                        ),
                        "pending_restart_attempts": int(
                            attempt_snapshot.get(
                                handle_subscription_id,
                                attempt_snapshot.get(snapshot_subscription_id, {}),
                            ).get(stream_key, 0)
                        ),
                    }
                    if stream_key == "latest_price":
                        stream_payload["diagnostics"].update(
                            _latest_price_latency_snapshot(
                                latest_price_snapshot.get(
                                    handle_subscription_id,
                                    latest_price_snapshot.get(snapshot_subscription_id),
                                ),
                                now=now,
                            )
                        )
                for owner_id, state in raw_owners.items():
                    attachments: list[dict[str, Any]] = []
                    for attachment in state._references:
                        attachments.append(
                            {
                                "owner_id": attachment.owner_id,
                                "name": attachment.name,
                                "source": attachment.source,
                                "subscribed_at": _serialize_datetime(
                                    attachment.subscribed_at
                                ),
                                "pushed_at": _serialize_datetime(
                                    attachment.pushed_at
                                ),
                                "features": {
                                    "dom": bool(attachment.enable_dom),
                                    "ticker": bool(attachment.enable_ticker),
                                    "latest_price": bool(attachment.enable_latest_price),
                                    "bars": bool(attachment.enable_bars),
                                },
                                "metadata": dict(attachment.metadata),
                            }
                        )
                    payload: dict[str, Any] = {
                        "dom": int(state.dom),
                        "ticker": int(state.ticker),
                        "latest_price": int(state.latest_price),
                        "bars": int(state.bars),
                        "reference_count": state.reference_count,
                        "features": {
                            "dom": bool(state.dom),
                            "ticker": bool(state.ticker),
                            "latest_price": bool(state.latest_price),
                            "bars": bool(state.bars),
                        },
                        "attachments": attachments,
                    }
                    metadata_union: dict[str, Any] = {}
                    for metadata_entry in state.metadata_items():
                        metadata_union.update(metadata_entry)
                    latest_source: str | None = None
                    for attachment in reversed(attachments):
                        candidate = _normalise_string(attachment.get("source"))
                        if candidate:
                            latest_source = candidate
                            break
                    if latest_source:
                        payload["source"] = latest_source
                        metadata_union.setdefault("source", latest_source)
                    if metadata_union:
                        payload["metadata"] = metadata_union
                    latest_attachment = state.latest_attachment
                    if latest_attachment is not None:
                        if latest_attachment.name:
                            payload["name"] = latest_attachment.name
                    latest_subscribed_at = max(
                        (
                            attachment.subscribed_at
                            for attachment in state._references
                            if attachment.subscribed_at is not None
                        ),
                        default=None,
                    )
                    latest_pushed_at = max(
                        (
                            attachment.pushed_at
                            for attachment in state._references
                            if attachment.pushed_at is not None
                        ),
                        default=None,
                    )
                    if latest_subscribed_at is not None:
                        payload["subscribed_at"] = _serialize_datetime(
                            latest_subscribed_at
                        )
                    if latest_pushed_at is not None:
                        payload["pushed_at"] = _serialize_datetime(latest_pushed_at)
                    owners[owner_id] = payload
                config_copy.metadata = streams or None
                bar_task = getattr(handle, "bar_task", None)
                snapshots.append(
                    ActiveSubscriptionSnapshot(
                        config=config_copy, owners=owners, streams=streams,
                        confirmed_conditional_close=(
                            self._conditional_close_source(handle)
                            if stream_activity["bars"] and bar_task is not None and not bar_task.done()
                            else None
                        ),
                    )
                )
            return snapshots

    async def health_snapshot(self) -> dict[str, Any]:
        ib_connected = False
        client = self._ib_client
        if client is not None:
            try:
                connection_snapshot = client.connection_state_snapshot()
            except Exception:
                connection_snapshot = {}
            if isinstance(connection_snapshot, Mapping):
                ib_connected = bool(connection_snapshot.get("connected"))

        timeout_seconds = max(
            1.0, float(getattr(self.settings, "stream_watchdog_timeout", 30.0) or 30.0)
        )
        recovery_state = await self._load_recent_service_restart_attempt()
        async with self._subscriptions_lock:
            handles = list(self._subscriptions.values())
            owner_snapshot = {
                subscription_id: dict(owners)
                for subscription_id, owners in self._subscription_owners.items()
            }
            push_snapshot = {
                subscription_id: dict(streams)
                for subscription_id, streams in self._stream_push_marks.items()
            }
            latest_price_snapshot = {
                subscription_id: dict(payload)
                for subscription_id, payload in self._latest_price.items()
            }

        now = datetime.now(UTC)
        stale_streams: list[dict[str, Any]] = []
        for handle in handles:
            subscription_id = handle.config.subscription_id
            owners = owner_snapshot.get(subscription_id)
            if not owners:
                continue
            bootstrap_task = self._bootstrap_tasks.get(subscription_id)
            active_streams = self._monitored_streams_for_handle(handle, owners)
            for stream, enabled in active_streams.items():
                if not enabled:
                    continue
                paused, _ = self._live_market_data_paused(
                    symbol=getattr(handle.config, "symbol", None),
                    exchange=getattr(handle.config, "exchange", None),
                    sec_type=getattr(handle.config, "sec_type", None),
                    extended_hours=(stream in {"bars", "latest_price"} and not handle.config.resolved_bar_use_rth(self.settings)),
                )
                if paused:
                    continue
                latest_price_payload = latest_price_snapshot.get(subscription_id)
                stream_timeout_seconds = self._stream_watchdog_timeout_seconds(
                    handle,
                    stream,
                    timeout_seconds,
                    latest_price_payload=latest_price_payload,
                )
                last_push = push_snapshot.get(subscription_id, {}).get(stream)
                stale = False
                staleness_seconds: float | None = None
                if last_push is None:
                    stream_started_at = handle.stream_started_at(stream)
                    if stream_started_at is not None:
                        staleness_seconds = max(0.0, monotonic() - stream_started_at)
                        # Allow an in-flight bootstrap task a single watchdog window
                        # before surfacing the stream as stale. If bootstrap stays
                        # pending longer than that, the stream should be considered
                        # unhealthy so downstream recovery logic stops treating the
                        # market-data service as fully ready.
                        if (
                            stream == "bars"
                            and bootstrap_task is not None
                            and not bootstrap_task.done()
                            and staleness_seconds <= stream_timeout_seconds
                        ):
                            continue
                        stale = staleness_seconds > stream_timeout_seconds
                else:
                    staleness_seconds = max(0.0, (now - last_push).total_seconds())
                    stale = staleness_seconds > stream_timeout_seconds
                if stale and stream == "latest_price":
                    if self._stream_is_warming(
                        handle,
                        stream,
                        timeout_seconds=stream_timeout_seconds,
                    ):
                        continue
                    effective_staleness_seconds = _latest_price_effective_staleness_seconds(
                        latest_price_payload,
                        now=now,
                    )
                    if (
                        effective_staleness_seconds is not None
                        and effective_staleness_seconds <= stream_timeout_seconds
                    ):
                        staleness_seconds = effective_staleness_seconds
                        stale = False
                    elif effective_staleness_seconds is not None:
                        staleness_seconds = effective_staleness_seconds
                elif stream == "latest_price":
                    effective_staleness_seconds = _latest_price_effective_staleness_seconds(
                        latest_price_payload,
                        now=now,
                    )
                    if (
                        effective_staleness_seconds is not None
                        and effective_staleness_seconds > stream_timeout_seconds
                    ):
                        staleness_seconds = effective_staleness_seconds
                        stale = True
                if not stale:
                    continue
                stale_streams.append(
                    {
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "stream": stream,
                        "timeout_seconds": stream_timeout_seconds,
                        "staleness_seconds": round(staleness_seconds or 0.0, 3),
                        **(
                            self._latest_price_staleness_reason(
                                handle=handle,
                                latest_price_payload=latest_price_payload,
                                staleness_seconds=staleness_seconds,
                                now=now,
                            )
                            if stream == "latest_price"
                            else {}
                        ),
                    }
                )

        return {
            "ib_connected": ib_connected,
            "ib_connection_required": bool(self.settings.ib_connection_required),
            "active_subscription_count": len(handles),
            "stale_stream_count": len(stale_streams),
            "stale_streams": stale_streams,
            "competing_live_session": self._competing_live_session_snapshot(),
            "recovery": _recovery_attempt_state_to_dict(recovery_state),
        }

    def _cancel_bootstrap_task(self, subscription_id: str) -> None:
        task = self._bootstrap_tasks.pop(subscription_id, None)
        if task is None:
            return
        task.cancel()

    def _cancel_bar_close_confirmation_task(self, subscription_id: str) -> None:
        task = self._bar_close_confirmation_tasks.pop(subscription_id, None)
        self._bar_close_confirmation_targets.pop(subscription_id, None)
        if task is not None:
            task.cancel()

    def _schedule_bar_close_confirmation(
        self,
        handle: _SubscriptionHandle,
        *,
        reference_at: datetime | None = None,
    ) -> None:
        if not handle.config.enable_bars:
            return
        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        interval = _timeframe_interval(timeframe)
        if interval < timedelta(minutes=1) or interval > timedelta(hours=1):
            return
        interval_seconds = max(int(interval.total_seconds()), 1)
        now = reference_at or datetime.now(UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        else:
            now = now.astimezone(UTC)
        target_close = floor_timestamp(now, interval_seconds) + interval
        if target_close <= now:
            target_close += interval
        # Native adapters publish closed bars with their interval OPEN as the
        # timestamp. Their target close is therefore already due on arrival.
        # Still confirm that boundary once; rejecting past targets silently
        # disabled final OHLCV reconciliation for every normal closed push.

        subscription_id = handle.config.subscription_id
        existing_target = self._bar_close_confirmation_targets.get(subscription_id)
        existing_task = self._bar_close_confirmation_tasks.get(subscription_id)
        if (
            existing_target is not None
            and existing_target <= now
            and existing_task is not None
            and not existing_task.done()
        ):
            # A close push commonly arrives during the confirmation guard.
            # Preserve the due fetch; later native pushes may request another
            # boundary. Completing this read never rearms a polling clock.
            return
        if (
            existing_target == target_close
            and existing_task is not None
            and not existing_task.done()
        ):
            return
        current_task: asyncio.Task[Any] | None = None
        with suppress(RuntimeError):
            current_task = asyncio.current_task()
        if existing_task is current_task:
            self._bar_close_confirmation_tasks.pop(subscription_id, None)
            self._bar_close_confirmation_targets.pop(subscription_id, None)
        else:
            self._cancel_bar_close_confirmation_task(subscription_id)

        async def _run(expected_close: datetime) -> None:
            try:
                guard_seconds = 1.2
                await asyncio.sleep(
                    max(0.0, (expected_close - datetime.now(UTC)).total_seconds())
                    + guard_seconds
                )
                await self._confirm_closed_bar_after_close(handle, expected_close)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception(
                    "Closed bar confirmation failed for %s",
                    subscription_id,
                    extra={
                        "event": "market_data.bar.close_confirmation_failed",
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "timeframe": timeframe,
                        "target_close": expected_close.isoformat(),
                    },
                )
            finally:
                with suppress(RuntimeError):
                    current = asyncio.current_task()
                if (
                    "current" in locals()
                    and self._bar_close_confirmation_tasks.get(subscription_id) is current
                ):
                    self._bar_close_confirmation_tasks.pop(subscription_id, None)
                    self._bar_close_confirmation_targets.pop(subscription_id, None)
        self._bar_close_confirmation_targets[subscription_id] = target_close
        self._bar_close_confirmation_tasks[subscription_id] = asyncio.create_task(
            _run(target_close),
            name=f"market-bar-close-confirm-{subscription_id}",
        )

    async def _reconcile_closed_bar_history(
        self,
        handle: _SubscriptionHandle,
        fetched: Iterable[HistoricalBar],
        target_close: datetime,
    ) -> None:
        """Refresh recent closed bars when IB settles their final trades late."""
        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        interval = _timeframe_interval(timeframe)
        request_start = target_close - max(interval * 3, timedelta(minutes=30))
        records: list[dict[str, Any]] = []
        for candidate in fetched:
            record = _bar_to_dict(candidate)
            stamp = _parse_iso_timestamp(record.get("timestamp"))
            if stamp is None or not historical_bar_is_complete(
                stamp, interval, request_start=request_start, request_end=target_close,
            ):
                continue
            normalised, context = self._normalise_bar_values(handle.config, record)
            payload = self._serialize_bar_update(handle, normalised, context=context)
            records.append(dict(payload["bar"]))
        if not records:
            return
        by_timestamp = {row["timestamp"]: row for row in records}
        async with self._state_lock:
            history = self._historical_bars.get(handle.config.subscription_id)
            if history is not None:
                for index, previous in enumerate(history):
                    if previous.get("timestamp") in by_timestamp:
                        history[index] = dict(by_timestamp[previous["timestamp"]])
        # The owner history is authoritative for SPEC and for subscription
        # bootstrap. Revisions do not move the live watermark or replay old
        # bars through the streaming handler out of order.
        manager = getattr(self, "_history_cache_manager", None)
        if manager is not None and not await self._broker_adapter_is_simulated():
            await manager.append_bars(
                symbol=handle.config.symbol, timeframe=timeframe, bars=records,
            )

    async def _confirm_closed_bar_after_close(
        self,
        handle: _SubscriptionHandle,
        target_close: datetime,
    ) -> None:
        subscription_id = handle.config.subscription_id
        if self._subscriptions.get(subscription_id) is not handle:
            return
        paused, _pause_seconds = self._live_market_data_paused(
            symbol=handle.config.symbol,
            exchange=handle.config.exchange,
            sec_type=handle.config.sec_type,
            extended_hours=not handle.config.resolved_bar_use_rth(self.settings),
        )
        if paused:
            return
        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        client = await self._ensure_ib_client()
        if client is None:
            return
        contract = await handle.ensure_contract()
        historical_gate = self._historical_gate
        started_at = monotonic()
        fetched: list[HistoricalBar] = []
        async with self._claim_live_request(
            stream="historical_bars",
            symbol=handle.config.symbol,
            timeframe=timeframe,
        ):
            async with _optional_historical_gate(historical_gate, priority=True):
                fetched = await asyncio.wait_for(
                    client.get_historical_data(
                        contract,
                        end_datetime=target_close,
                        duration=_duration_from_bounds(
                            target_close - max(_timeframe_interval(timeframe) * 3, timedelta(minutes=30)), target_close,
                        ),
                        bar_size=handle.config.resolved_bar_size(self.settings),
                        what_to_show=handle.config.resolved_bar_what_to_show(
                            self.settings
                        ),
                        use_rth=handle.config.resolved_bar_use_rth(self.settings),
                    ),
                    # Leave room for the runner round trip and native history
                    # response while keeping this read bounded below a 1m bar.
                    timeout=10.0,
                )
        if self._subscriptions.get(subscription_id) is not handle:
            return
        await self._reconcile_closed_bar_history(handle, fetched, target_close)
        matched: HistoricalBar | None = None
        matched_timestamp: str | None = None
        for candidate in reversed(fetched):
            candidate_dict = _bar_to_dict(candidate)
            _, _, _start_ts, end_ts = _resolve_bar_interval_metadata(
                timeframe=timeframe,
                bar_size=handle.config.resolved_bar_size(self.settings),
                timestamp=candidate_dict.get("timestamp"),
            )
            if end_ts == target_close:
                matched = candidate
                matched_timestamp = candidate_dict.get("timestamp")
                break
        if matched is None or matched_timestamp is None:
            LOGGER.warning(
                "Closed bar confirmation did not find exact target bar",
                extra={
                    "event": "market_data.bar.close_confirmation_miss",
                    "subscription_id": subscription_id,
                    "symbol": handle.config.symbol,
                    "timeframe": timeframe,
                    "target_close": target_close.isoformat(),
                    "fetched_count": len(fetched),
                    "duration_ms": round((monotonic() - started_at) * 1000.0, 3),
                },
            )
            return
        # Only this exact-close native confirmation, never open/clock-inferred
        # updates or a bootstrap snapshot, may provide a conditional bar.
        source = self._conditional_close_source(handle)
        if source is not None and timedelta(0) <= datetime.now(UTC) - target_close <= timedelta(seconds=60):
            from src.copilot_conditional_events import CLOSE_CHANNEL
            confirmed = _bar_to_dict(matched)
            confirmed, context = self._normalise_bar_values(handle.config, confirmed)
            envelope = self._serialize_bar_update(handle, confirmed, context=context)
            bar = envelope["bar"]
            if (bar.get("is_closed") is True and envelope.get("contract_id") == source["contractId"]
                    and envelope.get("local_symbol") == source["localSymbol"]):
                await self._publish(CLOSE_CHANNEL, {
                    "schemaVersion": "market.confirmed-close.v1", "isClosed": True,
                    "symbol": envelope["symbol"], "timeframe": "5m",
                    "contractId": source["contractId"], "localSymbol": source["localSymbol"],
                    "subscriptionId": source["subscriptionId"],
                    **{key: bar.get(key) for key in ("start", "end", "low", "high", "close")},
                })
        watermark = self._bar_watermarks.get(subscription_id)
        if watermark is not None and matched_timestamp < watermark:
            return
        # An already emitted timestamp may still contain an incomplete final
        # stream update. Reconcile that same bar from the precise close fetch.
        await self._handle_bar_update(handle, matched, delivery_kind="READ")
        LOGGER.info(
            "Closed bar confirmed from precise historical fetch",
            extra={
                "event": "market_data.bar.close_confirmation_published",
                "subscription_id": subscription_id,
                "symbol": handle.config.symbol,
                "timeframe": timeframe,
                "target_close": target_close.isoformat(),
                "timestamp": matched_timestamp,
                "duration_ms": round((monotonic() - started_at) * 1000.0, 3),
                "publish_lag_seconds": round(
                    max(0.0, (datetime.now(UTC) - target_close).total_seconds()),
                    3,
                ),
            },
        )

    def _maybe_start_bar_stream_after_bootstrap(
        self,
        handle: _SubscriptionHandle,
    ) -> None:
        if not handle.config.enable_bars:
            LOGGER.info(
                "Skipping live bar stream start because bars are disabled",
                extra={
                    "event": "market.subscription.bar_stream.skip_disabled",
                    "subscription_id": handle.config.subscription_id,
                    "symbol": handle.config.symbol,
                },
            )
            return
        current = self._subscriptions.get(handle.config.subscription_id)
        if current is not handle:
            LOGGER.info(
                "Skipping live bar stream start because handle is no longer active",
                extra={
                    "event": "market.subscription.bar_stream.skip_inactive",
                    "subscription_id": handle.config.subscription_id,
                    "symbol": handle.config.symbol,
                },
            )
            return
        if handle.bar_task is not None:
            LOGGER.info(
                "Live bar stream already running",
                extra={
                    "event": "market.subscription.bar_stream.already_running",
                    "subscription_id": handle.config.subscription_id,
                    "symbol": handle.config.symbol,
                },
            )
            return
        LOGGER.info(
            "Starting live bar stream",
            extra={
                "event": "market.subscription.bar_stream.starting",
                "subscription_id": handle.config.subscription_id,
                "symbol": handle.config.symbol,
            },
        )
        handle.ensure_bar_stream_started()
        self._ensure_stream_watchdog()

    def _bootstrap_history_timeout_seconds(self) -> float:
        historical_timeout = float(
            getattr(self.settings, "ib_historical_timeout_seconds", 0.0) or 0.0
        )
        if historical_timeout > 0:
            return max(15.0, historical_timeout)
        watchdog_timeout = float(
            getattr(self.settings, "stream_watchdog_timeout", 0.0) or 0.0
        )
        if watchdog_timeout > 0:
            return max(15.0, watchdog_timeout)
        return 30.0

    def _ensure_bootstrap_task(
        self,
        handle: _SubscriptionHandle,
        *,
        reason: str,
    ) -> None:
        if not handle.config.enable_bars:
            return
        subscription_id = handle.config.subscription_id
        existing = self._bootstrap_tasks.get(subscription_id)
        if existing is not None and not existing.done():
            # A recovery can replace the live task while an older history
            # hydration is still pending. Deduplicate the read, not the stream.
            self._maybe_start_bar_stream_after_bootstrap(handle)
            return

        async def _run() -> None:
            try:
                # Subscribe immediately, then capture history once for this
                # actual subscription/reconnection source. Empty history waits
                # for native push or a new source instead of repeated reads.
                self._maybe_start_bar_stream_after_bootstrap(handle)
                if reason == "ib_reconnect":
                    await self._bootstrap_subscription(handle, backfill_only_if_empty=True)
                else:
                    await self._bootstrap_subscription(handle)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - defensive background logging
                LOGGER.exception(
                    "Background bootstrap failed for %s",
                    subscription_id,
                    extra={
                        "event": "market.subscription.bootstrap_failed",
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "reason": reason,
                    },
                )
            finally:
                with suppress(RuntimeError):
                    current = asyncio.current_task()
                if "current" not in locals():
                    return
                if self._bootstrap_tasks.get(subscription_id) is current:
                    self._bootstrap_tasks.pop(subscription_id, None)
                    self._deadlines.notify()

        self._bootstrap_tasks[subscription_id] = asyncio.create_task(
            _run(),
            name=f"market-bootstrap-{subscription_id}",
        )

    def _subscription_has_bar_data(self, subscription_id: str) -> bool:
        latest_bar = self._latest_bar.get(subscription_id)
        if latest_bar and latest_bar.get("timestamp"):
            return True
        history = self._historical_bars.get(subscription_id)
        if history:
            return True
        push_marks = self._stream_push_marks.get(subscription_id, {})
        return push_marks.get("bars") is not None

    async def resolve_active_subscription(
        self,
        symbol: str,
        *,
        timeframe: str | None = None,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
    ) -> MarketDataSubscription:
        config, _ = await self._resolve_subscription(
            symbol,
            timeframe=timeframe,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            local_symbol=local_symbol,
            require_active=True,
        )
        return config

    async def _bootstrap_subscription(
        self, handle: _SubscriptionHandle, *, backfill_only_if_empty: bool = False,
    ) -> bool:
        if not handle.config.enable_bars:
            async with self._state_lock:
                self._enforce_bar_history_limit(handle.config)
            return False

        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        end_time = datetime.now(UTC)
        duration = _parse_duration(handle.config.resolved_bar_duration(self.settings))
        start_time = end_time - duration

        local_bars = await self._load_redis_bars(
            handle, timeframe, start_time, end_time
        )
        history_cache_manager = getattr(self, "_history_cache_manager", None)
        cached_strategy_bars: list[dict[str, Any]] = []
        if history_cache_manager is not None:
            try:
                cached_strategy_bars = await history_cache_manager.read_bars(
                    symbol=handle.config.symbol,
                    timeframe=timeframe,
                    start=start_time,
                    end=end_time,
                )
            except Exception:
                LOGGER.exception(
                    "Failed to read strategy history cache for %s",
                    handle.config.subscription_id,
                )
        if cached_strategy_bars:
            # Strategy activation owns the one-time historical warmup. A live
            # subscription only hydrates from that Redis dataset and then
            # appends realtime bars; reconnect/recovery must not issue another
            # synchronous broker history request.
            local_bars = _merge_bar_history(local_bars, cached_strategy_bars)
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
        if cached_strategy_bars or (backfill_only_if_empty and local_bars):
            # Reconnection hydrates retained history before asking the provider.
            # A closed-market tail is not a reason to re-download warm history.
            needs_backfill = False

        new_bars: list[dict[str, Any]] = []
        bootstrap_blocked = False
        if needs_backfill:
            fetched: list[Any] = []
            client = self._ib_client
            connection_snapshot: Mapping[str, Any] = {}
            if client is not None:
                with suppress(Exception):
                    connection_snapshot = client.connection_state_snapshot()
            if client is None or not bool(connection_snapshot.get("connected")):
                LOGGER.warning(
                    "Skipping synchronous historical bootstrap because IB is not connected",
                    extra={
                        "event": "market.subscription.bootstrap_skipped",
                        "subscription_id": handle.config.subscription_id,
                        "symbol": handle.config.symbol,
                        "timeframe": timeframe,
                    },
                )
                bootstrap_blocked = True
            else:
                contract = await handle.ensure_contract()
                historical_gate = self._historical_gate
                bootstrap_timeout = self._bootstrap_history_timeout_seconds()
                try:
                    async with self._claim_live_request(
                        stream="historical_bars",
                        symbol=handle.config.symbol,
                        timeframe=timeframe,
                    ):
                        async with _optional_historical_gate(
                            historical_gate,
                            priority=True,
                        ):
                            fetched = await asyncio.wait_for(
                                client.get_historical_data(
                                    contract,
                                    end_datetime=end_time,
                                    duration=handle.config.resolved_bar_duration(self.settings),
                                    bar_size=handle.config.resolved_bar_size(self.settings),
                                    what_to_show=handle.config.resolved_bar_what_to_show(self.settings),
                                    use_rth=handle.config.resolved_bar_use_rth(self.settings),
                                ),
                                timeout=bootstrap_timeout,
                            )
                except asyncio.TimeoutError:
                    LOGGER.warning(
                        "Historical bootstrap timed out for %s",
                        handle.config.subscription_id,
                        extra={
                            "subscription_id": handle.config.subscription_id,
                            "symbol": handle.config.symbol,
                            "timeframe": timeframe,
                            "timeout_seconds": bootstrap_timeout,
                        },
                    )
                    bootstrap_blocked = True
                    fetched = []
                except BrokerCapabilityError as exc:
                    LOGGER.warning(
                        "Historical bootstrap is unsupported by the active broker adapter for %s: %s",
                        handle.config.subscription_id,
                        exc,
                        extra={
                            "event": "market.subscription.bootstrap_unsupported",
                            "subscription_id": handle.config.subscription_id,
                            "symbol": handle.config.symbol,
                            "broker_error_code": getattr(exc, "code", None),
                        },
                    )
                    bootstrap_blocked = False
                    fetched = []
                except Exception:
                    LOGGER.exception(
                        "Failed to fetch historical bars for %s",
                        handle.config.subscription_id,
                    )
                    bootstrap_blocked = True
                    fetched = []

            if fetched:
                for bar in fetched:
                    record = _bar_to_dict(bar)
                    timestamp = record["timestamp"]
                    if timestamp not in existing_timestamps:
                        existing_timestamps.add(timestamp)
                        new_bars.append(record)

        combined_bars = _merge_bar_history(local_bars, new_bars)
        interval = _timeframe_interval(timeframe)
        if interval < timedelta(days=1):
            combined_bars = [
                row for row in combined_bars
                if row.get("is_closed") is not False
                and (stamp := _parse_iso_timestamp(row.get("timestamp"))) is not None
                and historical_bar_is_complete(
                    stamp, interval, request_start=stamp, request_end=end_time,
                )
            ]
        elif timeframe == "bar_1d" and await self._active_broker_adapter_id() == "ibkr_paper":
            daily_session = self._native_daily_session(
                handle.config, timeframe, handle.config.resolved_bar_use_rth(self.settings),
            )
            if daily_session:
                combined_bars = [
                    row for row in combined_bars
                    if (stamp := _parse_iso_timestamp(row.get("timestamp"))) is not None
                    and (bounds := daily_session(stamp)) is not None
                    and bounds[1] <= end_time
                ]
            elif is_paxos_daily(timeframe, handle.config.sec_type, handle.config.exchange):
                combined_bars = [
                    row for row in combined_bars
                    if (stamp := _parse_iso_timestamp(row.get("timestamp"))) is not None
                    and paxos_native_day_is_closed(stamp, as_of=end_time)
                ]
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
            history = self._enforce_bar_history_limit(
                handle.config, normalised_combined
            )
            trimmed_bars = list(history)
            if history:
                latest = history[-1]
                self._latest_bar[handle.config.subscription_id] = latest
                self._bar_watermarks[handle.config.subscription_id] = latest["timestamp"]
            else:
                self._latest_bar.pop(handle.config.subscription_id, None)
                self._bar_watermarks.pop(handle.config.subscription_id, None)

        await self._write_bars_to_redis(handle, trimmed_bars, timeframe)
        simulated_adapter = await self._broker_adapter_is_simulated()
        if history_cache_manager is not None and trimmed_bars and not simulated_adapter:
            with suppress(Exception):
                await history_cache_manager.store_bars(
                    symbol=handle.config.symbol,
                    timeframe=timeframe,
                    bars=trimmed_bars,
                )

        if trimmed_bars:
            indicator_snapshot = self._builtin_indicators.update_bars(
                handle.config.symbol,
                timeframe,
                trimmed_bars,
            )
            payload = self._serialize_bar_snapshot(handle, trimmed_bars)
            await self._publish(handle.config.bar_channel_name(self.settings), payload)
            await self._publish(
                self._indicator_channel(handle.config.symbol),
                indicator_snapshot,
            )
            await self._mark_stream_push(handle.config.subscription_id, "bars", delivery_kind='READ')
            return False

        return needs_backfill and bootstrap_blocked

    def _ensure_handle_streams(
        self,
        handle: _SubscriptionHandle,
        *,
        start_bars: bool = True,
    ) -> None:
        """Start any requested streams that are not currently running."""

        if start_bars and handle.config.enable_bars:
            handle.ensure_bar_stream_started()
        if handle.config.enable_dom:
            handle.ensure_dom_stream_started()
        if handle.config.enable_ticker or getattr(
            handle.config, "enable_latest_price", False
        ):
            handle.ensure_ticker_stream_started()

    async def _try_connect_ib(self) -> Any:
        """Try to connect to IB with retry logic and timeout."""
        if self._ib_client_factory is None:
            if self.settings.ib_connection_required:
                raise MarketDataServiceError("IB client factory is not configured")
            else:
                LOGGER.warning("IB client factory not configured, operating in degraded mode")
                return None

        client = self._ib_client_factory()
        try:
            await asyncio.wait_for(client.start(), timeout=self.settings.ib_connection_timeout)
            return client
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.settings.ib_connection_required and not self.settings.allow_degraded_mode:
                raise MarketDataServiceError('Broker Runner transport unavailable') from exc
            LOGGER.warning('Broker Runner startup awaits dependency recovery: %s', exc)
            return None

    async def _ensure_ib_client(self) -> Any:
        client = self._ib_client
        if client is not None:
            return client

        supervisor = self._ib_supervisor
        if supervisor is not None:
            try:
                client = await supervisor.ensure_client()
            except BrokerConnectionError:
                raise
            except Exception as exc:
                raise MarketDataServiceError("Failed to start broker runner supervisor") from exc
            self._ib_client = client
            return client

        async with self._ib_lock:
            if self._ib_client is None:
                client = await self._try_connect_ib()
                self._ib_client = client
            else:
                client = self._ib_client

        return client

    async def _broker_adapter_is_simulated(self) -> bool:
        manifest = self._broker_manifest_cache
        if manifest is None:
            client = self._ib_client
            if client is None:
                try:
                    client = await self._ensure_ib_client()
                except Exception:
                    return False
            getter = getattr(client, "get_manifest", None)
            if not callable(getter):
                return False
            try:
                manifest = await getter()
            except Exception:
                return False
            self._broker_manifest_cache = manifest
        environment = str(manifest.get("environment") or "").strip().upper()
        return environment == "SIMULATED"

    async def _active_broker_adapter_id(self, *, refresh: bool = False) -> str | None:
        """Return the active Broker Runner adapter, retaining the last known identity."""

        manifest = self._broker_manifest_cache
        if refresh or manifest is None:
            client = self._ib_client
            if client is None:
                try:
                    client = await self._ensure_ib_client()
                except Exception:
                    client = None
            getter = getattr(client, "get_manifest", None)
            if callable(getter):
                try:
                    refreshed_manifest = await getter()
                except Exception:
                    refreshed_manifest = None
                if isinstance(refreshed_manifest, Mapping):
                    manifest = refreshed_manifest
                    self._broker_manifest_cache = refreshed_manifest
        if not isinstance(manifest, Mapping):
            return None
        return _normalise_string(manifest.get("adapter_id"))

    async def _prepare_adapter_qualified_contract(
        self,
        config: MarketDataSubscription,
        *,
        recover: bool = True,
    ) -> None:
        """Replace provisional contract fields with the adapter-qualified identity."""

        symbol = str(config.symbol or "").strip().upper()
        if not symbol:
            return
        try:
            client = await self._ensure_ib_client()
        except Exception as exc:
            if _is_contract_qualification_service_unavailable(exc) or (
                exc.__cause__ is not None and _is_contract_qualification_service_unavailable(exc.__cause__)
            ):
                raise ContractQualificationServiceUnavailableError(
                    f"Broker connection unavailable during contract qualification for {symbol}"
                ) from exc
            return
        epoch = self._contract_qualification_epoch
        qualifier = getattr(client, "qualify_contract", None)
        if not callable(qualifier):
            return
        # Preserve an explicit/restored native identity. Only symbol discovery
        # should omit the generic factory's provisional class and venue defaults.
        request = _subscription_contract_hint(config)
        inferred_type = infer_security_type(symbol, config.sec_type, config.metadata or {})
        if request is None and inferred_type in {"CASH", "FX", "CMDTY"}:
            request = self._contract_factory.build(ContractParams(
                symbol=symbol, sec_type=inferred_type, exchange=config.exchange,
                currency=config.currency, local_symbol=config.local_symbol,
            )).contract
        elif request is None:
            request = Contract(symbol=symbol)
        try:
            qualified = await self._qualify_adapter_contract(client, request, config)
        except ContractQualificationServiceUnavailableError:
            raise
        except Exception as exc:
            if _is_contract_qualification_service_unavailable(exc):
                runner_recovering = (
                    isinstance(exc, BrokerConnectionError) and exc.details.get("recovery_managed_by_runner") is True
                )
                if recover and not runner_recovering:
                    self._schedule_qualification_recovery(config, exc)
                raise ContractQualificationServiceUnavailableError(
                    f"Adapter contract qualification unavailable for {symbol}: {exc}"
                ) from exc
            LOGGER.warning("Adapter contract qualification failed for %s: %s", symbol, exc)
            return
        qualified = contract_descriptor(qualified)
        if qualified is None:
            return

        def _value(*keys: str) -> Any:
            for key in keys:
                value = qualified.get(key)
                if value not in (None, ""):
                    return value
            return None

        qualified_symbol = str(_value("symbol") or symbol).strip().upper()
        sec_type = str(_value("secType", "sec_type") or "").strip().upper() or None
        exchange = str(_value("exchange") or "").strip().upper() or None
        currency = str(_value("currency") or "").strip().upper() or None
        local_symbol = str(_value("localSymbol", "local_symbol") or "").strip().upper() or None
        contract_id = _value("contractId", "contract_id", "conId", "con_id")

        manifest = self._broker_manifest_cache
        if manifest is None:
            getter = getattr(client, "get_manifest", None)
            if callable(getter):
                try:
                    payload = await getter()
                except Exception:
                    payload = None
                if isinstance(payload, Mapping):
                    manifest = payload
        if epoch != self._contract_qualification_epoch or client is not self._ib_client:
            raise ContractQualificationServiceUnavailableError(
                "Broker connection changed during contract qualification; retry on the current connection"
            )
        if isinstance(manifest, Mapping):
            self._broker_manifest_cache = manifest
        # Native futures aliases (e.g. VX -> VIX) and currency-pair base symbols must
        # not rename the subscription/event routing identity.
        config.symbol = (symbol if sec_type == "FUT" or (
            sec_type in {"CASH", "FX", "CRYPTO"} and symbol == qualified_symbol + (currency or "")
        ) else qualified_symbol)
        config.sec_type = sec_type
        config.exchange = exchange
        config.currency = currency
        config.local_symbol = local_symbol
        config.contract = Contract({**qualified, **dict(
            symbol=qualified_symbol,
            secType=sec_type or "",
            exchange=exchange,
            currency=currency,
            localSymbol=local_symbol,
            conId=int(contract_id) if str(contract_id or "").isdigit() else 0,
        )})

        adapter_id = (
            str(manifest.get("adapter_id") or "").strip() if isinstance(manifest, Mapping) else ""
        )
        capabilities = manifest.get("capabilities") if isinstance(manifest, Mapping) else None
        native = capabilities.get("native") if isinstance(capabilities, Mapping) else None
        market_data_targets = (
            native.get("marketDataTargets") if isinstance(native, Mapping) else None
        )
        market_data_target_id = (
            str(market_data_targets.get(sec_type) or "").strip()
            if sec_type and isinstance(market_data_targets, Mapping)
            else ""
        )
        instrument_id = _value("instrumentId", "instrument_id")
        metadata = dict(config.metadata or {})
        identity = {
            key: value
            for key, value in {
                **dict(qualified),
                "symbol": qualified_symbol,
                "secType": sec_type,
                "exchange": exchange,
                "currency": currency,
                "localSymbol": local_symbol,
                "contractId": contract_id,
                "instrumentId": instrument_id,
                "adapterId": adapter_id,
                "assetClass": sec_type,
                "marketDataTargetId": market_data_target_id,
            }.items()
            if value not in (None, "")
        }
        metadata.update(
            {
                "adapterQualified": True,
                "adapterId": adapter_id,
                "assetClass": sec_type,
                **({"marketDataTargetId": market_data_target_id} if market_data_target_id else {}),
                "contractIdentity": identity,
            }
        )
        config.metadata = metadata

    async def _qualify_adapter_contract(
        self, client: Any, request: Contract, config: MarketDataSubscription
    ) -> Any:
        """Coalesce concurrent discovery without extending any caller's deadline.

        Each waiter owns its timeout; cancelling one must not cancel the shared
        broker request while another waiter still needs it. No result (including
        errors) survives the final waiter, avoiding stale futures or session data.
        """
        epoch = self._contract_qualification_epoch
        key = (
            id(client), epoch, request.symbol, config.sec_type, config.exchange,
            config.currency, config.local_symbol,
            json.dumps(contract_descriptor(config.contract) if config.contract is not None else {},
                       sort_keys=True, default=str),
            # Keep differing account/adapter/identity hints isolated. Never log
            # this key: metadata may contain private connection context.
            json.dumps(dict(config.metadata or {}), sort_keys=True, default=str),
        )
        task = self._contract_qualification_tasks.get(key)
        if task is None or task.done():
            task = asyncio.create_task(client.qualify_contract(request))
            self._contract_qualification_tasks[key] = task
        self._contract_qualification_waiters[task] = self._contract_qualification_waiters.get(task, 0) + 1
        try:
            qualified = await asyncio.shield(task)
            if epoch != self._contract_qualification_epoch or client is not self._ib_client:
                raise ContractQualificationServiceUnavailableError(
                    "Broker connection changed during contract qualification; retry on the current connection"
                )
            return qualified
        finally:
            remaining = self._contract_qualification_waiters[task] - 1
            if remaining:
                self._contract_qualification_waiters[task] = remaining
            else:
                self._contract_qualification_waiters.pop(task, None)
                if self._contract_qualification_tasks.get(key) is task:
                    self._contract_qualification_tasks.pop(key, None)
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await task

    async def _prepare_latest_price_snapshot_contract(
        self,
        config: MarketDataSubscription,
    ) -> None:
        await self._prepare_adapter_qualified_contract(config)

    def _uses_latest_price_snapshot(
        self,
        config: MarketDataSubscription,
    ) -> bool:
        manifest = self._broker_manifest_cache
        if not isinstance(manifest, Mapping):
            return False
        capabilities = manifest.get("capabilities")
        assets = capabilities.get("latest_price_snapshot_assets") if isinstance(capabilities, Mapping) else None
        return isinstance(assets, (list, tuple, set)) and config.sec_type in assets

    async def _broker_cache_source(self) -> str | None:
        """Return a lightweight source marker without changing Redis key layout."""

        manifest = self._broker_manifest_cache
        if manifest is None:
            client = self._ib_client
            if client is None:
                try:
                    client = await self._ensure_ib_client()
                except Exception:
                    return None
            getter = getattr(client, "get_manifest", None)
            if not callable(getter):
                return None
            try:
                manifest = await getter()
            except Exception:
                return None
            self._broker_manifest_cache = manifest
        adapter_id = str(manifest.get("adapter_id") or "").strip().lower()
        environment = str(manifest.get("environment") or "").strip().lower()
        if not adapter_id:
            return None
        return f"{adapter_id}:{environment}" if environment else adapter_id

    async def _broker_uses_realtime_latest_price(self) -> bool:
        """Select the manifest-declared latest-price transport."""

        manifest = self._broker_manifest_cache
        if manifest is None:
            client = self._ib_client
            if client is None:
                client = await self._ensure_ib_client()
            getter = getattr(client, "get_manifest", None)
            if not callable(getter):
                return False
            manifest = await getter()
            self._broker_manifest_cache = manifest
        capabilities = manifest.get("capabilities")
        if not isinstance(capabilities, Mapping):
            return False
        native = capabilities.get("native")
        if (
            isinstance(native, Mapping)
            and str(native.get("latestPriceStream") or "").strip().lower()
            == "realtime_price"
        ):
            return True
        declared_streams = capabilities.get("market_data_streams")
        if isinstance(declared_streams, Sequence) and not isinstance(
            declared_streams,
            (str, bytes, bytearray),
        ):
            return any(
                str(stream or "").strip().lower() == "realtime_price"
                for stream in declared_streams
            )
        return False

    async def _resubscribe_active_streams(self, *, retry_entitlements: bool = False) -> None:
        """Restart all live subscriptions after an IB reconnect."""

        rejections = getattr(self, "_price_entitlement_rejections", None)
        previous_source = self._price_entitlement_source() if rejections else None
        self._contract_qualification_epoch += 1

        # Re-read the broker manifest after a reconnect. Adapter switches reuse
        # the same Redis keys, so the source marker must reflect the currently
        # connected adapter before cached datasets are read or overwritten.
        self._broker_manifest_cache = None
        self._deadlines.reset()
        self._broker_health_changed.set()

        try:
            client = await self._ensure_ib_client()
        except MarketDataServiceError:
            LOGGER.warning(
                "market.subscriptions.resubscribe.failed",
                extra={"event": "market.subscriptions.resubscribe", "reason": "ib_unavailable"},
            )
            return

        if client is None:
            LOGGER.warning(
                "market.subscriptions.resubscribe.failed",
                extra={"event": "market.subscriptions.resubscribe", "reason": "ib_none"},
            )
            return

        if rejections:
            if not retry_entitlements:
                await self._broker_cache_source()  # Fill the manifest with the reconnected source.
            if retry_entitlements or previous_source is None or previous_source != self._price_entitlement_source():
                rejections.clear()

        async with self._subscriptions_lock:
            handles = list(self._subscriptions.values())

        if not handles:
            LOGGER.info(
                "market.subscriptions.resubscribe.skipped",
                extra={"event": "market.subscriptions.resubscribe", "active": 0},
            )
            return

        LOGGER.info(
            "market.subscriptions.resubscribe.start",
            extra={
                "event": "market.subscriptions.resubscribe.start",
                "active": len(handles),
            },
        )

        handles_to_restart: list[_SubscriptionHandle] = []
        for handle in handles:
            try:
                # A task waiting on the old connection must not suppress the
                # new source event through bootstrap's per-subscription dedup.
                previous_bootstrap = self._bootstrap_tasks.get(handle.config.subscription_id)
                self._cancel_bootstrap_task(handle.config.subscription_id)
                if previous_bootstrap is not None and not previous_bootstrap.done():
                    with suppress(asyncio.CancelledError):
                        await previous_bootstrap
                stopped = await handle.stop(reason="ib_reconnect")
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception(
                    "Failed to stop subscription %s during IB reconnect",
                    handle.config.subscription_id,
                )
                continue
            if not stopped:
                LOGGER.warning(
                    "Skipping immediate restart for %s because one or more stream tasks did not stop cleanly during IB reconnect",
                    handle.config.subscription_id,
                    extra={
                        "event": "market.subscriptions.resubscribe.skip_restart",
                        "subscription_id": handle.config.subscription_id,
                        "symbol": handle.config.symbol,
                        "reason": "stop_timeout",
                    },
                )
                continue
            handles_to_restart.append(handle)

        restarted = 0
        for handle in handles_to_restart:
            if self._subscriptions.get(handle.config.subscription_id) is not handle:
                continue
            try:
                await handle.start()
                if (
                    self._subscriptions.get(handle.config.subscription_id) is handle
                    and handle.config.enable_bars
                    and not self._latest_bar.get(handle.config.subscription_id)
                    and not self._historical_bars.get(handle.config.subscription_id)
                ):
                    # First subscription may have skipped history while the
                    # broker was offline. Recover once on this actual connection
                    # event, including while live streams pause for market close.
                    self._ensure_bootstrap_task(handle, reason="ib_reconnect")
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception(
                    "Failed to restart subscription %s after IB reconnect",
                    handle.config.subscription_id,
                )
            else:
                restarted += 1

        LOGGER.info(
            "market.subscriptions.resubscribe.complete",
            extra={
                "event": "market.subscriptions.resubscribe.complete",
                "active": len(handles),
                "restarted": restarted,
            },
        )

    async def resubscribe_all(self) -> None:
        await self._resubscribe_active_streams(retry_entitlements=True)

    def _schedule_qualification_recovery(self, config, exc):
        task = self._qualification_recovery_task
        if task is not None and not task.done():
            return
        async def recover():
            try:
                # A missing asset/unsupported contract is not a broken socket.
                # Restarting Runner here retires valid option position scopes.
                adapter_id = await self._active_broker_adapter_id()
                if not adapter_id or adapter_id.lower() != 'ibkr_paper':
                    return
                health_reader = getattr(self, 'health_snapshot', None)
                if callable(health_reader):
                    health = await health_reader()
                    if (health.get('ib_connected') is True
                            and health.get('active_subscription_count', 0) > health.get('stale_stream_count', 0)):
                        LOGGER.warning('Contract qualification deferred while other broker streams remain healthy',
                            extra={'subscription_id':config.subscription_id, 'symbol':config.symbol})
                        return
                await self._request_broker_runner_restart(reason='contract_qualification_unavailable',
                    details=dict(subscription_id=config.subscription_id,symbol=config.symbol,
                                 stream=_subscription_stream_label(config),error=str(exc)))
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception('Contract qualification recovery failed')
        self._qualification_recovery_task = asyncio.create_task(recover(),name='market-qualification-recovery')


    async def _resolve_contract(self, config: MarketDataSubscription) -> Any:
        if _is_default_index_future_root_config(config):
            config.contract = None
            config.metadata = _strip_stale_index_future_contract_metadata(config.metadata)

        contract = contract_descriptor(config.contract)
        metadata = config.metadata if isinstance(config.metadata, Mapping) else {}
        if isinstance(contract, Contract) and metadata.get("adapterQualified") is True:
            return contract
        if isinstance(contract, Contract) and getattr(contract, "conId", None):
            return contract

        result = self._contract_resolver(config)
        if inspect.isawaitable(result):
            contract_candidate = contract_descriptor(await result)
        else:
            contract_candidate = contract_descriptor(result)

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
            try:
                client = await self._ensure_ib_client()
                if client is None:
                    if self.settings.allow_degraded_mode:
                        LOGGER.warning(
                            "IB client unavailable, using unqualified contract for %s in degraded mode",
                            config.subscription_id,
                        )
                        config.contract = contract_candidate
                        return contract_candidate
                    else:
                        raise MarketDataServiceError(
                            f"IB client unavailable and contract qualification required for {config.subscription_id}"
                        )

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
                            if _is_non_retryable_broker_capability(exc):
                                LOGGER.warning(
                                    "Contract is unsupported by the active broker adapter for %s: %s",
                                    config.subscription_id,
                                    exc,
                                    extra={
                                        "event": "market_data.contract.unsupported",
                                        "subscription_id": config.subscription_id,
                                        "symbol": config.symbol,
                                        "broker_error_code": getattr(exc, "code", None),
                                    },
                                )
                                raise
                            service_unavailable = _is_contract_qualification_service_unavailable(exc)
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
                            if service_unavailable:
                                message = (
                                    "Unable to qualify contract for "
                                    f"{config.subscription_id}; broker runner unavailable"
                                )
                                self._schedule_qualification_recovery(config,exc)
                                raise ContractQualificationServiceUnavailableError(message) from exc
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
                        # 仅在未请求实时流（ticker/dom）时允许降级使用未资格化合约
                        allow_unqualified = not (config.enable_dom or config.enable_ticker)
                        if allow_unqualified and self.settings.allow_degraded_mode:
                            LOGGER.warning(
                                "Unable to qualify contract for %s; using unqualified contract for bars only",
                                config.subscription_id,
                                extra={
                                    "event": "market_data.contract.qualification_failure_degraded_bars",
                                    "subscription_id": config.subscription_id,
                                    "snapshots": snapshots,
                                },
                            )
                            config.contract = contract_candidate
                            return contract_candidate
                        else:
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
                            if config.enable_dom or config.enable_ticker:
                                message += " (required for DOM/ticker subscriptions)"
                            if last_exc is not None:
                                raise ContractQualificationError(message) from last_exc
                            raise ContractQualificationError(message)
            except ContractQualificationServiceUnavailableError:
                raise
            except BrokerCapabilityError:
                raise
            except Exception as exc:
                if _is_contract_qualification_service_unavailable(exc):
                    message = (
                        "Unable to qualify contract for "
                        f"{config.subscription_id}; broker runner unavailable"
                    )
                    self._schedule_qualification_recovery(config,exc)
                    raise ContractQualificationServiceUnavailableError(message) from exc
                if self.settings.allow_degraded_mode:
                    LOGGER.warning(
                        "Contract qualification failed for %s due to IB error; using unqualified contract in degraded mode: %s",
                        config.subscription_id,
                        exc,
                    )
                    config.contract = contract_candidate
                    return contract_candidate
                else:
                    raise

        config.contract = contract_candidate
        return contract_candidate

    @staticmethod
    def _native_daily_session(config: MarketDataSubscription, timeframe: str, use_rth: bool) -> DailySession | None:
        return native_daily_session(
            config.symbol, timeframe, sec_type=config.sec_type, exchange=config.exchange,
            currency=config.currency, use_rth=use_rth,
        )

    async def _publish_daily_chart(
        self, config: MarketDataSubscription, bars: list[dict[str, Any]], *, source: str,
    ) -> None:
        await self._publish(self.settings.channel_name("market_data.backfill.history"), {
            "symbol": config.symbol,
            "timeframe": "bar_1d",
            "bars": bars,
            "is_snapshot": True,
            "source": source,
        })

    async def _run_paxos_daily_chart(
        self, handle: _SubscriptionHandle, client: BrokerRunnerClient, contract: Any,
        quotes: asyncio.Queue[tuple[datetime, float]],
    ) -> None:
        # IB groups weekend trades in its Monday daily candle. Hourly
        # AGGTRADES observes the actual 16:01–16:00 ET session boundaries.
        # Seed from broker OHLCV, then use the existing price push to advance
        # the active bar and refresh broker volume when the source hour changes.
        rows = []
        quote = None
        requested = None
        retry_at = 0.0
        while True:
            as_of = datetime.now(UTC)
            session = paxos_daily_session(as_of)
            request_key = (as_of.replace(minute=0, second=0, microsecond=0), session)
            if request_key != requested or (retry_at and monotonic() >= retry_at):
                requested = request_key
                try:
                    async with self._claim_live_request(
                        stream="historical_bars", symbol=handle.config.symbol, timeframe="bar_1h",
                    ):
                        async with _optional_historical_gate(self._historical_gate, priority=True):
                            hourly = await client.get_historical_data(
                                contract, end_datetime="", duration="5 D", bar_size="1 hour",
                                what_to_show="AGGTRADES", use_rth=False,
                            )
                    if aggregate := aggregate_paxos_days(hourly or [], as_of=as_of):
                        rows = aggregate
                except Exception:
                    LOGGER.warning("Paxos chart history unavailable for %s", handle.config.symbol, exc_info=True)
                has_active = session is None or (rows and rows[-1]["timestamp"] == session[0].isoformat())
                retry_at = 0.0 if has_active else monotonic() + 30
                if not quotes.empty():
                    quote = quotes.get_nowait()
            if rows:
                tail = rows[-1]
                if quote is not None and session and tail["timestamp"] == session[0].isoformat():
                    stamp, price = quote
                    if session[1] <= stamp < session[2]:
                        tail.update(high=max(tail["high"], price), low=min(tail["low"], price), close=price)
                bars = [self._normalise_bar_values(handle.config, dict(row))[0] for row in rows]
                await self._publish_daily_chart(handle.config, bars, source="paxos_daily_chart")
            quote = await quotes.get()
            await asyncio.sleep(0.25)
            if not quotes.empty():
                quote = quotes.get_nowait()

    def _offer_paxos_chart_price(self, payload: Mapping[str, Any]) -> None:
        symbol = str(payload.get("symbol") or "").upper()
        handle = self._subscriptions.get(f"{symbol}|bar_1d")
        if handle is None or handle.daily_chart_quotes is None:
            return
        stamp = _parse_iso_timestamp(payload.get("timestamp"))
        price = payload.get("price")
        if stamp is None or payload.get("price_source") != "last" or not isinstance(price, (int, float)):
            return
        quotes = handle.daily_chart_quotes
        if quotes.full():
            quotes.get_nowait()
        quotes.put_nowait((stamp, price))

    async def _handle_bar_update(
        self, handle: _SubscriptionHandle, bar: HistoricalBar, *,
        delivery_kind="PUSH", daily_session: DailySession | None = None,
    ) -> None:
        received_at = datetime.now(UTC)
        started_at = monotonic()
        throttle = handle.config.bar_throttle(self.settings)
        bar_dict = _bar_to_dict(bar)
        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        timestamp = bar_dict["timestamp"]
        watermark = self._bar_watermarks.get(handle.config.subscription_id)
        native_closed = getattr(bar, "is_closed", None)
        if native_closed is not None:
            if watermark and timestamp < watermark:
                return
            _, _, start, end = _resolve_bar_interval_metadata(
                timeframe=timeframe, bar_size=handle.config.resolved_bar_size(self.settings), timestamp=timestamp,
            )
            if start is None or end is None or received_at < start:
                return
            if native_closed is False:
                if received_at >= end or timestamp == watermark:
                    return
                preview, _ = self._normalise_bar_values(handle.config, bar_dict)
                handle.forming_bar = dict(
                    preview, status="ok", symbol=handle.config.symbol, subscription_id=handle.config.subscription_id,
                    timeframe=timeframe, start=start, end=end, is_closed=False, observed_at=received_at,
                )
                return
            if received_at < end:
                return
            bar_dict.update(start=start, end=end, is_closed=True)
        if daily_session:
            bounds = daily_session(bar.time)
            if bounds is None:
                return
            session_start, session_end = bounds
            if received_at < session_start or (watermark and timestamp < watermark):
                return
            closed = received_at >= session_end
            bar_dict.update(
                start=session_start.isoformat(), end=session_end.isoformat(), is_closed=closed,
            )
            if not closed:
                preview, _ = self._normalise_bar_values(handle.config, bar_dict)
                await self._publish_daily_chart(handle.config, [preview], source="broker_daily_preview")
                return
        elif (
            is_paxos_daily(timeframe, handle.config.sec_type, handle.config.exchange)
            and not paxos_native_day_is_closed(bar.time, as_of=received_at)
        ):
            return
        is_new_bar = watermark is None or (timestamp is not None and timestamp > watermark)
        bar_dict, context = self._normalise_bar_values(handle.config, bar_dict)
        payload = self._serialize_bar_update(handle, bar_dict, context=context)
        payload['delivery_kind'] = delivery_kind
        cached_bar = dict(bar_dict)
        payload_bar = payload.get("bar")
        if isinstance(payload_bar, Mapping):
            cached_bar = {**cached_bar, **dict(payload_bar)}
        history_tail: list[Mapping[str, Any]] = []
        async with self._state_lock:
            self._latest_bar[handle.config.subscription_id] = dict(bar_dict)
            history = self._enforce_bar_history_limit(handle.config)
            if history and history[-1].get("timestamp") == timestamp:
                history[-1] = dict(bar_dict)
            else:
                history.append(dict(bar_dict))
            if is_new_bar:
                history_tail = list(history)[-12:]
            self._bar_watermarks[handle.config.subscription_id] = timestamp
            indicator_bars = list(history)
        indicator_snapshot = self._builtin_indicators.update_bars(
            handle.config.symbol,
            timeframe,
            indicator_bars,
        )
        simulated_adapter = await self._broker_adapter_is_simulated()
        await self._append_bars_to_redis(handle, [cached_bar], timeframe=timeframe)
        history_cache_manager = getattr(self, "_history_cache_manager", None)
        if history_cache_manager is not None and not simulated_adapter:
            with suppress(Exception):
                await history_cache_manager.append_bars(
                    symbol=handle.config.symbol,
                    timeframe=timeframe,
                    bars=[cached_bar],
                )
        should_publish = self._should_publish(handle, "bar", throttle)
        if is_new_bar and not should_publish:
            handle.last_bar_monotonic = asyncio.get_running_loop().time()
            should_publish = True
        if not should_publish:
            if delivery_kind == 'PUSH':
                self._schedule_bar_close_confirmation(handle, reference_at=_parse_iso_timestamp(timestamp))
            return
        if is_new_bar and len(history_tail) > 1:
            payload = dict(payload)
            payload["bars"] = [dict(record) for record in history_tail]
            payload["is_snapshot"] = True
        await self._publish(handle.config.bar_channel_name(self.settings), payload)
        await self._publish(self._indicator_channel(handle.config.symbol), indicator_snapshot)
        finished_at = monotonic()
        payload_bar = payload.get("bar")
        bar_end = None
        is_closed = payload.get("is_closed")
        if isinstance(payload_bar, Mapping):
            bar_end = _parse_iso_timestamp(payload_bar.get("end"))
            if is_closed is None:
                is_closed = payload_bar.get("is_closed")
        end_lag_seconds = (
            max(0.0, (received_at - bar_end.astimezone(UTC)).total_seconds())
            if bar_end is not None
            else None
        )
        if is_closed is True:
            closed_log_key = (handle.config.subscription_id, bar_dict.get("timestamp"))
            should_log_closed = closed_log_key not in self._bar_closed_publish_logged
            if should_log_closed:
                self._bar_closed_publish_logged.add(closed_log_key)
                if len(self._bar_closed_publish_logged) > 2048:
                    self._bar_closed_publish_logged.clear()
        else:
            should_log_closed = False
        if should_log_closed:
            LOGGER.info(
                "Closed bar published",
                extra={
                    "event": "market_data.bar.closed_published",
                    "subscription_id": handle.config.subscription_id,
                    "symbol": handle.config.symbol,
                    "timeframe": timeframe,
                    "channel": handle.config.bar_channel_name(self.settings),
                    "timestamp": bar_dict.get("timestamp"),
                    "bar_end": payload_bar.get("end") if isinstance(payload_bar, Mapping) else None,
                    "end_lag_seconds": end_lag_seconds,
                    "handler_duration_ms": round((finished_at - started_at) * 1000.0, 3),
                    "received_at": received_at.isoformat(),
                    "published_at": datetime.now(UTC).isoformat(),
                },
            )
        if delivery_kind == 'PUSH':
            self._schedule_bar_close_confirmation(handle, reference_at=_parse_iso_timestamp(timestamp))
        await self._mark_stream_push(handle.config.subscription_id, "bars", delivery_kind=delivery_kind)
        if is_new_bar:
            log_key = f"{handle.config.subscription_id}:{timeframe}"
            if log_key not in self._bar_publish_logged:
                self._bar_publish_logged.add(log_key)
                LOGGER.debug(
                    "Published bar update to redis",
                    extra={
                        "event": "market_data.bar.publish",
                        "subscription_id": handle.config.subscription_id,
                        "symbol": handle.config.symbol,
                        "timeframe": timeframe,
                        "channel": handle.config.bar_channel_name(self.settings),
                        "timestamp": bar_dict.get("timestamp"),
                    },
                )

    async def _handle_dom_snapshot(self, handle: _SubscriptionHandle, snapshot: DOMSnapshot) -> None:
        throttle = handle.config.dom_throttle(self.settings)
        payload = self._serialize_dom_snapshot(handle, snapshot)
        async with self._state_lock:
            self._latest_dom[handle.config.subscription_id] = payload
        await self._ensure_dom_processor_restored(handle, payload)
        metrics = self._compute_dom_metrics(handle, payload)
        if not self._should_publish(handle, "dom", throttle):
            return
        await self._append_dom_snapshot_to_redis(handle, payload)
        if metrics:
            await self._append_dom_metrics_to_redis(handle, metrics)
            for indicator_snapshot in self._builtin_indicators.update_cvd(
                handle.config.symbol,
                metrics.get("timestamp"),
                metrics.get("cvd"),
            ):
                await self._publish(
                    self._indicator_channel(handle.config.symbol),
                    indicator_snapshot,
                )
        await self._publish(handle.config.dom_channel_name(self.settings), payload)
        await self._mark_stream_push(handle.config.subscription_id, "dom")

    async def _handle_price_tick(self, handle: _SubscriptionHandle, tick: RealTimePrice) -> None:
        throttle = handle.config.price_throttle(self.settings)
        if not self._should_publish(handle, "ticker", throttle):
            return
        payload = self._serialize_price_tick(handle, tick)
        latest_price_payload = _build_latest_price_payload(payload, observed_at=datetime.now(UTC))
        latest_price_payload['delivery_kind'] = 'PUSH'
        self._offer_paxos_chart_price(latest_price_payload)
        async with self._state_lock:
            self._latest_ticker[handle.config.subscription_id] = payload
            self._latest_price[handle.config.subscription_id] = latest_price_payload
        if handle.config.enable_ticker:
            await self._publish(handle.config.ticker_channel_name(self.settings), payload)
            await self._mark_stream_push(handle.config.subscription_id, "ticker")
        if getattr(handle.config, "enable_latest_price", False):
            await self._publish(
                handle.config.latest_price_channel_name(self.settings),
                latest_price_payload,
            )
            await self._mark_stream_push(handle.config.subscription_id, "latest_price")

    async def _handle_latest_price_bar(
        self,
        handle: _SubscriptionHandle,
        bar: HistoricalBar,
    ) -> None:
        throttle = handle.config.price_throttle(self.settings)
        if not self._should_publish(handle, "ticker", throttle):
            return

        price_bar_config = _latest_price_bar_config(handle.config)
        price_bar_handle = _SubscriptionHandle(self, price_bar_config, handle.contract)
        payload = self._serialize_bar_update(price_bar_handle, _bar_to_dict(bar))
        latest_price_payload = _build_latest_price_payload_from_bar(
            payload,
            observed_at=datetime.now(UTC),
            subscription_id=handle.config.subscription_id,
        )
        latest_price_payload['delivery_kind'] = 'PUSH'
        async with self._state_lock:
            self._latest_bar[price_bar_config.subscription_id] = dict(payload)
            self._latest_price[handle.config.subscription_id] = latest_price_payload
        if getattr(handle.config, "enable_latest_price", False):
            await self._publish(
                handle.config.latest_price_channel_name(self.settings),
                latest_price_payload,
            )
            await self._mark_stream_push(handle.config.subscription_id, "latest_price")

    def _resolve_bar_history_limit(self, config: MarketDataSubscription) -> int | None:
        limit = int(getattr(self.settings, "max_in_memory_bars", 0) or 0)
        if limit <= 0:
            return None
        try:
            duration = _parse_duration(config.resolved_bar_duration(self.settings))
        except Exception:
            duration = timedelta(0)
        try:
            timeframe = config.resolved_bar_timeframe(self.settings)
            interval = _timeframe_interval(timeframe)
        except Exception:
            interval = timedelta(0)
        if interval <= timedelta(0):
            return limit
        interval_seconds = max(interval.total_seconds(), 1.0)
        duration_seconds = max(duration.total_seconds(), 0.0)
        window = math.ceil(duration_seconds / interval_seconds)
        window = max(1, window + 5)
        return max(1, min(limit, window))

    def _enforce_bar_history_limit(
        self,
        config: MarketDataSubscription,
        history: Iterable[Mapping[str, Any]] | None = None,
    ) -> deque[Mapping[str, Any]]:
        limit = self._resolve_bar_history_limit(config)
        existing = (
            history
            if history is not None
            else self._historical_bars.get(config.subscription_id)
        )

        if limit is None or limit <= 0:
            bounded = deque(maxlen=0)
        elif isinstance(existing, deque) and existing.maxlen == limit:
            bounded = existing
        else:
            if history is not None:
                existing_list = list(existing or ())
                effective_limit = max(1, len(existing_list))
                if limit is not None and limit >= effective_limit:
                    effective_limit = limit
                bounded = deque(existing_list, maxlen=effective_limit)
            else:
                bounded = deque(existing or (), maxlen=limit)

        self._historical_bars[config.subscription_id] = bounded
        return bounded

    async def _resolve_subscription(
        self,
        symbol: str,
        *,
        timeframe: str | None = None,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        require_active: bool,
        required_capability: str | None = None,
    ) -> tuple[MarketDataSubscription, bool]:
        symbol_key = symbol.strip().upper()
        if not symbol_key:
            raise SymbolSubscriptionNotFoundError("symbol must not be empty")
        timeframe_key = _coerce_supported_bar_timeframe(timeframe) if timeframe else None
        sec_type_key = sec_type.upper() if sec_type else None
        exchange_key = exchange.upper() if exchange else None
        currency_key = currency.upper() if currency else None
        local_symbol_key = normalize_contract_local_symbol(local_symbol)

        async with self._subscriptions_lock:
            active_matches: list[MarketDataSubscription] = []
            for handle in self._subscriptions.values():
                config = handle.config
                if _config_matches(
                    config,
                    symbol_key,
                    timeframe_key,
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
                        timeframe_key,
                        sec_type_key,
                        exchange_key,
                        currency_key,
                        local_symbol_key,
                    ):
                        passive_matches.append(config)
                matches = [*active_matches, *passive_matches]
                active_flags = [True] * len(active_matches) + [False] * len(passive_matches)

        if required_capability:
            capability_key = required_capability.strip().lower()
            capability_map = {
                "bars": ("enable_bars",),
                "dom": ("enable_dom",),
                "ticker": ("enable_ticker",),
                "latest_price": ("enable_latest_price",),
                "price_quote": ("enable_ticker", "enable_latest_price"),
            }
            capability_attrs = capability_map.get(capability_key)
            if capability_attrs is None:
                raise ValueError(f"Unsupported subscription capability '{required_capability}'")
            filtered = [
                (config, is_active)
                for config, is_active in zip(matches, active_flags, strict=False)
                if any(getattr(config, attr, False) for attr in capability_attrs)
            ]
            matches = [config for config, _ in filtered]
            active_flags = [is_active for _, is_active in filtered]

        if not matches:
            raise SymbolSubscriptionNotFoundError(
                _format_not_found_message(
                    symbol_key,
                    timeframe_key,
                    sec_type_key,
                    exchange_key,
                    currency_key,
                    local_symbol_key,
                )
            )
        if len(matches) > 1:
            if timeframe_key is not None:
                exact_subscription_id = f"{symbol_key}|{timeframe_key}"
                exact_matches = [
                    (config, is_active)
                    for config, is_active in zip(matches, active_flags, strict=False)
                    if config.subscription_id.upper() == exact_subscription_id.upper()
                ]
                if len(exact_matches) == 1:
                    return exact_matches[0]
            raise SymbolSubscriptionAmbiguousError(
                _format_ambiguous_message(
                    symbol_key,
                    timeframe_key,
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
        timeframe: str | None,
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
            bar_timeframe=timeframe,
            keep_up_to_date=False,
        )
        await self._prepare_adapter_qualified_contract(snapshot_config)
        contract = await self._resolve_contract(snapshot_config)
        client = await self._ensure_ib_client()

        if client is None:
            if self.settings.allow_degraded_mode:
                LOGGER.warning(
                    "IB client unavailable, using placeholder snapshot for %s in degraded mode",
                    snapshot_config.subscription_id,
                )
                placeholder = self._build_placeholder_snapshot(
                    snapshot_config,
                    kind="bar",
                    reason="ib_unavailable",
                )
                async with self._state_lock:
                    self._enforce_bar_history_limit(snapshot_config)
                    self._latest_bar[snapshot_config.subscription_id] = dict(placeholder)
                if not is_active:
                    await self._store_passive_config(snapshot_config)
                return placeholder
            else:
                raise RealTimeDataUnavailableError(
                    "IB client unavailable for historical bars",
                    reason="ib_unavailable",
                )

        timeframe = snapshot_config.resolved_bar_timeframe(self.settings)
        async with self._live_request_lock(
            stream="bars",
            symbol=snapshot_config.symbol,
            timeframe=timeframe,
        ):
            if self._has_live_request_claim(
                stream="bars",
                symbol=snapshot_config.symbol,
                timeframe=timeframe,
            ):
                payload = await self._wait_for_live_payload(
                    subscription_id=snapshot_config.subscription_id,
                    payload_kind="bars",
                )
                if payload is not None:
                    return payload

            historical_gate = self._historical_gate
            try:
                async with self._claim_live_request(
                    stream="historical_bars",
                    symbol=snapshot_config.symbol,
                    timeframe=timeframe,
                ):
                    async with _optional_historical_gate(historical_gate):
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
                if _is_broker_runner_request_unavailable(exc):
                    await self._request_broker_runner_restart(
                        reason="historical_snapshot_broker_runner_unavailable",
                        details={
                            "subscription_id": snapshot_config.subscription_id,
                            "symbol": snapshot_config.symbol,
                            "stream": "bars",
                            "timeframe": timeframe,
                            "error": str(exc),
                        },
                    )
                raise RealTimeDataUnavailableError(
                    (
                        "Failed to fetch real-time bars from IB for "
                        f"{snapshot_config.symbol}"
                    ),
                    reason="ib_request_failed",
                ) from exc

        if (
            bars
            and is_paxos_daily(timeframe, snapshot_config.sec_type, snapshot_config.exchange)
            and await self._active_broker_adapter_id() == "ibkr_paper"
        ):
            now = datetime.now(UTC)
            bars = [bar for bar in bars if paxos_native_day_is_closed(bar.time, as_of=now)]
        if not bars:
            placeholder = self._build_placeholder_snapshot(
                snapshot_config,
                kind="bar",
                reason="ib_no_data",
            )
            async with self._state_lock:
                self._enforce_bar_history_limit(snapshot_config)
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
            self._enforce_bar_history_limit(
                snapshot_config, [dict(record) for record in bar_dicts]
            )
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
        timezone: str | tzinfo | None = None,
        sec_type: str | None = None,
        exchange: str | None = None,
        currency: str | None = None,
        local_symbol: str | None = None,
        use_rth: bool | None = None,
        require_complete: bool = False,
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
                timeframe=timeframe_token,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                local_symbol=local_symbol,
                require_active=False,
            )
        except SymbolSubscriptionError as exc:
            metadata: dict[str, Any] = {}
            if local_symbol:
                metadata["local_symbol"] = local_symbol
            inferred_sec_type = _infer_security_type(symbol, sec_type, metadata)
            inferred_exchange = exchange
            if inferred_sec_type == "FUT":
                inferred_exchange = normalize_index_future_exchange(symbol, exchange)
            config = MarketDataSubscription(
                symbol=symbol,
                sec_type=inferred_sec_type,
                exchange=inferred_exchange,
                currency=currency,
                local_symbol=local_symbol,
                enable_bars=False,
                enable_dom=False,
                enable_ticker=False,
                keep_up_to_date=False,
            )
            LOGGER.info(
                "Historical fetch using inferred subscription config",
                extra={
                    "symbol": symbol,
                    "sec_type": config.sec_type,
                    "exchange": config.exchange,
                    "currency": config.currency,
                    "local_symbol": config.local_symbol,
                    "reason": str(exc),
                },
            )

        # Determine chunking strategy
        match = _TIMEFRAME_TOKEN.match(timeframe_token)
        if match:
            val = int(match.group("value"))
            u = match.group("unit").lower()
            if u == "s":
                interval_td = timedelta(seconds=val)
            elif u == "m":
                interval_td = timedelta(minutes=val)
            elif u == "h":
                interval_td = timedelta(hours=val)
            elif u == "d":
                interval_td = timedelta(days=val)
            elif u == "w":
                interval_td = timedelta(weeks=val)
            else:
                interval_td = timedelta(minutes=1)
        else:
            interval_td = timedelta(minutes=1)

        explicit_local_symbol = normalize_contract_local_symbol(local_symbol)

        is_index_future = is_index_future_symbol(symbol)
        chunks: list[tuple[datetime, datetime]] = []
        max_chunk_span = _historical_chunk_max_span(interval_td)

        if is_index_future:
            chunks = list(
                iter_future_chunk_ranges(
                    fetch_start,
                    end_utc,
                    interval_td,
                    max_span=max_chunk_span,
                )
            )
        elif (end_utc - fetch_start) > max_chunk_span:
            chunks = list(
                iter_chunk_ranges(
                    fetch_start,
                    end_utc,
                    interval_td,
                    max_span=max_chunk_span,
                )
            )
        else:
            chunks = [(fetch_start, end_utc)]

        client = await self._ensure_ib_client()
        if client is None:
            if self.settings.allow_degraded_mode and not require_complete:
                LOGGER.warning(
                    "IB client unavailable, returning empty bars for %s in degraded mode",
                    symbol
                )
                return []
            else:
                raise MarketDataServiceError("IB client unavailable for historical bars")

        bar_size = _timeframe_to_ib_bar_size(timeframe_token)
        daily_session = None
        paxos_daily = False
        if timeframe_token == "bar_1d" and await self._active_broker_adapter_id() == "ibkr_paper":
            daily_session = self._native_daily_session(
                config, timeframe_token, config.resolved_bar_use_rth(self.settings) if use_rth is None else use_rth,
            )
            paxos_daily = is_paxos_daily(timeframe_token, config.sec_type, config.exchange)
        as_of = min(end_utc, datetime.now(UTC))
        all_bars: list[Any] = []
        historical_gate = self._historical_gate
        sub_span_days = 7 if interval_td <= timedelta(minutes=1) else 30
        sub_span = timedelta(days=sub_span_days)

        for chunk_start, chunk_end in chunks:
            # Clone config for this chunk
            req_config = replace(config)
            if req_config.metadata:
                req_config.metadata = req_config.metadata.copy()
            else:
                req_config.metadata = {}

            # Handle futures expiry logic
            if is_index_future or req_config.sec_type == "FUT":
                # Resolve the contract that was active for this historical
                # slice.  Using the request's final end time for every slice
                # incorrectly asks IB for (for example) MNQZ6 even when the
                # slice belongs to an older quarterly contract, which yields
                # HMDS error 162 and leaves multi-timeframe strategies starved.
                req_config.metadata["reference_date"] = chunk_end.isoformat()
                req_config.metadata["include_expired"] = True
                # Clear existing contract to force re-resolution
                req_config.contract = None
            if (is_index_future or req_config.sec_type == "FUT") and not explicit_local_symbol:
                req_config.local_symbol = None
                req_config.metadata = _strip_stale_index_future_contract_metadata(
                    req_config.metadata
                )
                req_config.metadata["reference_date"] = chunk_end.isoformat()
                req_config.metadata["include_expired"] = True

            try:
                contract = await self._resolve_contract(req_config)
            except Exception as exc:
                if require_complete:
                    raise MarketDataServiceError("Historical contract resolution incomplete") from exc
                LOGGER.warning(
                    "Failed to resolve contract for historical chunk",
                    extra={
                        "symbol": symbol,
                        "chunk_start": chunk_start,
                        "chunk_end": chunk_end,
                        "error": str(exc),
                    },
                )
                continue

            use_regular_trading_hours = (
                req_config.resolved_bar_use_rth(self.settings)
                if use_rth is None
                else use_rth
            )

            async def _fetch_range(
                range_start: datetime, range_end: datetime
            ) -> list[Any]:
                # Chunk ranges describe inclusive bar-open timestamps. IB
                # cuts its final bar at end_datetime, even for old history.
                # Read an extra interval so internal chunk tails can close,
                # and overlap the preceding interval for unaligned bounds.
                intraday = interval_td < timedelta(days=1)
                request_start, request_end = (
                    intraday_history_request_bounds(
                        range_start, range_end, interval_td, overall_end=end_utc,
                    ) if intraday else (range_start, range_end)
                )
                if daily_session:
                    # The bar's date is inside the requested range even when
                    # its session opens on the prior evening. Extend internal
                    # chunks through the closing bell without reading past
                    # the caller's actual as-of time.
                    request_start = range_start - timedelta(days=1)
                    bounds = daily_session(range_end)
                    request_end = min(max(range_end, bounds[1]) if bounds else range_end, end_utc, datetime.now(UTC))
                if (intraday or daily_session) and request_end <= request_start:
                    return []
                duration = _duration_from_bounds(request_start, request_end)
                end_stamp = _format_broker_timestamp(request_end, tz=timezone)
                try:
                    async with self._claim_live_request(
                        stream="historical_bars",
                        symbol=req_config.symbol,
                        timeframe=timeframe_token,
                    ):
                        async with _optional_historical_gate(historical_gate):
                            chunk_bars = await client.get_historical_data(
                                contract,
                                end_datetime=end_stamp,
                                duration=duration,
                                bar_size=bar_size,
                                what_to_show=req_config.resolved_bar_what_to_show(self.settings),
                                use_rth=use_regular_trading_hours,
                            )
                    if not chunk_bars:
                        LOGGER.debug(
                            "IB historical request returned no bars for chunk",
                            extra={
                                "symbol": symbol,
                                "start": range_start,
                                "end": range_end,
                                "contract": _contract_debug_snapshot(contract),
                            },
                        )
                    if intraday:
                        # Never persist a request-truncated bar as a complete
                        # historical bar. A later wall clock cannot make the
                        # missing trades reappear in that cached record.
                        return [
                            bar for bar in chunk_bars or []
                            if (stamp := _ensure_datetime(getattr(bar, "time", None))) is not None
                            and stamp <= range_end
                            and historical_bar_is_complete(
                                stamp, interval_td,
                                request_start=request_start, request_end=request_end,
                            )
                        ]
                    if daily_session:
                        return [
                            bar for bar in chunk_bars or []
                            if (stamp := _ensure_datetime(getattr(bar, "time", None))) is not None
                            and range_start <= stamp <= range_end
                            and (bounds := daily_session(stamp)) is not None
                            and bounds[1] <= request_end
                        ]
                    return list(chunk_bars or [])
                except Exception as exc:
                    if require_complete:
                        raise MarketDataServiceError("Historical range fetch incomplete") from exc
                    if _is_historical_pacing_violation(exc):
                        raise MarketDataServiceError(
                            "IB historical request rejected by pacing limits"
                        ) from exc
                    LOGGER.warning(
                        "Failed to fetch historical bars for chunk",
                        extra={
                            "symbol": symbol,
                            "start": range_start,
                            "end": range_end,
                            "error": str(exc),
                        },
                    )
                    return []

            chunk_bars = await _fetch_range(chunk_start, chunk_end)
            if chunk_bars:
                all_bars.extend(chunk_bars)
                continue

            if (chunk_end - chunk_start) > sub_span:
                sub_ranges = list(
                    iter_chunk_ranges(
                        chunk_start,
                        chunk_end,
                        interval_td,
                        max_span=sub_span,
                    )
                )
                if len(sub_ranges) > 1:
                    LOGGER.info(
                        "Retrying historical chunk with smaller windows after empty response",
                        extra={
                            "symbol": symbol,
                            "start": chunk_start,
                            "end": chunk_end,
                            "sub_span_days": sub_span_days,
                        },
                    )
                for sub_start, sub_end in sub_ranges:
                    if sub_start >= sub_end:
                        continue
                    sub_bars = await _fetch_range(sub_start, sub_end)
                    if sub_bars:
                        all_bars.extend(sub_bars)

        bars = all_bars
        if not bars:
            LOGGER.warning(
                "IB historical request returned no bars (all chunks)",
                extra={
                    "symbol": symbol,
                    "timeframe": timeframe_token,
                    "start": start_utc,
                    "end": end_utc,
                    "chunks_count": len(chunks),
                },
            )

        filtered: list[dict[str, Any]] = []
        for bar in bars:
            timestamp = _ensure_datetime(getattr(bar, "time", None))
            if timestamp is None:
                continue
            if start_utc and timestamp < start_utc:
                continue
            if timestamp > end_utc:
                continue
            if paxos_daily and not paxos_native_day_is_closed(timestamp, as_of=as_of):
                continue
            record = _bar_to_dict(bar)
            record["symbol"] = symbol
            if daily_session and (bounds := daily_session(timestamp)) is not None:
                session_start, session_end = bounds
                record.update(
                    start=session_start.isoformat(), end=session_end.isoformat(), is_closed=True,
                )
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
        paused, _ = self._live_market_data_paused(
            symbol=snapshot_config.symbol,
            exchange=snapshot_config.exchange,
            sec_type=snapshot_config.sec_type,
        )
        if paused:
            placeholder = self._build_placeholder_snapshot(
                snapshot_config,
                kind="dom",
                reason="market_closed",
            )
            async with self._state_lock:
                self._latest_dom[snapshot_config.subscription_id] = dict(placeholder)
            if not is_active:
                await self._store_passive_config(snapshot_config)
            return placeholder
        contract = await self._resolve_contract(snapshot_config)
        client = await self._ensure_ib_client()

        if client is None:
            if self.settings.allow_degraded_mode:
                LOGGER.warning(
                    "IB client unavailable, using placeholder DOM snapshot for %s in degraded mode",
                    snapshot_config.subscription_id,
                )
                placeholder = self._build_placeholder_snapshot(
                    snapshot_config,
                    kind="dom",
                    reason="ib_unavailable",
                )
                async with self._state_lock:
                    self._latest_dom[snapshot_config.subscription_id] = dict(placeholder)
                if not is_active:
                    await self._store_passive_config(snapshot_config)
                return placeholder
            else:
                raise RealTimeDataUnavailableError(
                    "IB client unavailable for DOM snapshot",
                    reason="ib_unavailable",
                )

        try:
            async with self._live_request_lock(
                stream="dom",
                symbol=snapshot_config.symbol,
            ):
                if self._has_live_request_claim(
                    stream="dom",
                    symbol=snapshot_config.symbol,
                ):
                    payload = await self._wait_for_live_payload(
                        subscription_id=snapshot_config.subscription_id,
                        payload_kind="dom",
                    )
                    if payload is not None:
                        return payload
                async with aclosing(
                    await _resolve_async_iterator(
                        client.stream_market_depth(
                            contract,
                            depth=snapshot_config.depth_rows
                            or self.settings.default_depth_rows,
                        )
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
                snapshot_config.enable_dom = False
                await self._disable_dom_capability(snapshot_config.subscription_id)
                await self._store_passive_config(snapshot_config)
                raise RealTimeDataUnavailableError(
                    "DOM strategies are deprecated and incompatible with broker runner v1",
                    reason="dom_not_supported",
                ) from exc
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

    def _forget_price_entitlement_rejection(self, contract: Any) -> None:
        self._price_entitlement_rejections.pop(getattr(contract, "conId", 0), None)

    def _price_entitlement_source(self) -> tuple[str, str, str] | None:
        manifest = self._broker_manifest_cache
        if not isinstance(manifest, Mapping):
            return None
        adapter, environment, profile = (
            str(manifest.get(field) or "").strip()
            for field in ("adapter_id", "environment", "profile_id")
        )
        return (adapter, environment, profile) if adapter and environment and profile else None

    @asynccontextmanager
    async def _real_time_price_request(self, client: Any, contract: Any, *, snapshot: bool):
        # A WebSocket owner can leave and recreate its subscription while the
        # broker is unchanged. Retain only native permission denials, keyed by
        # qualified contract ID so a futures roll is a new request.
        contract_id = getattr(contract, "conId", 0)
        epoch = self._contract_qualification_epoch
        rejection = self._price_entitlement_rejections.get(contract_id)
        if rejection is not None:
            message, details = rejection
            raise _CachedPriceEntitlementError(message, code=_PRICE_ENTITLEMENT_ERROR_CODE, details=details)
        stream = None
        try:
            stream = await _resolve_async_iterator(
                client.stream_real_time_price(contract, snapshot=snapshot)
            )
            yield stream
        except BrokerError as exc:
            if exc.code != _PRICE_ENTITLEMENT_ERROR_CODE:
                raise
            if type(contract_id) is int and contract_id > 0 and epoch == self._contract_qualification_epoch:
                rejections = self._price_entitlement_rejections
                rejections[contract_id] = (str(exc), dict(exc.details))
                if len(rejections) > _PRICE_ENTITLEMENT_MAX_CONTRACTS:
                    rejections.pop(next(iter(rejections)))
            if not isinstance(exc, BrokerCapabilityError):
                raise BrokerCapabilityError(str(exc), code=exc.code, details=exc.details) from exc
            raise
        finally:
            await _close_async_iterator(stream)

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
        if config is not None and snapshot is not None:
            snapshot_config = replace(config, ticker_snapshot=snapshot)
        paused, _ = self._live_market_data_paused(
            symbol=snapshot_config.symbol,
            exchange=snapshot_config.exchange,
            sec_type=snapshot_config.sec_type,
            extended_hours=(snapshot_config.enable_latest_price
                            and not snapshot_config.resolved_bar_use_rth(self.settings)),
        )
        if paused:
            placeholder = await self._closed_market_price_snapshot(snapshot_config)
            if placeholder is None:
                placeholder = self._build_placeholder_snapshot(
                    snapshot_config,
                    kind="ticker",
                    reason="market_closed",
                )
            latest_price_placeholder = _build_latest_price_payload(
                placeholder,
                observed_at=datetime.now(UTC),
            )
            async with self._state_lock:
                self._latest_ticker[snapshot_config.subscription_id] = dict(placeholder)
                self._latest_price[snapshot_config.subscription_id] = latest_price_placeholder
            if not is_active:
                await self._store_passive_config(snapshot_config)
            return placeholder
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
        connection_snapshot: Mapping[str, Any] | None = None
        if client is not None:
            snapshot_fn = getattr(client, "connection_state_snapshot", None)
            if callable(snapshot_fn):
                try:
                    raw_snapshot = snapshot_fn()
                except Exception:
                    raw_snapshot = None
                if isinstance(raw_snapshot, Mapping):
                    connection_snapshot = raw_snapshot
        if connection_snapshot:
            log_extra = {
                **log_extra,
                "ib_connection": dict(connection_snapshot),
            }

        if client is None:
            if self.settings.allow_degraded_mode:
                LOGGER.warning(
                    "IB client unavailable, using placeholder ticker snapshot for %s in degraded mode",
                    snapshot_config.subscription_id,
                )
                placeholder = self._build_placeholder_snapshot(
                    snapshot_config,
                    kind="ticker",
                    reason="ib_unavailable",
                )
                latest_price_placeholder = _build_latest_price_payload(
                    placeholder,
                    observed_at=datetime.now(UTC),
                )
                async with self._state_lock:
                    self._latest_ticker[snapshot_config.subscription_id] = dict(placeholder)
                    self._latest_price[snapshot_config.subscription_id] = latest_price_placeholder
                if not is_active:
                    await self._store_passive_config(snapshot_config)
                return placeholder
            else:
                raise RealTimeDataUnavailableError(
                    "IB client unavailable for ticker snapshot",
                    reason="ib_unavailable",
                )

        async with self._live_request_lock(
            stream="ticker",
            symbol=snapshot_config.symbol,
            timeframe=None,
        ):
            if self._has_live_request_claim(
                stream="ticker",
                symbol=snapshot_config.symbol,
            ):
                payload = await self._wait_for_live_payload(
                    subscription_id=snapshot_config.subscription_id,
                    payload_kind="ticker",
                )
                if payload is not None:
                    return payload
            async with self._real_time_price_request(
                client, contract, snapshot=snapshot_config.ticker_snapshot,
            ) as stream:
                try:
                    tick = await stream.__anext__()
                except StopAsyncIteration:
                    LOGGER.warning(
                        "IB returned no ticker data for snapshot request",
                        extra=log_extra,
                    )
                    tick = None
                except IBMarketDataError as exc:
                    if exc.code == _PRICE_ENTITLEMENT_ERROR_CODE:
                        raise
                    error_text = str(exc)
                    if _is_competing_live_session_error(error_text):
                        await self._record_competing_live_session(
                            subscription_id=snapshot_config.subscription_id,
                            symbol=snapshot_config.symbol,
                            stream="ticker_snapshot",
                            error_text=error_text,
                        )
                        LOGGER.warning(
                            "IB rejected ticker snapshot due to competing live session",
                            extra=log_extra | {"ib_error": error_text},
                        )
                        raise RealTimeDataUnavailableError(
                            (
                                "IB rejected ticker snapshot for "
                                f"{snapshot_config.symbol} due to competing live session"
                            ),
                            reason="ib_competing_live_session",
                        ) from exc
                    LOGGER.exception(
                        "Failed to fetch ticker snapshot for symbol",
                        extra=log_extra,
                    )
                    raise RealTimeDataUnavailableError(
                        f"Failed to fetch ticker snapshot from IB for {snapshot_config.symbol}",
                        reason="ib_request_failed",
                    ) from exc
                except Exception as exc:
                    if isinstance(exc, BrokerError) and exc.code == _PRICE_ENTITLEMENT_ERROR_CODE:
                        raise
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
            latest_price_placeholder = _build_latest_price_payload(
                placeholder,
                observed_at=datetime.now(UTC),
            )
            async with self._state_lock:
                self._latest_ticker[snapshot_config.subscription_id] = dict(placeholder)
                self._latest_price[snapshot_config.subscription_id] = latest_price_placeholder
            if not is_active:
                await self._store_passive_config(snapshot_config)
            return placeholder

        payload = self._serialize_price_tick(
            _SubscriptionHandle(self, snapshot_config, contract),
            tick,
        )
        payload['delivery_kind'] = 'READ'
        latest_price_payload = _build_latest_price_payload(
            payload,
            observed_at=datetime.now(UTC),
        )
        latest_price_payload['delivery_kind'] = 'READ'
        async with self._state_lock:
            self._latest_ticker[snapshot_config.subscription_id] = payload
            self._latest_price[snapshot_config.subscription_id] = latest_price_payload
        await self._publish(
            snapshot_config.latest_price_channel_name(self.settings),
            latest_price_payload,
        )
        if not is_active:
            await self._store_passive_config(snapshot_config)
        return payload

    async def _closed_market_price_snapshot(
        self,
        config: MarketDataSubscription,
    ) -> dict[str, Any] | None:
        async with self._state_lock:
            ticker_payload = self._latest_ticker.get(config.subscription_id)
            latest_price_payload = self._latest_price.get(config.subscription_id)
        if isinstance(ticker_payload, Mapping):
            cached = dict(ticker_payload)
            price, _source = _derive_latest_price_from_ticker_payload(cached)
            if price is not None:
                cached["status"] = "ok"
                cached["reason"] = "market_closed_cached"
                return cached
        if not isinstance(latest_price_payload, Mapping):
            return None
        price = latest_price_payload.get("price")
        if not isinstance(price, (int, float)) or not math.isfinite(float(price)):
            return None
        timestamp = latest_price_payload.get("timestamp") or latest_price_payload.get("observed_at")
        return {
            "subscription_id": config.subscription_id,
            "symbol": config.symbol,
            "sec_type": config.sec_type,
            "exchange": config.exchange,
            "currency": config.currency,
            "local_symbol": config.local_symbol
            or latest_price_payload.get("local_symbol")
            or latest_price_payload.get("localSymbol"),
            "contract_id": latest_price_payload.get("contract_id")
            or latest_price_payload.get("con_id"),
            "status": "ok",
            "reason": "market_closed_cached",
            "timestamp": timestamp,
            "bid": latest_price_payload.get("bid"),
            "ask": latest_price_payload.get("ask"),
            "last": float(price),
            "close": latest_price_payload.get("close"),
            "bid_size": None,
            "ask_size": None,
            "last_size": None,
            "mid_price": latest_price_payload.get("mid_price"),
            "spread": latest_price_payload.get("spread"),
            "open": latest_price_payload.get("open"),
            "high": latest_price_payload.get("high"),
            "low": latest_price_payload.get("low"),
            "volume": latest_price_payload.get("volume"),
        }

    async def _publish_closed_market_price_snapshot(
        self,
        handle: _SubscriptionHandle,
    ) -> bool:
        payload = await self._closed_market_price_snapshot(handle.config)
        if payload is None:
            return False
        latest_price_payload = _build_latest_price_payload(
            payload,
            observed_at=datetime.now(UTC),
        )
        latest_price_payload['delivery_kind'] = 'READ'
        async with self._state_lock:
            self._latest_ticker[handle.config.subscription_id] = dict(payload)
            self._latest_price[handle.config.subscription_id] = latest_price_payload
        if handle.config.enable_ticker:
            await self._publish(handle.config.ticker_channel_name(self.settings), payload)
            await self._mark_stream_push(handle.config.subscription_id, "ticker", delivery_kind='READ')
        if getattr(handle.config, "enable_latest_price", False):
            await self._publish(
                handle.config.latest_price_channel_name(self.settings),
                latest_price_payload,
            )
            await self._mark_stream_push(handle.config.subscription_id, "latest_price", delivery_kind='READ')
        return True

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
            owners = _clone_owner_state_map(
                self._subscription_owners.get(config.subscription_id, {})
            )
            self._passive_configs[config.subscription_id] = _PassiveSubscriptionRecord(
                config=config, owners=owners
            )
            self._passive_marks[config.subscription_id] = datetime.now(UTC)
        self._deadlines.notify()

    def _default_contract_factory(self, config: MarketDataSubscription) -> Any:
        if config.contract is not None:
            return config.contract

        metadata = _flatten_subscription_metadata(
            config.metadata if isinstance(config.metadata, Mapping) else None
        )
        if isinstance(metadata.get("contractIdentity"), Mapping):
            identity = _subscription_contract_hint(config)
            if identity is not None:
                for attribute, key in (("sec_type", "secType"), ("exchange", "exchange"),
                                       ("currency", "currency"), ("local_symbol", "localSymbol")):
                    if identity.get(key) not in (None, ""):
                        setattr(config, attribute, identity[key])
                return identity
        if _is_default_index_future_root_config(config):
            metadata = _strip_stale_index_future_contract_metadata(metadata)
            config.metadata = metadata or None

        params = ContractParams(
            symbol=config.symbol,
            sec_type=config.sec_type,
            exchange=config.exchange,
            currency=config.currency,
            local_symbol=config.local_symbol,
            metadata=metadata,
        )

        result = self._contract_factory.build(params)
        config.sec_type = result.sec_type
        config.exchange = result.exchange
        config.currency = result.currency
        config.local_symbol = result.local_symbol
        return result.contract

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
        for fname in ("open", "high", "low", "close", "wap"):
            value = record.get(fname)
            if value is None:
                continue
            normalised = ctx.apply(value)
            if normalised is not None:
                record[fname] = normalised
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
        except Exception as exc:
            self._mark_persistence_degraded(
                exc,
                "Failed to enqueue bar payload for persistence on %s",
                handle.config.subscription_id,
            )
            return
        self._mark_persistence_recovered()

    def _redis_cache_ttl(self, timeframe: str | None = None) -> int | None:
        ttl = getattr(self.settings, "redis_cache_ttl_seconds", None)
        try:
            ttl_value = int(ttl) if ttl is not None else 0
        except Exception:
            ttl_value = 0
        ttl_value = max(ttl_value, 7 * 24 * 60 * 60)
        if timeframe:
            interval_seconds = max(_timeframe_interval(timeframe).total_seconds(), 1.0)
            ttl_value = max(ttl_value, int(interval_seconds * 3))
            ttl_value = min(ttl_value, 30 * 24 * 60 * 60)
        return ttl_value

    def _redis_bar_key(self, config: MarketDataSubscription, timeframe: str) -> str:
        prefix = (self.settings.redis_channel_prefix or "").strip(": ")
        timeframe_token = (timeframe or "").replace(" ", "").lower()
        symbol_token = (config.symbol or config.subscription_id or "").strip()
        base = ":".join(
            token for token in ("market", "bars", symbol_token, timeframe_token) if token
        )
        return f"{prefix}:{base}" if prefix else base

    def _redis_dom_key(self, config: MarketDataSubscription) -> str:
        prefix = (self.settings.redis_channel_prefix or "").strip(": ")
        symbol_token = (config.symbol or config.subscription_id or "").strip()
        base = ":".join(token for token in ("market", "dom", symbol_token) if token)
        return f"{prefix}:{base}" if prefix else base

    def _redis_dom_metrics_key(self, config: MarketDataSubscription) -> str:
        prefix = (self.settings.redis_channel_prefix or "").strip(": ")
        symbol_token = (config.symbol or config.subscription_id or "").strip()
        base = ":".join(
            token for token in ("market", "dom_metrics", symbol_token) if token
        )
        return f"{prefix}:{base}" if prefix else base

    def _resolve_redis_bar_limit(self, config: MarketDataSubscription) -> int | None:
        base_limit = self._resolve_bar_history_limit(config)
        multiplier = float(getattr(self.settings, "redis_bar_cache_multiplier", 1.0) or 1.0)
        redis_limit: int | None = None
        if base_limit:
            redis_limit = max(1, int(math.ceil(base_limit * max(multiplier, 1.0))))
        explicit_limit = getattr(self.settings, "redis_bar_cache_max_records", None)
        if explicit_limit:
            try:
                explicit_value = int(explicit_limit)
            except Exception:
                explicit_value = None
            if explicit_value is not None and explicit_value > 0:
                redis_limit = (
                    explicit_value if redis_limit is None else min(redis_limit, explicit_value)
                )
        fallback_cap = getattr(self.settings, "redis_bar_cache_cap", None)
        if fallback_cap:
            try:
                cap_value = int(fallback_cap)
            except Exception:
                cap_value = None
            if cap_value is not None and cap_value > 0:
                redis_limit = cap_value if redis_limit is None else min(redis_limit, cap_value)
        return redis_limit

    async def _maybe_apply_redis_ttl(self, client: Any, key: str, ttl: int | None) -> None:
        if ttl is None:
            return
        try:
            await client.expire(key, ttl)
        except Exception:
            LOGGER.debug(
                "Failed to apply TTL to Redis key %s", key,
                exc_info=LOGGER.isEnabledFor(logging.DEBUG),
            )

    async def _get_redis_client(self) -> Any | None:
        if self._redis_manager is None:
            return None
        try:
            return await self._redis_manager.get_client()
        except Exception:
            LOGGER.exception("Failed to acquire Redis client for market data caching")
            return None

    async def _redis_bar_source_matches(self, client: Any, key: str) -> bool:
        if not hasattr(client, "hget"):
            return True
        source = await self._broker_cache_source()
        if source is None:
            return True
        try:
            cached = await client.hget("market:cache:bar_sources", key)
        except Exception:
            return False
        if isinstance(cached, bytes):
            cached = cached.decode()
        return str(cached or "") == source

    async def _mark_redis_bar_source(self, client: Any, key: str) -> None:
        if not hasattr(client, "hset"):
            return
        source = await self._broker_cache_source()
        if source is None:
            return
        await client.hset("market:cache:bar_sources", key, source)

    async def _load_redis_bars(
        self,
        handle: _SubscriptionHandle,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        client = await self._get_redis_client()
        if client is None:
            return []
        key = self._redis_bar_key(handle.config, timeframe)
        if not await self._redis_bar_source_matches(client, key):
            return []
        limit = self._resolve_redis_bar_limit(handle.config)
        duration = end - start
        interval = _timeframe_interval(timeframe)
        interval_seconds = max(interval.total_seconds(), 1.0)
        duration_seconds = max(duration.total_seconds(), 0.0)
        bars_needed = max(1, math.ceil(duration_seconds / interval_seconds) + 2)
        slice_length = bars_needed
        if limit is not None:
            slice_length = min(slice_length, limit)
        range_start = -slice_length
        try:
            payloads = await client.lrange(key, range_start, -1)
        except Exception:
            LOGGER.exception("Failed to read cached bars from Redis for %s", key)
            return []

        cached: list[dict[str, Any]] = []
        for payload in reversed(payloads):
            try:
                decoded = deserialize_message(payload)
            except Exception:
                LOGGER.debug(
                    "Failed to decode Redis bar payload for %s", key,
                    exc_info=LOGGER.isEnabledFor(logging.DEBUG),
                )
                continue
            if not isinstance(decoded, Mapping):
                continue
            timestamp = decoded.get("timestamp")
            if not timestamp:
                continue
            try:
                parsed_ts = _parse_iso_timestamp(timestamp)
            except Exception:
                continue
            if parsed_ts > end:
                continue
            if parsed_ts < start:
                break
            cached.append({**decoded})

        cached.sort(key=lambda item: item.get("timestamp", ""))
        return cached

    async def _write_bars_to_redis(
        self,
        handle: _SubscriptionHandle,
        bars: list[Mapping[str, Any]],
        timeframe: str,
    ) -> None:
        if not bars:
            return
        client = await self._get_redis_client()
        if client is None:
            return

        key = self._redis_bar_key(handle.config, timeframe)
        limit = self._resolve_redis_bar_limit(handle.config)
        ttl = self._redis_cache_ttl(timeframe)
        payloads = [serialize_message(bar) for bar in bars]
        pipe = client.pipeline()
        pipe.delete(key)
        pipe.rpush(key, *payloads)
        if limit is not None:
            pipe.ltrim(key, -limit, -1)
        if ttl is not None:
            pipe.expire(key, ttl)
        try:
            await pipe.execute()
            await self._mark_redis_bar_source(client, key)
        except Exception:
            LOGGER.debug(
                "Failed to write cached bars to Redis for %s", key,
                exc_info=LOGGER.isEnabledFor(logging.DEBUG),
            )

    async def _append_bars_to_redis(
        self,
        handle: _SubscriptionHandle,
        bars: Iterable[Mapping[str, Any]],
        *,
        timeframe: str,
    ) -> None:
        client = await self._get_redis_client()
        bars_list = list(bars)
        if client is None or not bars_list:
            return

        key = self._redis_bar_key(handle.config, timeframe)
        limit = self._resolve_redis_bar_limit(handle.config)
        ttl = self._redis_cache_ttl(timeframe)
        source_matches = await self._redis_bar_source_matches(client, key)

        if not source_matches:
            payloads = [serialize_message(record) for record in bars_list]
            pipe = client.pipeline()
            pipe.delete(key)
            pipe.rpush(key, *payloads)
            if limit is not None:
                pipe.ltrim(key, -limit, -1)
            if ttl is not None:
                pipe.expire(key, ttl)
            try:
                await pipe.execute()
                await self._mark_redis_bar_source(client, key)
            except Exception:
                LOGGER.debug(
                    "Failed to replace Redis bars after adapter change for %s",
                    key,
                    exc_info=LOGGER.isEnabledFor(logging.DEBUG),
                )
            return

        last_payload: Any | None = None
        try:
            last_payload = await client.lindex(key, -1)
        except Exception:
            LOGGER.debug(
                "Failed to read last Redis bar for %s", key,
                exc_info=LOGGER.isEnabledFor(logging.DEBUG),
            )

        payloads_to_append: list[str] = []
        last_timestamp: str | None = None
        if last_payload is not None:
            try:
                decoded_last = deserialize_message(last_payload)
                if isinstance(decoded_last, Mapping):
                    last_timestamp = decoded_last.get("timestamp")
            except Exception:
                last_timestamp = None

        for record in bars_list:
            payload = serialize_message(record)
            timestamp = record.get("timestamp")
            if timestamp is not None and timestamp == last_timestamp:
                try:
                    await client.lset(key, -1, payload)
                    last_payload = payload
                    continue
                except Exception:
                    LOGGER.debug(
                        "Failed to update latest Redis bar for %s", key,
                        exc_info=LOGGER.isEnabledFor(logging.DEBUG),
                    )
            payloads_to_append.append(payload)
            last_timestamp = timestamp if timestamp is not None else last_timestamp

        if payloads_to_append:
            pipe = client.pipeline()
            pipe.rpush(key, *payloads_to_append)
            if limit is not None:
                pipe.ltrim(key, -limit, -1)
            if ttl is not None:
                pipe.expire(key, ttl)
            try:
                await pipe.execute()
            except Exception:
                LOGGER.debug(
                    "Failed to append bars to Redis for %s", key,
                    exc_info=LOGGER.isEnabledFor(logging.DEBUG),
                )
        elif limit is not None or ttl is not None:
            pipe = client.pipeline()
            if limit is not None:
                pipe.ltrim(key, -limit, -1)
            if ttl is not None:
                pipe.expire(key, ttl)
            try:
                await pipe.execute()
            except Exception:
                LOGGER.debug(
                    "Failed to trim/expire Redis bars list for %s", key,
                    exc_info=LOGGER.isEnabledFor(logging.DEBUG),
                )

    async def _append_dom_snapshot_to_redis(
        self, handle: _SubscriptionHandle, snapshot: Mapping[str, Any]
    ) -> None:
        window = int(getattr(self.settings, "redis_dom_snapshot_window", 0) or 0)
        if window <= 0:
            return
        client = await self._get_redis_client()
        if client is None:
            return
        key = self._redis_dom_key(handle.config)
        ttl = int(getattr(self.settings, "redis_dom_cache_ttl_seconds", 120) or 120)
        payload = serialize_message(snapshot)
        pipe = client.pipeline()
        pipe.rpush(key, payload)
        pipe.ltrim(key, -window, -1)
        if ttl is not None:
            pipe.expire(key, ttl)
        try:
            await pipe.execute()
        except Exception:
            LOGGER.debug(
                "Failed to append DOM snapshot to Redis for %s", key,
                exc_info=LOGGER.isEnabledFor(logging.DEBUG),
            )

    async def _append_dom_metrics_to_redis(
        self, handle: _SubscriptionHandle, metrics: Mapping[str, Any]
    ) -> None:
        window = int(getattr(self.settings, "redis_dom_metrics_window", 100) or 0)
        if window <= 0:
            return
        client = await self._get_redis_client()
        if client is None:
            return
        key = self._redis_dom_metrics_key(handle.config)
        ttl = int(
            getattr(self.settings, "redis_dom_metrics_cache_ttl_seconds", 3600) or 3600
        )
        payload = serialize_message(metrics)
        pipe = client.pipeline()
        pipe.rpush(key, payload)
        pipe.ltrim(key, -window, -1)
        if ttl is not None:
            pipe.expire(key, ttl)
        try:
            await pipe.execute()
        except Exception:
            LOGGER.debug(
                "Failed to append DOM metrics to Redis for %s", key,
                exc_info=LOGGER.isEnabledFor(logging.DEBUG),
            )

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
        except Exception as exc:
            self._mark_persistence_degraded(
                exc,
                "Failed to enqueue DOM snapshot for persistence on %s",
                handle.config.subscription_id,
            )
            return
        self._mark_persistence_recovered()

    async def _persist_dom_metrics(
        self, handle: _SubscriptionHandle, metrics: Mapping[str, Any]
    ) -> None:
        if self._persistence is None:
            return
        await self._ensure_persistence_started()
        try:
            await self._persistence.enqueue_dom_metrics(handle.config, metrics)
        except Exception as exc:
            self._mark_persistence_degraded(
                exc,
                "Failed to enqueue DOM metrics for persistence on %s",
                handle.config.subscription_id,
            )
            return
        self._mark_persistence_recovered()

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

    @property
    def persistence_degraded(self) -> bool:
        return self._persistence_degraded

    def _mark_persistence_degraded(
        self, exc: Exception, message: str, subscription_id: str
    ) -> None:
        if not self._persistence_degraded:
            LOGGER.exception(message, subscription_id)
            self._persistence_degraded = True
        else:
            LOGGER.debug(
                "Persistence still degraded for %s: %s", subscription_id, exc
            )

    def _mark_persistence_recovered(self) -> None:
        if self._persistence_degraded:
            LOGGER.info("Market data persistence recovered")
            self._persistence_degraded = False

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

    def _indicator_channel(self, symbol: str) -> str:
        base = self.settings.channel_name("market.indicators").rstrip("-")
        return f"{base}-{str(symbol).strip().upper()}"

    def get_builtin_indicator_snapshot(
        self,
        symbol: str,
        timeframe: str,
    ) -> Mapping[str, Any]:
        """Return the latest backend-calculated built-in indicator series."""

        return self._builtin_indicators.snapshot(symbol, timeframe)

    async def _ensure_dom_processor_restored(
        self,
        handle: _SubscriptionHandle,
        payload: Mapping[str, Any],
    ) -> None:
        subscription_id = handle.config.subscription_id
        if subscription_id in self._dom_processors:
            return
        processor = DOMAnalyticsProcessor()
        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        self._builtin_indicators.snapshot(handle.config.symbol, timeframe)
        client = await self._get_redis_client()
        if client is not None:
            try:
                current_session = cme_session_id(payload.get("timestamp"))
                cached_items = await client.lrange(
                    self._redis_dom_metrics_key(handle.config),
                    0,
                    -1,
                )
                restored: list[Mapping[str, Any]] = []
                for cached in cached_items:
                    decoded = deserialize_message(cached)
                    if (
                        isinstance(decoded, Mapping)
                        and current_session is not None
                        and decoded.get("session_id") == current_session
                        and decoded.get("cvd") is not None
                    ):
                        restored.append(decoded)
                if restored:
                    latest = restored[-1]
                    processor.restore_cvd(
                        value=float(latest["cvd"]),
                        session_id=current_session,
                    )
                    for item in restored:
                        self._builtin_indicators.update_cvd(
                            handle.config.symbol,
                            item.get("timestamp"),
                            item.get("cvd"),
                        )
            except Exception:
                LOGGER.debug(
                    "Failed to restore DOM CVD state for %s",
                    subscription_id,
                    exc_info=LOGGER.isEnabledFor(logging.DEBUG),
                )
        self._dom_processors[subscription_id] = processor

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

    async def _mark_stream_push(self, subscription_id: str, stream: str, *, delivery_kind='PUSH') -> None:
        self._subscription_payload_events.notify(subscription_id)
        changed, self._payload_changed = self._payload_changed, asyncio.Event()
        changed.set()
        if delivery_kind != 'PUSH':
            return
        async with self._subscriptions_lock:
            owners = self._subscription_owners.get(subscription_id)
            if not owners:
                return
            timestamp = datetime.now(UTC)
            stream_marks = self._stream_push_marks.setdefault(subscription_id, {})
            stream_marks[stream] = timestamp
            if stream == 'latest_price' and subscription_id in self._latest_price:
                self._native_latest_price[subscription_id] = dict(self._latest_price[subscription_id])
            attempts = self._stream_resubscribe_attempts.get(subscription_id)
            if attempts and stream in attempts:
                attempts.pop(stream, None)
                if not attempts:
                    self._stream_resubscribe_attempts.pop(subscription_id, None)
            for state in owners.values():
                state.record_activity(stream, timestamp=timestamp)
        self._deadlines.notify()
        self._clear_competing_live_session(
            subscription_id=subscription_id,
            stream=stream,
        )
        # Native activity clears only this subscription/stream's recovery
        # counters above. A healthy stream does not undo an accepted restart:
        # retain its durable timestamps and confirmation for cross-process
        # cooldowns, even when the originally stale stream has recovered.

    def _clear_competing_live_session(
        self,
        *,
        subscription_id: str | None = None,
        stream: str | None = None,
    ) -> None:
        if subscription_id is not None and stream is not None:
            self._ib_competing_sessions.pop((subscription_id, stream), None)
        elif subscription_id is None and stream is None:
            self._ib_competing_sessions.clear()
        self._prune_competing_live_sessions()

    def _prune_competing_live_sessions(self) -> None:
        now = datetime.now(UTC)
        interval_seconds = max(
            30.0,
            float(
                getattr(self.settings, "ib_healthcheck_interval_seconds", 60.0) or 60.0
            ),
        )
        active_window_seconds = max(interval_seconds * 2.0, 120.0)
        stale_keys = [
            key
            for key, state in self._ib_competing_sessions.items()
            if max(0.0, (now - state.last_seen_at).total_seconds()) > active_window_seconds
        ]
        for key in stale_keys:
            self._ib_competing_sessions.pop(key, None)

    def _active_competing_live_sessions(self) -> list[_CompetingLiveSessionState]:
        self._prune_competing_live_sessions()
        return list(self._ib_competing_sessions.values())

    def _competing_live_session_snapshot(self) -> dict[str, Any] | None:
        active_sessions = self._active_competing_live_sessions()
        if not active_sessions:
            return None
        session = max(
            active_sessions,
            key=lambda candidate: (
                candidate.error_count,
                candidate.last_seen_at.timestamp(),
            ),
        )
        age_seconds = max(0.0, (datetime.now(UTC) - session.last_seen_at).total_seconds())
        return {
            "active": True,
            "subscription_id": session.subscription_id,
            "first_seen_at": session.first_seen_at,
            "last_seen_at": session.last_seen_at,
            "active_seconds": max(
                0.0, (datetime.now(UTC) - session.first_seen_at).total_seconds()
            ),
            "age_seconds": age_seconds,
            "error_count": session.error_count,
            "last_error": session.last_error,
            "symbol": session.symbol,
            "stream": session.stream,
            "active_session_count": len(active_sessions),
        }

    async def _record_competing_live_session(
        self,
        *,
        subscription_id: str,
        symbol: str,
        stream: str,
        error_text: str,
    ) -> None:
        now = datetime.now(UTC)
        session_key = (subscription_id, stream)
        session = self._ib_competing_sessions.get(session_key)
        if session is None:
            session = _CompetingLiveSessionState(
                subscription_id=subscription_id,
                symbol=symbol,
                stream=stream,
                first_seen_at=now,
                last_seen_at=now,
            )
            self._ib_competing_sessions[session_key] = session
        session.last_seen_at = now
        session.error_count += 1
        session.last_error = error_text
        session.symbol = symbol
        LOGGER.warning(
            "ib.market_data_session.competing_live_session",
            extra={
                "event": "ib.market_data_session.competing_live_session",
                "subscription_id": subscription_id,
                "symbol": symbol,
                "stream": stream,
                "error_count": session.error_count,
                "last_error": error_text,
            },
        )
        await self._notify_competing_live_session(
            subscription_id=subscription_id,
            symbol=symbol,
            stream=stream,
            error_text=error_text,
            error_count=session.error_count,
        )

    async def _notify_competing_live_session(
        self,
        *,
        subscription_id: str,
        symbol: str,
        stream: str,
        error_text: str,
        error_count: int,
    ) -> None:
        await self._emit_system_notification(
            title="IB Market Data Session Conflict",
            message=(
                "IB rejected live market data because another live market data "
                f"session is active; symbol={symbol}, stream={stream}"
            ),
            level="warning",
            metadata={
                "service": "market_data",
                "action": "operator_attention_required",
                "reason": "ib_competing_live_session",
                "subscription_id": subscription_id,
                "symbol": symbol,
                "stream": stream,
                "error_count": error_count,
                "error": error_text,
            },
            dedupe_key=f"ib_competing_live_session:{subscription_id}:{stream}",
        )

    def _read_recovery_attempt_state(self) -> _RecoveryAttemptState:
        path = self._recovery_state_path
        if not path.exists():
            return _RecoveryAttemptState()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return _RecoveryAttemptState()
        if not isinstance(payload, Mapping):
            return _RecoveryAttemptState()
        last_requested_at = _parse_iso_timestamp(
            payload.get("last_service_restart_requested_at")
        )
        reason = payload.get("last_service_restart_reason")
        pending_escalation = bool(payload.get("service_restart_pending_escalation"))
        restart_confirmed = bool(payload.get("service_restart_confirmed"))
        last_ib_requested_at = _parse_iso_timestamp(
            payload.get("last_ib_restart_requested_at")
        )
        last_ib_reason = payload.get("last_ib_restart_reason")
        last_broker_runner_requested_at = _parse_iso_timestamp(
            payload.get("last_broker_runner_restart_requested_at")
        )
        last_broker_runner_reason = payload.get(
            "last_broker_runner_restart_reason"
        )
        return _RecoveryAttemptState(
            last_service_restart_requested_at=last_requested_at,
            last_service_restart_reason=str(reason) if reason else None,
            service_restart_pending_escalation=pending_escalation,
            service_restart_confirmed=restart_confirmed,
            last_ib_restart_requested_at=last_ib_requested_at,
            last_ib_restart_reason=str(last_ib_reason) if last_ib_reason else None,
            last_broker_runner_restart_requested_at=(
                last_broker_runner_requested_at
            ),
            last_broker_runner_restart_reason=(
                str(last_broker_runner_reason)
                if last_broker_runner_reason
                else None
            ),
        )

    def _write_recovery_attempt_state(self, state: _RecoveryAttemptState) -> None:
        path = self._recovery_state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = _recovery_attempt_state_to_dict(state)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    async def _load_recent_service_restart_attempt(self) -> _RecoveryAttemptState:
        async with self._recovery_state_lock:
            return self._read_recovery_attempt_state()

    async def _record_service_restart_attempt(self, *, reason: str) -> None:
        async with self._recovery_state_lock:
            existing = self._read_recovery_attempt_state()
            self._write_recovery_attempt_state(
                _RecoveryAttemptState(
                    last_service_restart_requested_at=datetime.now(UTC),
                    last_service_restart_reason=reason,
                    service_restart_pending_escalation=bool(
                        _restart_reason_family(reason)
                    ),
                    service_restart_confirmed=True,
                    last_ib_restart_requested_at=existing.last_ib_restart_requested_at,
                    last_ib_restart_reason=existing.last_ib_restart_reason,
                    last_broker_runner_restart_requested_at=(
                        existing.last_broker_runner_restart_requested_at
                    ),
                    last_broker_runner_restart_reason=(
                        existing.last_broker_runner_restart_reason
                    ),
                )
            )

    async def _clear_service_restart_pending_escalation(self) -> None:
        async with self._recovery_state_lock:
            state = self._read_recovery_attempt_state()
            if (
                state.last_service_restart_requested_at is None
                and state.last_ib_restart_requested_at is None
                and state.last_broker_runner_restart_requested_at is None
            ):
                with suppress(FileNotFoundError):
                    self._recovery_state_path.unlink()
                return
            state.service_restart_pending_escalation = False
            self._write_recovery_attempt_state(state)

    async def _record_broker_runner_restart_attempt(self, *, reason: str) -> None:
        async with self._recovery_state_lock:
            state = self._read_recovery_attempt_state()
            state.last_broker_runner_restart_requested_at = datetime.now(UTC)
            state.last_broker_runner_restart_reason = reason
            self._write_recovery_attempt_state(state)

    async def _record_ib_restart_attempt(self, *, reason: str) -> None:
        async with self._recovery_state_lock:
            state = self._read_recovery_attempt_state()
            state.last_ib_restart_requested_at = datetime.now(UTC)
            state.last_ib_restart_reason = reason
            state.service_restart_pending_escalation = False
            self._write_recovery_attempt_state(state)

    async def _has_recent_service_restart_attempt(self) -> bool:
        state = await self._load_recent_service_restart_attempt()
        if not state.service_restart_confirmed:
            return False
        if state.service_restart_pending_escalation and _restart_reason_family(
            state.last_service_restart_reason
        ):
            return True
        last_requested_at = state.last_service_restart_requested_at
        if last_requested_at is None:
            return False
        cooldown_seconds = max(
            60.0,
            float(
                getattr(
                    self.settings,
                    "service_self_restart_cooldown_seconds",
                    300.0,
                )
                or 300.0
            ),
        )
        return max(0.0, (datetime.now(UTC) - last_requested_at).total_seconds()) <= cooldown_seconds

    def _live_request_key(
        self,
        *,
        stream: str,
        symbol: str,
        timeframe: str | None = None,
    ) -> _LiveRequestKey:
        symbol_key = symbol.strip().upper()
        timeframe_key = (
            _coerce_supported_bar_timeframe(timeframe) if isinstance(timeframe, str) else None
        )
        return _LiveRequestKey(stream=stream.strip().lower(), symbol=symbol_key, timeframe=timeframe_key)

    def _live_request_lock(
        self,
        *,
        stream: str,
        symbol: str,
        timeframe: str | None = None,
    ) -> asyncio.Lock:
        key = self._live_request_key(stream=stream, symbol=symbol, timeframe=timeframe)
        lock = self._live_request_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._live_request_locks[key] = lock
        return lock

    def _live_request_claim(
        self,
        *,
        stream: str,
        symbol: str,
        timeframe: str | None = None,
    ) -> tuple[_LiveRequestKey, _LiveRequestClaim]:
        key = self._live_request_key(stream=stream, symbol=symbol, timeframe=timeframe)
        claim = self._live_request_claims.get(key)
        if claim is None:
            claim = _LiveRequestClaim(condition=asyncio.Condition())
            self._live_request_claims[key] = claim
        return key, claim

    def _has_live_request_claim(
        self,
        *,
        stream: str,
        symbol: str,
        timeframe: str | None = None,
    ) -> bool:
        _key, claim = self._live_request_claim(
            stream=stream,
            symbol=symbol,
            timeframe=timeframe,
        )
        return claim.active_count > 0

    @asynccontextmanager
    async def _claim_live_request(
        self,
        *,
        stream: str,
        symbol: str,
        timeframe: str | None = None,
    ) -> Any:
        lock = self._live_request_lock(
            stream=stream,
            symbol=symbol,
            timeframe=timeframe,
        )
        key: _LiveRequestKey | None = None
        claim: _LiveRequestClaim | None = None
        while True:
            async with lock:
                key, claim = self._live_request_claim(
                    stream=stream,
                    symbol=symbol,
                    timeframe=timeframe,
                )
                if claim.active_count <= 0:
                    claim.active_count = 1
                    break
            assert claim is not None
            async with claim.condition:
                if claim.active_count > 0:
                    await claim.condition.wait()
        try:
            yield
        finally:
            assert key is not None
            assert claim is not None
            async with claim.condition:
                claim.active_count = max(0, claim.active_count - 1)
                claim.condition.notify_all()
                if claim.active_count <= 0:
                    current = self._live_request_claims.get(key)
                    if current is claim:
                        self._live_request_claims.pop(key, None)

    async def _wait_for_live_payload(
        self,
        *,
        subscription_id: str,
        payload_kind: str,
        timeout_seconds: float = 1.5,
    ) -> Mapping[str, Any] | None:
        deadline = monotonic() + max(timeout_seconds, 0.0)
        while True:
            changed = self._payload_changed
            async with self._state_lock:
                if payload_kind == "ticker":
                    payload = self._latest_ticker.get(subscription_id)
                elif payload_kind == "dom":
                    payload = self._latest_dom.get(subscription_id)
                elif payload_kind == "bars":
                    payload = self._latest_bar.get(subscription_id)
                elif payload_kind == "latest_price":
                    payload = self._latest_price.get(subscription_id)
                else:
                    payload = None
                if payload is not None:
                    return dict(payload)
            remaining = deadline-monotonic()
            if remaining <= 0:
                return None
            try:
                await asyncio.wait_for(changed.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return None

    def _live_market_data_paused(
        self,
        *,
        symbol: str | None,
        exchange: str | None,
        sec_type: str | None,
        extended_hours: bool = False,
    ) -> tuple[bool, float]:
        now = datetime.now(UTC)
        equity_eth = equity_eth_profile(exchange) if sec_type == "STK" else EQUITY_LEGACY_ETH
        if is_market_open(
            now, symbol=symbol, exchange=exchange, sec_type=sec_type,
            extended_hours=extended_hours, equity_eth=equity_eth,
        ):
            return False, 0.0
        next_open = next_market_open(
            now, symbol=symbol, exchange=exchange, sec_type=sec_type,
            extended_hours=extended_hours, equity_eth=equity_eth,
        )
        pause_seconds = max(5.0, (next_open - now).total_seconds())
        return True, pause_seconds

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

    def _ensure_stream_watchdog(self) -> None:
        if self._closing:
            return
        self._deadlines.notify()
        task = self._stream_watchdog_task
        if task is None or task.done():
            self._stream_watchdog_task = asyncio.create_task(
                self._stream_activity_watchdog(), name="md-stream-watchdog"
            )

    def _ensure_ib_health_monitor(self) -> None:
        if self._closing:
            return
        self._broker_health_changed.set()
        task = self._ib_health_task
        if task is None or task.done():
            self._ib_health_task = asyncio.create_task(
                self._ib_health_monitor_loop(), name="ib-health-monitor"
            )

    async def _stream_activity_watchdog(self) -> None:
        await self._deadlines.run()

    def _watchdog_sleep_interval(self, default_interval: float) -> float:
        return max(default_interval, 1.0)

    def _has_active_latest_price_streams(self) -> bool:
        for owners in self._subscription_owners.values():
            if any(bool(getattr(state, "latest_price", 0)) for state in owners.values()):
                return True
        return False

    async def _publish_latest_price_heartbeats(self) -> None:
        """Keep subscribers informed while a live stream is healthy but unchanged."""

        now = datetime.now(UTC)
        heartbeat_interval = 5.0
        pending: list[tuple[_SubscriptionHandle, dict[str, Any]]] = []
        async with self._subscriptions_lock:
            for subscription_id, handle in self._subscriptions.items():
                if not bool(getattr(handle.config, "enable_latest_price", False)):
                    continue
                task = handle.ticker_task
                if task is None or task.done():
                    continue
                last_push = self._stream_push_marks.get(subscription_id, {}).get("latest_price")
                if last_push is not None and (now - last_push).total_seconds() < heartbeat_interval:
                    continue
                cached = self._latest_price.get(subscription_id)
                if not isinstance(cached, Mapping):
                    continue
                payload = dict(cached)
                # A heartbeat proves that the stream task is alive, not that the
                # cached quote was observed again. Advancing ``observed_at``
                # here makes downstream freshness checks treat an unchanged,
                # potentially stale price as live forever.
                payload["heartbeat_at"] = now.isoformat()
                payload["heartbeat"] = True
                pending.append((handle, payload))

        for handle, payload in pending:
            async with self._state_lock:
                self._latest_price[handle.config.subscription_id] = dict(payload)
            await self._publish(
                handle.config.latest_price_channel_name(self.settings),
                payload,
            )
            await self._mark_stream_push(
                handle.config.subscription_id,
                "latest_price",
                delivery_kind='CACHED',
            )

    async def _cleanup_expired_websocket_owners(self) -> None:
        ttl = getattr(self.settings, "websocket_owner_ttl_seconds", 90.0) or 0.0
        try:
            ttl_value = float(ttl)
        except Exception:
            ttl_value = 0.0
        if ttl_value <= 0.0:
            return
        cutoff = datetime.now(UTC) - timedelta(seconds=ttl_value)
        handles_to_stop: list[tuple[str, _SubscriptionHandle]] = []
        handles_to_disable: list[tuple[_SubscriptionHandle, tuple[str, ...]]] = []
        expired_count = 0

        async with self._subscriptions_lock:
            for subscription_id, owners in list(self._subscription_owners.items()):
                handle = self._subscriptions.get(subscription_id)
                if handle is None:
                    continue
                expired_owners: list[str] = []
                for owner_id, state in list(owners.items()):
                    if not owner_id.startswith("ws:"):
                        continue
                    removed = state.remove_expired_references(
                        owner_id=owner_id,
                        cutoff=cutoff,
                    )
                    if not removed:
                        continue
                    expired_count += len(removed)
                    if state.is_empty:
                        owners.pop(owner_id, None)
                    expired_owners.append(owner_id)

                if not expired_owners:
                    continue

                if not owners:
                    self._subscriptions.pop(subscription_id, None)
                    self._subscription_owners.pop(subscription_id, None)
                    self._dom_processors.pop(subscription_id, None)
                    handle.config.enable_dom = False
                    handle.config.enable_ticker = False
                    handle.config.enable_latest_price = False
                    handle.config.enable_bars = False
                    handle.config.metadata = None
                    self._passive_configs[subscription_id] = _PassiveSubscriptionRecord(
                        config=handle.config,
                        owners={},
                    )
                    self._passive_marks[subscription_id] = datetime.now(UTC)
                    handles_to_stop.append(
                        (
                            f"websocket_owner_ttl:{','.join(sorted(expired_owners))}",
                            handle,
                        )
                    )
                    continue

                (
                    dom_required,
                    ticker_required,
                    latest_price_required,
                    bars_required,
                ) = _aggregate_feature_flags(owners)
                disable_streams: list[str] = []
                if not bars_required and handle.config.enable_bars:
                    disable_streams.append("bars")
                if not dom_required and handle.config.enable_dom:
                    disable_streams.append("dom")
                if (
                    not ticker_required
                    and not latest_price_required
                    and handle.config.enable_ticker
                ):
                    disable_streams.append("ticker")
                handle.config.enable_dom = dom_required
                handle.config.enable_ticker = ticker_required
                handle.config.enable_latest_price = latest_price_required
                handle.config.enable_bars = bars_required
                handle.config.metadata = _aggregate_owner_metadata(handle, owners) or None
                self._subscription_owners[subscription_id] = owners
                if disable_streams:
                    handles_to_disable.append((handle, tuple(disable_streams)))

        for reason, handle in handles_to_stop:
            subscription_id = handle.config.subscription_id
            self._cancel_bootstrap_task(subscription_id)
            self._cancel_bar_close_confirmation_task(subscription_id)
            await handle.stop(reason=reason)
            self._clear_subscription_stream_tracking(subscription_id)
            async with self._state_lock:
                self._latest_dom.pop(subscription_id, None)
                self._latest_ticker.pop(subscription_id, None)
                self._latest_price.pop(subscription_id, None)
                self._latest_bar.pop(subscription_id, None)
                self._historical_bars.pop(subscription_id, None)
                self._bar_closed_publish_logged = {
                    key for key in self._bar_closed_publish_logged if key[0] != subscription_id
                }
                self._dom_processors.pop(subscription_id, None)

        for handle, streams in handles_to_disable:
            await self._stop_disabled_stream_tasks(handle, streams=streams)

        if expired_count:
            LOGGER.info(
                "market.subscription.websocket_owner_ttl_cleanup",
                extra={
                    "event": "market.subscription.websocket_owner_ttl_cleanup",
                    "expired_references": expired_count,
                },
            )

    async def _cleanup_passive_records(self) -> None:
        ttl = getattr(self.settings, "passive_config_ttl_seconds", 0.0) or 0.0
        try:
            ttl_value = float(ttl)
        except Exception:
            ttl_value = 0.0
        if ttl_value <= 0.0:
            return
        cutoff = datetime.now(UTC) - timedelta(seconds=ttl_value)
        stale: list[str] = []
        async with self._subscriptions_lock:
            for key, mark in list(self._passive_marks.items()):
                if mark < cutoff:
                    record = self._passive_configs.get(key)
                    owners = self._subscription_owners.get(key)
                    if record is None or not owners:
                        stale.append(key)
            for key in stale:
                self._passive_configs.pop(key, None)
                self._passive_marks.pop(key, None)
                self._subscription_owners.pop(key, None)
        if stale:
            for key in stale:
                self._clear_subscription_stream_tracking(key)
            async with self._state_lock:
                for key in stale:
                    self._cancel_bar_close_confirmation_task(key)
                    self._latest_dom.pop(key, None)
                    self._latest_ticker.pop(key, None)
                    self._latest_price.pop(key, None)
                    self._latest_bar.pop(key, None)
                    self._bar_closed_publish_logged = {
                        logged_key
                        for logged_key in self._bar_closed_publish_logged
                        if logged_key[0] != key
                    }
                    self._historical_bars.pop(key, None)
                    self._dom_processors.pop(key, None)

    async def _ib_health_monitor_loop(self) -> None:
        while not self._closing:
            await self._broker_health_changed.wait()
            self._broker_health_changed.clear()
            if self._closing:
                return
            try:
                await self._probe_ib_health()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception('Broker health awaits another actual connection or stream event')

    async def _check_stream_activity(self, *, timeout_seconds: float, allowed_streams=None) -> None:
        if not await self._watchdog_can_restart_streams():
            return
        async with self._subscriptions_lock:
            handles = list(self._subscriptions.values())
            owner_snapshot = {
                subscription_id: dict(owners)
                for subscription_id, owners in self._subscription_owners.items()
            }
            push_snapshot = {
                subscription_id: dict(streams)
                for subscription_id, streams in self._stream_push_marks.items()
            }
            latest_price_snapshot = {
                subscription_id: dict(payload)
                for subscription_id, payload in self._latest_price.items()
            }

        latest_price_restart_started = False
        for handle in handles:
            subscription_id = handle.config.subscription_id
            owners = owner_snapshot.get(subscription_id)
            if not owners:
                continue
            bootstrap_task = self._bootstrap_tasks.get(subscription_id)
            active_streams = self._monitored_streams_for_handle(handle, owners)
            for stream, enabled in active_streams.items():
                if not enabled or stream in getattr(handle, "blocked_streams", {}):
                    continue
                if allowed_streams is not None and (subscription_id,stream) not in allowed_streams:
                    continue
                paused, _ = self._live_market_data_paused(
                    symbol=getattr(handle.config, "symbol", None),
                    exchange=getattr(handle.config, "exchange", None),
                    sec_type=getattr(handle.config, "sec_type", None),
                    extended_hours=(stream in {"bars", "latest_price"} and not handle.config.resolved_bar_use_rth(self.settings)),
                )
                if paused:
                    continue
                if (stream == "bars" and bootstrap_task is not None and not bootstrap_task.done()
                        and handle.stream_started_at(stream) is None):
                    continue
                latest_price_payload = latest_price_snapshot.get(subscription_id)
                if latest_price_payload is not None and (latest_price_payload.get('delivery_kind') in {'READ','CACHED'} or latest_price_payload.get('heartbeat')):
                    latest_price_payload = self._native_latest_price.get(subscription_id)
                stream_timeout_seconds = self._stream_watchdog_timeout_seconds(
                    handle,
                    stream,
                    timeout_seconds,
                    latest_price_payload=latest_price_payload,
                )
                cutoff = datetime.now(UTC) - timedelta(seconds=stream_timeout_seconds)
                last_push = push_snapshot.get(subscription_id, {}).get(stream)
                stale = False
                staleness_seconds: float | None = None
                if last_push is None:
                    stream_started_at = handle.stream_started_at(stream)
                    if stream_started_at is not None:
                        staleness_seconds = max(0.0, monotonic() - stream_started_at)
                        stale = staleness_seconds > stream_timeout_seconds
                else:
                    staleness_seconds = max(
                        0.0, (datetime.now(UTC) - last_push).total_seconds()
                    )
                    stale = last_push < cutoff
                if stale and stream == "latest_price":
                    if self._stream_is_warming(
                        handle,
                        stream,
                        timeout_seconds=stream_timeout_seconds,
                    ):
                        continue
                    effective_staleness_seconds = _latest_price_effective_staleness_seconds(
                        latest_price_payload,
                        now=datetime.now(UTC),
                    )
                    if (
                        effective_staleness_seconds is not None
                        and effective_staleness_seconds <= stream_timeout_seconds
                    ):
                        staleness_seconds = effective_staleness_seconds
                        stale = False
                    elif effective_staleness_seconds is not None:
                        staleness_seconds = effective_staleness_seconds
                elif stream == "latest_price":
                    effective_staleness_seconds = _latest_price_effective_staleness_seconds(
                        latest_price_payload,
                        now=datetime.now(UTC),
                    )
                    if (
                        effective_staleness_seconds is not None
                        and effective_staleness_seconds > stream_timeout_seconds
                    ):
                        staleness_seconds = effective_staleness_seconds
                        stale = True
                if stale:
                    if stream == "latest_price":
                        if latest_price_restart_started or self._stream_restart_is_deferred(
                            handle,
                            stream,
                        ):
                            continue
                        latest_price_restart_started = True
                        now_for_details = datetime.now(UTC)
                        effective_staleness_seconds = _latest_price_effective_staleness_seconds(
                            latest_price_payload,
                            now=now_for_details,
                        )
                        latest_price_details = self._latest_price_staleness_reason(
                            handle=handle,
                            latest_price_payload=latest_price_payload,
                            staleness_seconds=effective_staleness_seconds
                            if effective_staleness_seconds is not None
                            else (
                                round(max(0.0, (now_for_details - last_push).total_seconds()), 3)
                                if last_push is not None
                                else None
                            ),
                            now=now_for_details,
                        )
                        should_alert = self._should_log_stream_event(
                            self._stream_stale_log_marks,
                            subscription_id,
                            stream,
                            min_interval_seconds=max(
                                5.0,
                                float(
                                    getattr(
                                        self.settings,
                                        "latest_price_max_delay_seconds",
                                        5.0,
                                    )
                                    or 5.0
                                ),
                            ),
                        )
                        if should_alert:
                            LOGGER.warning(
                                "market.latest_price.stale",
                                extra={
                                    "event": "market.latest_price.stale",
                                    "subscription_id": subscription_id,
                                    "symbol": handle.config.symbol,
                                    **latest_price_details,
                                },
                            )
                            await self._emit_system_notification(
                                title="最新行情延迟告警",
                                message=(
                                    f"{handle.config.symbol} 最新价格已延迟 "
                                    f"{latest_price_details.get('staleness_seconds')} 秒，"
                                    "Market Data 正在重新订阅。"
                                ),
                                level="warning",
                                metadata={
                                    "service": "market-data",
                                    "subscription_id": subscription_id,
                                    "symbol": handle.config.symbol,
                                    "stream": stream,
                                    **latest_price_details,
                                },
                                dedupe_key=f"market.latest_price.stale:{subscription_id}",
                            )
                        # A snapshot can temporarily refresh consumers, but it
                        # does not repair the stalled streaming transport.
                        await self._recover_stale_latest_price_from_snapshot(handle)
                        await self._restart_stream(handle, stream)
                        continue
                    escalated = await self._escalate_persistent_stale_stream(
                        handle,
                        stream,
                        staleness_seconds=staleness_seconds,
                    )
                    if escalated:
                        continue
                    # A missed bar warrants a forceful restart, but the
                    # one-second watchdog must still honor per-stream backoff.
                    # Otherwise it increments attempts every second while the
                    # service-level recovery is in its long cooldown.
                    if stream == "bars" and self._stream_restart_is_deferred(
                        handle,
                        stream,
                    ):
                        continue
                    force_restart = (
                        stream == "bars"
                        and staleness_seconds is not None
                        and staleness_seconds >= stream_timeout_seconds
                    )
                    await self._restart_stream(handle, stream, force=force_restart)

    async def _watchdog_can_restart_streams(self) -> bool:
        client = self._ib_client
        if client is None:
            return False
        try:
            snapshot = client.connection_state_snapshot()
        except Exception:
            return False
        return bool(snapshot.get("connected"))

    def _stream_watchdog_timeout_seconds(
        self,
        handle: _SubscriptionHandle,
        stream: str,
        default_timeout_seconds: float,
        *,
        latest_price_payload: Mapping[str, Any] | None = None,
    ) -> float:
        timeout_seconds = max(float(default_timeout_seconds), 1.0)
        if stream == "latest_price":
            latest_price_timeout = float(
                getattr(self.settings, "latest_price_max_delay_seconds", 1.0) or 1.0
            )
            # The executable risk price feed has an independent low-latency
            # SLO; the generic bars/DOM timeout must not weaken it.
            latest_price_timeout = max(1.0, latest_price_timeout)
            price_source = (
                _normalise_string(latest_price_payload.get("price_source"))
                if isinstance(latest_price_payload, Mapping)
                else None
            )
            latest_price_from_bars = price_source == "bar_close_5s"
            if price_source is None:
                config = getattr(handle, "config", None)
                latest_price_from_bars = bool(
                    getattr(config, "enable_latest_price", False)
                    and not getattr(config, "enable_ticker", False)
                )
            if latest_price_from_bars:
                # The fallback feed publishes one update per 5-second bar. A
                # timeout equal to that cadence fires before the next update
                # once normal scheduling/transport jitter is included. Require
                # two missed bar periods before declaring the stream stale.
                bar_interval_seconds = _timeframe_interval(
                    _LATEST_PRICE_BAR_TIMEFRAME
                ).total_seconds()
                return max(latest_price_timeout, bar_interval_seconds * 2.0)
            return latest_price_timeout
        if stream != "bars":
            return timeout_seconds
        try:
            timeframe = handle.config.resolved_bar_timeframe(self.settings)
            interval_seconds = _timeframe_interval(timeframe).total_seconds()
        except Exception:
            interval_seconds = 0.0
        if interval_seconds <= 0.0:
            return timeout_seconds
        grace_seconds = min(60.0, max(timeout_seconds, interval_seconds * 0.2))
        return max(timeout_seconds, interval_seconds + grace_seconds)

    @staticmethod
    def _stream_is_warming(
        handle: _SubscriptionHandle | Any,
        stream: str,
        *,
        timeout_seconds: float,
    ) -> bool:
        started_at = handle.stream_started_at(stream)
        if started_at is None:
            return False
        return max(0.0, monotonic() - started_at) <= max(1.0, timeout_seconds)

    def _latest_price_staleness_reason(
        self,
        *,
        handle: _SubscriptionHandle,
        latest_price_payload: Mapping[str, Any] | None,
        staleness_seconds: float | None,
        now: datetime,
    ) -> dict[str, Any]:
        reason = "stream_stalled"
        if self._competing_live_session_snapshot() is not None:
            reason = "ib_competing_live_session"
        else:
            started_at = handle.stream_started_at("latest_price")
            if started_at is None:
                started_at = handle.stream_started_at("ticker")
            if started_at is not None:
                active_seconds = max(0.0, monotonic() - started_at)
                if active_seconds <= max(
                    5.0,
                    float(getattr(self.settings, "latest_price_max_delay_seconds", 1.0) or 1.0)
                    * 3.0,
                ):
                    reason = "market_data_stream_warming"
            latency = _latest_price_latency_snapshot(latest_price_payload, now=now)
            source_lag_seconds = latency.get("source_lag_seconds")
            freshness_seconds = latency.get("freshness_seconds")
            if isinstance(source_lag_seconds, (int, float)) and source_lag_seconds > 1.0:
                reason = "upstream_or_network_lag"
            if (
                isinstance(source_lag_seconds, (int, float))
                and isinstance(freshness_seconds, (int, float))
                and freshness_seconds <= 1.0
                and source_lag_seconds > freshness_seconds
            ):
                reason = "upstream_or_network_lag"
        details = _latest_price_latency_snapshot(latest_price_payload, now=now)
        details["reason"] = reason
        details["staleness_seconds"] = (
            round(staleness_seconds, 3) if staleness_seconds is not None else None
        )
        return details

    async def _recover_stale_latest_price_from_snapshot(
        self,
        handle: _SubscriptionHandle,
    ) -> bool:
        """Publish a one-shot price when the live latest-price stream is stale."""

        config = handle.config
        now = datetime.now(UTC)
        retry_interval = max(
            5.0,
            float(getattr(self.settings, "latest_price_max_delay_seconds", 5.0) or 5.0),
        )
        last_attempt_at = self._latest_price_snapshot_fallback_marks.get(config.subscription_id)
        if last_attempt_at is not None:
            elapsed = max(0.0, (now - last_attempt_at).total_seconds())
            if elapsed < retry_interval:
                return False
        self._latest_price_snapshot_fallback_marks[config.subscription_id] = now
        try:
            payload = await self._fetch_latest_price_snapshot(
                config=config,
                is_active=True,
                symbol=config.symbol,
                sec_type=config.sec_type,
                exchange=config.exchange,
                currency=config.currency,
                local_symbol=config.local_symbol,
            )
        except Exception:
            LOGGER.warning(
                "Latest-price snapshot fallback failed for %s",
                config.subscription_id,
                exc_info=True,
                extra={
                    "event": "market.subscription.latest_price_snapshot_fallback_failed",
                    "subscription_id": config.subscription_id,
                    "symbol": config.symbol,
                },
            )
            return False

        price = payload.get("price") if isinstance(payload, Mapping) else None
        if (
            not isinstance(price, (int, float))
            or not math.isfinite(float(price))
            or float(price) <= 0.0
        ):
            return False

        latest_price_payload = dict(payload)
        latest_price_payload['delivery_kind'] = 'READ'
        await self._publish(
            config.latest_price_channel_name(self.settings),
            latest_price_payload,
        )
        await self._mark_stream_push(config.subscription_id, "latest_price", delivery_kind='READ')
        attempts = self._stream_resubscribe_attempts.get(config.subscription_id)
        if attempts is not None:
            attempts.pop("latest_price", None)
            if not attempts:
                self._stream_resubscribe_attempts.pop(config.subscription_id, None)
        LOGGER.info(
            "market.subscription.latest_price_snapshot_fallback_recovered",
            extra={
                "event": "market.subscription.latest_price_snapshot_fallback_recovered",
                "subscription_id": config.subscription_id,
                "symbol": config.symbol,
                "price": float(price),
            },
        )
        return True

    @staticmethod
    def _display_only_quote(handle: Any, owners: Mapping[str, Any]) -> bool:
        """Explicit browser quote displays waive the executable-price SLO.

        Mixed, native execution and unknown owners keep strict monitoring.
        This never changes the retained price, clocks or consumer validation.
        """
        if str(getattr(handle.config, 'sec_type', '') or '').upper() not in {'STK', 'CASH', 'FX', 'FUT', 'CMDTY'}:
            return False
        found = False
        for owner, state in owners.items():
            if not getattr(state, 'latest_price', 0):
                continue
            references = getattr(state, '_references', None)
            if not references:
                return False
            for reference in references:
                if not reference.enable_latest_price:
                    continue
                found = True
                if not owner.startswith('ws:') or reference.metadata.get('price_usage') != 'display':
                    return False
        return found

    def _monitored_streams_for_handle(self, handle: Any, owners: Mapping[str, Any]) -> dict[str, bool]:
        active = self._active_streams_for_handle(handle, owners)
        if self._display_only_quote(handle, owners):
            active['latest_price'] = False
        return active

    def _active_streams_for_handle(
        self,
        handle: _SubscriptionHandle | Any,
        owners: Mapping[str, Any],
    ) -> dict[str, bool]:
        active = {
            "bars": bool(getattr(handle.config, "enable_bars", False))
            and any(bool(getattr(state, "bars", 0)) for state in owners.values()),
            "dom": bool(getattr(handle.config, "enable_dom", False))
            and any(bool(getattr(state, "dom", 0)) for state in owners.values()),
            "ticker": bool(getattr(handle.config, "enable_ticker", False))
            and any(bool(getattr(state, "ticker", 0)) for state in owners.values()),
            "latest_price": bool(getattr(handle.config, "enable_latest_price", False))
            and any(bool(getattr(state, "latest_price", 0)) for state in owners.values()),
        }
        blocked = getattr(handle, 'blocked_streams', {})
        return {stream: enabled and stream not in blocked for stream, enabled in active.items()}

    async def _record_external_stream_restart_attempts(
        self,
        handle: _SubscriptionHandle,
        streams: Iterable[str],
        *,
        reason: str,
    ) -> bool:
        subscription_id = handle.config.subscription_id
        threshold = max(
            0, int(getattr(self.settings, "stream_watchdog_restart_threshold", 0) or 0)
        )
        normalized_streams = [
            str(stream or "").strip().lower()
            for stream in streams
            if str(stream or "").strip()
        ]
        if not normalized_streams:
            return False

        attempts = self._stream_resubscribe_attempts.setdefault(subscription_id, {})
        restart_counts = self._stream_restart_counts.setdefault(subscription_id, {})
        restart_marks = self._stream_restart_marks.setdefault(subscription_id, {})
        now = datetime.now(UTC)
        for stream in normalized_streams:
            attempt_number = attempts.get(stream, 0) + 1
            attempts[stream] = attempt_number
            restart_counts[stream] = restart_counts.get(stream, 0) + 1
            restart_marks[stream] = now
            LOGGER.info(
                "market.subscription.external_stream_resubscribe",
                extra={
                    "event": "market.subscription.external_stream_resubscribe",
                    "subscription_id": subscription_id,
                    "symbol": handle.config.symbol,
                    "stream": stream,
                    "attempt": attempt_number,
                    "reason": reason,
                },
            )
            if not threshold or attempt_number < threshold:
                continue
            competing_session = self._competing_live_session_snapshot()
            if competing_session is not None:
                LOGGER.warning(
                    "market.subscription.stream_restart_exhausted_competing_session",
                    extra={
                        "event": "market.subscription.stream_restart_exhausted_competing_session",
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "stream": stream,
                        "attempts": attempt_number,
                        "competing_symbol": competing_session.get("symbol"),
                        "source": reason,
                    },
                )
                await self._restart_ib_gateway(
                    reason="ib_market_data_recovery",
                    details={
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "stream": stream,
                        "attempts": attempt_number,
                        "source": reason,
                        "competing_symbol": competing_session.get("symbol"),
                        "competing_stream": competing_session.get("stream"),
                    },
                    reconnect_client=True,
                )
                return True
            details = {
                "subscription_id": subscription_id,
                "symbol": handle.config.symbol,
                "stream": stream,
                "attempts": attempt_number,
                "source": reason,
            }
            invoked = await self._request_service_restart(
                reason="stream_restart_exhausted",
                details=details,
            )
            if invoked:
                return True
            recent_service_restart = await self._has_recent_service_restart_attempt()
            if recent_service_restart:
                return not await self._probe_ib_health()
        return False

    @staticmethod
    async def _read_broker_connection(client: Any) -> Mapping[str, Any]:
        read = getattr(client, "read_connection_state", None)
        if callable(read):
            return await read()
        return client.connection_state_snapshot()

    async def _probe_ib_health(self) -> bool:
        try:
            client = await self._ensure_ib_client()
            if client is None:
                raise MarketDataServiceError("IB client unavailable")
            snapshot = await self._read_broker_connection(client)
            if snapshot.get("connected") is not True:
                raise MarketDataServiceError("IB client reports disconnected state")
            competing_session = self._competing_live_session_snapshot()
            if competing_session is not None:
                LOGGER.warning(
                    "ib.healthcheck.competing_live_session_observed",
                    extra={
                        "event": "ib.healthcheck.competing_live_session_observed",
                        "symbol": competing_session.get("symbol"),
                        "stream": competing_session.get("stream"),
                        "error_count": competing_session.get("error_count"),
                    },
                )
        except Exception as exc:
            await self._record_ib_health_failure(exc)
            return False

        self._ib_health_failures = 0
        return True

    async def _record_ib_health_failure(self, exc: Exception) -> None:
        self._ib_health_failures += 1
        LOGGER.warning(
            "ib.healthcheck.failure", extra={"event": "ib.healthcheck", "error": str(exc)}
        )
        threshold = max(1, int(self.settings.ib_healthcheck_failure_threshold))
        if self._ib_health_failures <= threshold:
            return
        await self._handle_ib_health_alert(exc)

    async def _handle_ib_health_alert(self, exc: Exception) -> None:
        now = datetime.now(UTC)
        cooldown = timedelta(
            seconds=max(1.0, float(self.settings.ib_healthcheck_alert_cooldown_seconds))
        )
        if self._last_ib_alert_at is not None and now - self._last_ib_alert_at < cooldown:
            return

        self._last_ib_alert_at = now
        LOGGER.error(
            "ib.healthcheck.alert",
            extra={
                "event": "ib.healthcheck.alert",
                "failure_count": self._ib_health_failures,
                "error": str(exc),
            },
        )

        # A failed IB health check means the dependency root is unhealthy.
        # Restarting Market Data first creates an out-of-order recovery and,
        # with its long safety cooldown, can then block the final step of the
        # real recovery.  Always enter the ordered chain instead.
        await self._restart_ib_gateway(
            reason="ib_market_data_recovery",
            details={
                "failure_count": self._ib_health_failures,
                "error": str(exc),
            },
            reconnect_client=True,
        )

    async def _emit_system_notification(
        self,
        *,
        title: str,
        message: str,
        level: str = "error",
        metadata: Mapping[str, Any] | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        if self._redis_manager is None:
            return
        now = datetime.now(UTC)
        if dedupe_key:
            cooldown = timedelta(
                seconds=max(
                    30.0,
                    float(getattr(self.settings, "ib_healthcheck_alert_cooldown_seconds", 3600.0) or 3600.0),
                )
            )
            last_sent_at = self._last_recovery_notification_at.get(dedupe_key)
            if last_sent_at is not None and now - last_sent_at < cooldown:
                return
        notification_id = (
            f"sys:market-data:{re.sub(r'[^a-zA-Z0-9_.:-]+', '-', dedupe_key).strip('-')[:160]}"
            if dedupe_key
            else f"sys:market-data-{int(now.timestamp() * 1000)}-{random.randint(1000, 9999)}"
        )
        payload = {
            "id": notification_id,
            "message": message,
            "level": level,
            "category": "system",
            "title": title,
            "created_at": now.isoformat(),
            "read": False,
            "read_at": None,
            "metadata": dict(metadata or {}),
        }
        try:
            client = await self._redis_manager.get_client()
            if dedupe_key:
                existing_items = await client.lrange(_SYSTEM_NOTIFICATION_REDIS_KEY, 0, 50)
                for raw_item in existing_items or []:
                    try:
                        decoded = (
                            raw_item.decode("utf-8")
                            if isinstance(raw_item, bytes)
                            else str(raw_item)
                        )
                        existing = json.loads(decoded)
                    except Exception:
                        continue
                    if existing.get("id") != notification_id:
                        continue
                    existing_created_at = _parse_iso_timestamp(existing.get("created_at"))
                    if existing_created_at is not None and now - existing_created_at < cooldown:
                        self._last_recovery_notification_at[dedupe_key] = existing_created_at
                        return
            pipe = client.pipeline()
            pipe.lpush(_SYSTEM_NOTIFICATION_REDIS_KEY, json.dumps(payload, ensure_ascii=False))
            pipe.ltrim(_SYSTEM_NOTIFICATION_REDIS_KEY, 0, _SYSTEM_NOTIFICATION_MAX_SIZE - 1)
            pipe.expire(_SYSTEM_NOTIFICATION_REDIS_KEY, _SYSTEM_NOTIFICATION_TTL_SECONDS)
            await pipe.execute()
            await client.publish(
                _SYSTEM_NOTIFICATION_EVENT_CHANNEL,
                json.dumps(payload, ensure_ascii=False),
            )
            if dedupe_key:
                self._last_recovery_notification_at[dedupe_key] = now
        except Exception:
            LOGGER.warning("Failed to emit system notification", exc_info=True)

    async def _notify_recovery_escalation(
        self,
        *,
        action: str,
        reason: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        subscription_id = (
            _normalise_string(details.get("subscription_id"))
            if isinstance(details, Mapping)
            else None
        )
        stream = _normalise_string(details.get("stream")) if isinstance(details, Mapping) else None
        symbol = _normalise_string(details.get("symbol")) if isinstance(details, Mapping) else None
        action_text = {
            "ib_restart": "IB Gateway 重启",
            "service_restart": "market-data 服务重启",
        }.get(action, action)
        action_text_en = {
            "ib_restart": "an IB Gateway restart",
            "service_restart": "a market-data service restart",
        }.get(action, action)
        reason_text = {
            "ib_market_data_recovery": "IB 行情恢复",
            "persistent_stream_stale": "行情流持续无最新数据",
            "stream_restart_exhausted": "行情流重订阅仍未恢复",
        }.get(reason, reason)
        reason_text_en = {
            "ib_market_data_recovery": "IB market-data recovery",
            "persistent_stream_stale": "the market-data stream remained stale",
            "stream_restart_exhausted": "the stream did not recover after resubscription",
        }.get(reason, reason)
        message_parts = [
            f"market-data 自动恢复已升级为{action_text}",
            f"原因：{reason_text}",
        ]
        if symbol:
            message_parts.append(f"标的：{symbol}")
        if stream:
            message_parts.append(f"数据流：{stream}")
        message_parts_en = [
            f"market-data automatic recovery escalated to {action_text_en}",
            f"Reason: {reason_text_en}",
        ]
        if symbol:
            message_parts_en.append(f"Symbol: {symbol}")
        if stream:
            message_parts_en.append(f"Stream: {stream}")
        title = "市场数据恢复通知"
        localized_content = {
            "zh": {"title": title, "message": "。".join(message_parts) + "。"},
            "en": {
                "title": "Market Data Recovery Notification",
                "message": ". ".join(message_parts_en) + ".",
            },
        }
        dedupe_key = f"{action}:{reason}:{subscription_id or symbol or stream or 'global'}"
        await self._emit_system_notification(
            title=title,
            message="。".join(message_parts) + "。",
            metadata={
                "service": "market_data",
                "action": action,
                "reason": reason,
                "localized_content": localized_content,
                **(dict(details) if isinstance(details, Mapping) else {}),
            },
            dedupe_key=dedupe_key,
        )

    async def _request_service_restart(
        self,
        *,
        reason: str,
        details: Mapping[str, Any] | None = None,
        force: bool = False,
    ) -> bool:
        if not bool(getattr(self.settings, "service_self_restart_enabled", False)):
            payload: dict[str, Any] = {
                "event": "market.service.restart.disabled",
                "reason": reason,
            }
            if details:
                payload["details"] = dict(details)
            LOGGER.error("market.service.restart_disabled", extra=payload)
            return False

        async with self._service_restart_lock:
            cooldown_seconds = max(
                1.0,
                float(
                    getattr(
                        self.settings,
                        "service_self_restart_cooldown_seconds",
                        21600.0,
                    )
                    or 21600.0
                ),
            )
            now = monotonic()
            recovery_state = await self._load_recent_service_restart_attempt()
            last_requested_at = recovery_state.last_service_restart_requested_at
            if not force and last_requested_at is not None:
                elapsed_seconds = max(
                    0.0,
                    (datetime.now(UTC) - last_requested_at).total_seconds(),
                )
                if elapsed_seconds < cooldown_seconds:
                    payload = {
                        "event": "market.service.restart.persistent_cooldown",
                        "reason": reason,
                        "cooldown_seconds": cooldown_seconds,
                        "next_allowed_in_seconds": round(
                            cooldown_seconds - elapsed_seconds, 3
                        ),
                        "last_restart_reason": recovery_state.last_service_restart_reason,
                    }
                    if details:
                        payload["details"] = dict(details)
                    LOGGER.error("market.service.restart_persistent_cooldown", extra=payload)
                    return False
            if (
                not force
                and
                self._last_service_restart_at is not None
                and (now - self._last_service_restart_at) < cooldown_seconds
            ):
                payload = {
                    "event": "market.service.restart.cooldown",
                    "reason": reason,
                    "cooldown_seconds": cooldown_seconds,
                    "next_allowed_in_seconds": round(
                        cooldown_seconds - (now - self._last_service_restart_at), 3
                    ),
                }
                if details:
                    payload["details"] = dict(details)
                LOGGER.error("market.service.restart_cooldown", extra=payload)
                return False

            service_restart_url = _normalise_string(
                getattr(self.settings, "service_self_restart_url", None)
            )
            if service_restart_url:
                payload: dict[str, Any] = {
                    "reason": reason,
                    "source": "market-data:auto-recovery",
                }
                try:
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        response = await client.post(service_restart_url, json=payload)
                    result = {
                        "succeeded": response.status_code < 400,
                        "status_code": response.status_code,
                        "detail": response.text.strip()
                        or (
                            "service restart requested"
                            if response.status_code < 400
                            else f"status={response.status_code}"
                        ),
                    }
                except httpx.TimeoutException as exc:
                    await self._record_service_restart_attempt(reason=reason)
                    self._last_service_restart_at = now
                    payload = {
                        "event": "market.service.restart.triggered_unconfirmed",
                        "reason": reason,
                        "service_restart_url": service_restart_url,
                        "error": str(exc),
                        "detail": (
                            "restart request timed out; treating as initiated because "
                            "the target service may terminate its own HTTP connection "
                            "during container restart"
                        ),
                    }
                    if details:
                        payload["details"] = dict(details)
                    LOGGER.error("market.service.restart_triggered_unconfirmed", extra=payload)
                    await self._notify_recovery_escalation(
                        action="service_restart",
                        reason=reason,
                        details=details,
                    )
                    return True
                except Exception as exc:
                    payload = {
                        "event": "market.service.restart.failed",
                        "reason": reason,
                        "service_restart_url": service_restart_url,
                        "error": str(exc),
                    }
                    if details:
                        payload["details"] = dict(details)
                    LOGGER.exception("market.service.restart_failed", extra=payload)
                    return False
            else:
                payload = {
                    "event": "market.service.restart.unconfigured",
                    "reason": reason,
                    "service_restart_url": service_restart_url,
                }
                if details:
                    payload["details"] = dict(details)
                LOGGER.error("market.service.restart_unconfigured", extra=payload)
                return False

            succeeded = bool(result.get("succeeded"))
            payload = {
                "event": (
                    "market.service.restart.triggered"
                    if succeeded
                    else "market.service.restart.failed"
                ),
                "reason": reason,
                "status_code": result.get("status_code"),
                "detail": result.get("detail"),
            }
            if service_restart_url:
                payload["service_restart_url"] = service_restart_url
            if details:
                payload["details"] = dict(details)
            if succeeded:
                await self._record_service_restart_attempt(reason=reason)
                self._last_service_restart_at = now
                LOGGER.error("market.service.restart_triggered", extra=payload)
                await self._notify_recovery_escalation(
                    action="service_restart",
                    reason=reason,
                    details=details,
                )
                return True

            LOGGER.error("market.service.restart_failed", extra=payload)
            return False

    async def _request_broker_runner_restart(
        self,
        *,
        reason: str,
        details: Mapping[str, Any] | None = None,
        escalate_to_ib_on_cooldown: bool = True,
        force: bool = False,
    ) -> bool:
        if not bool(getattr(self.settings, "broker_runner_restart_enabled", True)):
            payload: dict[str, Any] = {
                "event": "market.broker_runner.restart.disabled",
                "reason": reason,
            }
            if details:
                payload["details"] = dict(details)
            LOGGER.error("market.broker_runner.restart_disabled", extra=payload)
            return False

        restart_url = _normalise_string(
            getattr(self.settings, "broker_runner_restart_url", None)
        )
        if not restart_url:
            payload = {
                "event": "market.broker_runner.restart.unconfigured",
                "reason": reason,
            }
            if details:
                payload["details"] = dict(details)
            LOGGER.error("market.broker_runner.restart_unconfigured", extra=payload)
            return False

        cooldown_escalation_details: dict[str, Any] | None = None
        async with self._broker_runner_restart_lock:
            cooldown_seconds = max(
                1.0,
                float(
                    getattr(
                        self.settings,
                        "broker_runner_restart_cooldown_seconds",
                        600.0,
                    )
                    or 600.0
                ),
            )
            now = monotonic()
            recovery_state = await self._load_recent_service_restart_attempt()
            persisted_requested_at = recovery_state.last_broker_runner_restart_requested_at
            persisted_elapsed_seconds: float | None = None
            if persisted_requested_at is not None:
                persisted_elapsed_seconds = max(
                    0.0,
                    (datetime.now(UTC) - persisted_requested_at).total_seconds(),
                )
            local_elapsed_seconds = (
                now - self._last_broker_runner_restart_at
                if self._last_broker_runner_restart_at is not None
                else None
            )
            in_persistent_cooldown = (
                persisted_elapsed_seconds is not None
                and persisted_elapsed_seconds < cooldown_seconds
            )
            in_local_cooldown = (
                local_elapsed_seconds is not None
                and local_elapsed_seconds < cooldown_seconds
            )
            if not force and (in_persistent_cooldown or in_local_cooldown):
                elapsed_seconds = min(
                    elapsed
                    for elapsed in (
                        persisted_elapsed_seconds,
                        local_elapsed_seconds,
                    )
                    if elapsed is not None
                )
                payload = {
                    "event": "market.broker_runner.restart.persistent_cooldown",
                    "reason": reason,
                    "cooldown_seconds": cooldown_seconds,
                    "next_allowed_in_seconds": round(
                        cooldown_seconds - elapsed_seconds,
                        3,
                    ),
                    "last_restart_reason": (
                        recovery_state.last_broker_runner_restart_reason
                    ),
                }
                if details:
                    payload["details"] = dict(details)
                LOGGER.error("market.broker_runner.restart_cooldown", extra=payload)
                # A cooldown only prevents another isolated Broker Runner
                # restart.  It must not suppress recovery when qualification
                # keeps failing: that indicates the Gateway -> Runner session
                # is wedged and needs the full ordered chain.  The chain
                # itself disables this escalation for its own runner step to
                # avoid recursion.
                if escalate_to_ib_on_cooldown:
                    cooldown_escalation_details = {
                        "broker_runner_restart_reason": reason,
                        **(dict(details) if details else {}),
                    }
            else:
                # Persist the attempt before invoking the external recovery
                # action.  A rejected/failed restart must still enter the
                # cooldown; otherwise every symbol qualification failure can
                # immediately request another restart and flood operators.
                self._last_broker_runner_restart_at = now
                await self._record_broker_runner_restart_attempt(reason=reason)
                try:
                    result = await invoke_runtime_action(
                        restart_url,
                        # Watchdog executes the restart synchronously (up to
                        # 90s). A Docker stop alone can take more than 10s;
                        # timing out early aborts the remaining recovery chain
                        # even though Broker Runner subsequently comes back.
                        timeout=max(120.0, float(self.settings.ib_restart_timeout_seconds)),
                        payload={
                            "reason": reason,
                            "source": "market-data:auto-recovery",
                        },
                    )
                except Exception as exc:
                    payload = {
                        "event": "market.broker_runner.restart.failed",
                        "reason": reason,
                        "broker_runner_restart_url": restart_url,
                        "error": str(exc),
                    }
                    if details:
                        payload["details"] = dict(details)
                    LOGGER.exception("market.broker_runner.restart_failed", extra=payload)
                    return False

                succeeded = bool(result.get("succeeded"))
                payload = {
                    "event": (
                        "market.broker_runner.restart.triggered"
                        if succeeded
                        else "market.broker_runner.restart.failed"
                    ),
                    "reason": reason,
                    "broker_runner_restart_url": restart_url,
                    "status_code": result.get("status_code"),
                    "detail": result.get("detail"),
                }
                if details:
                    payload["details"] = dict(details)
                if succeeded:
                    LOGGER.error("market.broker_runner.restart_triggered", extra=payload)
                    return True

                LOGGER.error("market.broker_runner.restart_failed", extra=payload)
                return False

        if cooldown_escalation_details is None:
            return False
        # Ordered recovery re-enters _request_broker_runner_restart after the
        # Gateway restart.  It must run after releasing the restart lock.
        return await self._restart_ib_gateway(
            reason="broker_runner_restart_cooldown_with_qualification_failure",
            details=cooldown_escalation_details,
            reconnect_client=True,
        )

    async def _restart_ib_gateway(
        self,
        *,
        reason: str,
        details: Mapping[str, Any] | None = None,
        reconnect_client: bool,
    ) -> bool:
        # Recovery paths are shared by every Broker Runner adapter.  A stale
        # stream or qualification failure on CCXT/Alpaca/Sim must never be
        # escalated to the unrelated IB Gateway.  Refresh the manifest here so
        # an adapter switch cannot be hidden by the local manifest cache.
        active_adapter_id = await self._active_broker_adapter_id(refresh=True)
        if active_adapter_id and active_adapter_id.lower() != "ibkr_paper":
            payload: dict[str, Any] = {
                "event": "ib.healthcheck.restart.skipped_non_ib_adapter",
                "reason": reason,
                "active_adapter_id": active_adapter_id,
            }
            if details:
                payload["details"] = dict(details)
            LOGGER.warning(
                "ib.healthcheck.restart_skipped_non_ib_adapter",
                extra=payload,
            )
            return False

        async with self._ib_restart_lock:
            recovery_state = await self._load_recent_service_restart_attempt()
            last_requested_at = recovery_state.last_ib_restart_requested_at
            cooldown_seconds = max(
                1.0,
                float(
                    getattr(
                        self.settings,
                        "ib_healthcheck_alert_cooldown_seconds",
                        3600.0,
                    )
                    or 3600.0
                ),
            )
            if last_requested_at is not None:
                elapsed_seconds = max(
                    0.0,
                    (datetime.now(UTC) - last_requested_at).total_seconds(),
                )
                if elapsed_seconds < cooldown_seconds:
                    payload: dict[str, Any] = {
                        "event": "ib.healthcheck.restart.persistent_cooldown",
                        "reason": reason,
                        "cooldown_seconds": cooldown_seconds,
                        "next_allowed_in_seconds": round(
                            cooldown_seconds - elapsed_seconds,
                            3,
                        ),
                        "last_restart_reason": recovery_state.last_ib_restart_reason,
                    }
                    if details:
                        payload["details"] = dict(details)
                    LOGGER.error(
                        "ib.healthcheck.restart_persistent_cooldown",
                        extra=payload,
                    )
                    return False
            return await self._restart_ib_gateway_locked(
                reason=reason,
                details=details,
                reconnect_client=reconnect_client,
            )

    async def _restart_ib_gateway_locked(
        self,
        *,
        reason: str,
        details: Mapping[str, Any] | None = None,
        reconnect_client: bool,
    ) -> bool:
        timeout = max(1.0, float(self.settings.ib_restart_timeout_seconds))
        grace_seconds = max(
            1.0,
            float(getattr(self.settings, "ib_restart_post_restart_grace_seconds", 20.0) or 20.0),
        )
        restart_url = (self.settings.ib_restart_url or "").strip()

        try:
            if restart_url:
                result = await self._invoke_ib_restart(
                    restart_url,
                    reason=reason,
                    timeout=timeout,
                )
            else:
                raise RuntimeError("IB restart is not configured")
            if not result["succeeded"]:
                raise RuntimeError(
                    f"status={result['status_code']} detail={result['detail']}"
                )
        except Exception as exc:  # pragma: no cover - network/runtime errors
            payload: dict[str, Any] = {
                "event": "ib.healthcheck.restart_failed",
                "error": str(exc),
                "reason": reason,
            }
            if restart_url:
                payload["url"] = restart_url
            if details:
                payload["details"] = dict(details)
            LOGGER.error("ib.healthcheck.restart_failed", extra=payload)
            return False

        payload = {
            "event": "ib.healthcheck.restart_triggered",
            "reason": reason,
            "grace_seconds": grace_seconds,
        }
        if restart_url:
            payload["url"] = restart_url
        if details:
            payload["details"] = dict(details)
        LOGGER.info("ib.healthcheck.restart_triggered", extra=payload)
        if not restart_url:
            await self._notify_recovery_escalation(
                action="ib_restart",
                reason=reason,
                details=details,
            )

        if not reconnect_client:
            return True

        await asyncio.sleep(grace_seconds)
        # An IB Gateway restart invalidates the Broker Runner's IB session and
        # every in-flight historical-bar request held by this service.  Merely
        # reconnecting the local client leaves the runner's qualifier wedged,
        # which is exactly the state where HTTP health checks stay green while
        # contract qualification times out.  Rebuild the chain in dependency
        # order: Gateway -> Broker Runner -> Market Data.  The final restart
        # recreates the bar stream tasks instead of resuming their stale
        # requests against the pre-restart runner session.
        broker_runner_restarted = await self._request_broker_runner_restart(
            reason="post_ib_gateway_restart",
            details={
                "ib_restart_reason": reason,
                **(dict(details) if details else {}),
            },
            escalate_to_ib_on_cooldown=False,
            force=True,
        )
        if not broker_runner_restarted:
            LOGGER.error(
                "IB recovery halted because Broker Runner did not restart",
                extra={
                    "event": "ib.healthcheck.recovery_chain_failed",
                    "reason": reason,
                    "failed_step": "broker_runner_restart",
                },
            )
            return False

        market_data_restarted = await self._request_service_restart(
            reason="post_ib_gateway_broker_runner_restart",
            details={
                "ib_restart_reason": reason,
                **(dict(details) if details else {}),
            },
            force=True,
        )
        if not market_data_restarted:
            LOGGER.error(
                "IB recovery halted because Market Data did not restart",
                extra={
                    "event": "ib.healthcheck.recovery_chain_failed",
                    "reason": reason,
                    "failed_step": "market_data_restart",
                },
            )
            return False
        return True

    async def _invoke_ib_restart(
        self,
        url: str,
        *,
        reason: str = "ib_market_data_recovery",
        timeout: float | None = None,
    ) -> Mapping[str, Any]:
        result = await invoke_runtime_action(
            url,
            timeout=max(1.0, float(timeout or self.settings.ib_restart_timeout_seconds)),
            payload={
                "reason": reason,
                "source": "market-data:auto-recovery",
            },
        )
        if result.get("succeeded"):
            await self._record_ib_restart_attempt(reason=reason)
        return result

    async def _escalate_persistent_stale_stream(
        self,
        handle: _SubscriptionHandle,
        stream: str,
        *,
        staleness_seconds: float | None,
    ) -> bool:
        if stream in getattr(handle, "blocked_streams", {}):
            return True
        threshold_seconds = max(
            0.0,
            float(
                getattr(
                    self.settings,
                    "stream_watchdog_stale_restart_after_seconds",
                    0.0,
                )
                or 0.0
            ),
        )
        if threshold_seconds <= 0.0:
            return False
        if staleness_seconds is None or staleness_seconds < threshold_seconds:
            return False

        subscription_id = handle.config.subscription_id
        symbol = _normalise_string(getattr(handle.config, "symbol", None))
        if symbol and symbol.upper() in self._stream_stale_restart_disabled_symbols:
            if self._should_log_stream_event(
                self._stream_deferred_log_marks,
                subscription_id,
                f"{stream}:stale_escalation_disabled",
                min_interval_seconds=300.0,
            ):
                LOGGER.warning(
                    "market.subscription.persistent_stale_escalation_disabled",
                    extra={
                        "event": "market.subscription.persistent_stale_escalation_disabled",
                        "subscription_id": subscription_id,
                        "symbol": symbol,
                        "stream": stream,
                        "staleness_seconds": round(staleness_seconds, 3),
                        "threshold_seconds": threshold_seconds,
                        "reason": "symbol_disabled",
                    },
                )
            return True
        paused, pause_seconds = self._live_market_data_paused(
            symbol=getattr(handle.config, "symbol", None),
            exchange=getattr(handle.config, "exchange", None),
            sec_type=getattr(handle.config, "sec_type", None),
            extended_hours=(stream in {"bars", "latest_price"} and not handle.config.resolved_bar_use_rth(self.settings)),
        )
        if paused:
            if self._should_log_stream_event(
                self._stream_deferred_log_marks,
                subscription_id,
                f"{stream}:market_closed_escalation",
                min_interval_seconds=300.0,
            ):
                LOGGER.info(
                    "market.subscription.persistent_stale_escalation_paused",
                    extra={
                        "event": "market.subscription.persistent_stale_escalation_paused",
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "stream": stream,
                        "staleness_seconds": round(staleness_seconds, 3),
                        "pause_seconds": round(pause_seconds, 3),
                    },
                )
            return True
        if stream == "latest_price":
            details = self._latest_price_staleness_reason(
                handle=handle,
                latest_price_payload=self._latest_price.get(subscription_id),
                staleness_seconds=staleness_seconds,
                now=datetime.now(UTC),
            )
            if details.get("reason") == "market_data_stream_warming":
                if self._should_log_stream_event(
                    self._stream_deferred_log_marks,
                    subscription_id,
                    "latest_price:persistent_stale_warming",
                    min_interval_seconds=60.0,
                ):
                    LOGGER.info(
                        "market.subscription.latest_price_stale_warming_deferred",
                        extra={
                            "event": "market.subscription.latest_price_stale_warming_deferred",
                            "subscription_id": subscription_id,
                            "symbol": handle.config.symbol,
                            "stream": stream,
                            "threshold_seconds": threshold_seconds,
                            **details,
                        },
                    )
                return True
            if self._should_log_stream_event(
                self._stream_deferred_log_marks,
                subscription_id,
                "latest_price:persistent_stale_stream_only",
                min_interval_seconds=60.0,
            ):
                LOGGER.warning(
                    "market.subscription.latest_price_stale_stream_only_recovery",
                    extra={
                        "event": "market.subscription.latest_price_stale_stream_only_recovery",
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "stream": stream,
                        "threshold_seconds": threshold_seconds,
                        **details,
                    },
                )
            return False
        now = datetime.now(UTC)
        cooldown_seconds = max(
            60.0,
            float(
                getattr(
                    self.settings,
                    "stream_watchdog_stale_restart_cooldown_seconds",
                    1800.0,
                )
                or 1800.0
            ),
        )
        marks = self._stream_stale_escalation_marks.setdefault(subscription_id, {})
        last_escalated_at = marks.get(stream)
        if last_escalated_at is not None:
            elapsed = max(0.0, (now - last_escalated_at).total_seconds())
            if elapsed < cooldown_seconds:
                if self._should_log_stream_event(
                    self._stream_deferred_log_marks,
                    subscription_id,
                    f"{stream}:persistent_stale_escalation",
                    min_interval_seconds=60.0,
                ):
                    LOGGER.warning(
                        "market.subscription.persistent_stale_escalation_deferred",
                        extra={
                            "event": "market.subscription.persistent_stale_escalation_deferred",
                            "subscription_id": subscription_id,
                            "symbol": handle.config.symbol,
                            "stream": stream,
                            "staleness_seconds": round(staleness_seconds, 3),
                            "threshold_seconds": threshold_seconds,
                            "cooldown_seconds": cooldown_seconds,
                            "next_retry_in_seconds": round(
                                cooldown_seconds - elapsed, 3
                            ),
                        },
                    )
                return stream != "bars"

        marks[stream] = now
        details = {
            "subscription_id": subscription_id,
            "symbol": handle.config.symbol,
            "stream": stream,
            "staleness_seconds": round(staleness_seconds, 3),
            "threshold_seconds": threshold_seconds,
            "source": "persistent_stale_stream_watchdog",
        }
        LOGGER.error(
            "market.subscription.persistent_stale_escalation",
            extra={
                "event": "market.subscription.persistent_stale_escalation",
                **details,
            },
        )

        competing_session = self._competing_live_session_snapshot()
        if competing_session is not None:
            await self._restart_ib_gateway(
                reason="ib_market_data_recovery",
                details={
                    **details,
                    "competing_symbol": competing_session.get("symbol"),
                    "competing_stream": competing_session.get("stream"),
                },
                reconnect_client=True,
            )
            return True

        if stream == "bars":
            # A stale subscription can outlive a healthy broker connection.
            # Let that stream rebuild while independent broker probes own Gateway recovery.
            return not await self._probe_ib_health()

        invoked = await self._request_service_restart(
            reason="persistent_stream_stale",
            details=details,
        )
        if invoked:
            return True

        if await self._has_recent_service_restart_attempt():
            return not await self._probe_ib_health()

        if self._should_log_stream_event(
            self._stream_deferred_log_marks,
            subscription_id,
            f"{stream}:persistent_stale_restart_unavailable",
            min_interval_seconds=60.0,
        ):
            LOGGER.warning(
                "market.subscription.persistent_stale_escalation_unavailable",
                extra={
                    "event": "market.subscription.persistent_stale_escalation_unavailable",
                    **details,
                    "service_restart_result": "unavailable",
                },
            )
        return True

    async def _restart_stream(
        self,
        handle: _SubscriptionHandle,
        stream: str,
        *,
        force: bool = False,
    ) -> None:
        subscription_id = handle.config.subscription_id
        blocked = getattr(handle, "blocked_streams", {})
        if stream in blocked:
            return
        if force:
            getattr(handle, 'unsupported_streams', {}).pop(stream, None)
        attempts = self._stream_resubscribe_attempts.setdefault(subscription_id, {})
        attempt_number = attempts.get(stream, 0) + 1
        last_restart_at = self._stream_restart_marks.get(subscription_id, {}).get(stream)
        retry_cooldown_seconds = self._stream_resubscribe_cooldown_seconds(
            handle, stream, attempt_number
        )
        if last_restart_at is not None and not force:
            elapsed = max(0.0, (datetime.now(UTC) - last_restart_at).total_seconds())
            if elapsed < retry_cooldown_seconds:
                if self._should_log_stream_event(
                    self._stream_deferred_log_marks,
                    subscription_id,
                    stream,
                    min_interval_seconds=60.0,
                ):
                    LOGGER.info(
                        "market.subscription.stream_resubscribe_deferred",
                        extra={
                            "event": "market.subscription.stream_resubscribe_deferred",
                            "subscription_id": subscription_id,
                            "stream": stream,
                            "attempt": attempt_number,
                            "cooldown_seconds": retry_cooldown_seconds,
                            "next_retry_in_seconds": round(
                                retry_cooldown_seconds - elapsed, 3
                            ),
                        },
                    )
                return
        attempts[stream] = attempt_number
        restart_counts = self._stream_restart_counts.setdefault(subscription_id, {})
        restart_counts[stream] = restart_counts.get(stream, 0) + 1
        restart_marks = self._stream_restart_marks.setdefault(subscription_id, {})
        restart_marks[stream] = datetime.now(UTC)
        LOGGER.info(
            "market.subscription.stream_resubscribe",
            extra={
                "event": "market.subscription.stream_resubscribe",
                "subscription_id": subscription_id,
                "stream": stream,
                "attempt": attempt_number,
            },
        )
        threshold = max(
            0, int(getattr(self.settings, "stream_watchdog_restart_threshold", 0) or 0)
        )
        if threshold and attempt_number >= threshold:
            if stream == "bars" and self._competing_live_session_snapshot() is None:
                # Replace the individual bar owner while the broker is up.
                # The broker health path handles real connection outages.
                if not await self._probe_ib_health():
                    return
            elif stream == "latest_price":
                LOGGER.warning(
                    "market.subscription.latest_price_stream_restart_exhausted",
                    extra={
                        "event": "market.subscription.latest_price_stream_restart_exhausted",
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "stream": stream,
                        "attempts": attempt_number,
                        "reason": "service_recovery_required",
                    },
                )
                competing_session = self._competing_live_session_snapshot()
                if competing_session is not None:
                    LOGGER.warning(
                        "market.subscription.stream_restart_exhausted_competing_session",
                        extra={
                            "event": "market.subscription.stream_restart_exhausted_competing_session",
                            "subscription_id": subscription_id,
                            "symbol": handle.config.symbol,
                            "stream": stream,
                            "attempts": attempt_number,
                            "competing_symbol": competing_session.get("symbol"),
                        },
                    )
                    await self._restart_ib_gateway(
                        reason="ib_market_data_recovery",
                        details={
                            "subscription_id": subscription_id,
                            "symbol": handle.config.symbol,
                            "stream": stream,
                            "attempts": attempt_number,
                            "source": "stream_watchdog",
                            "competing_symbol": competing_session.get("symbol"),
                            "competing_stream": competing_session.get("stream"),
                        },
                        reconnect_client=True,
                    )
                    return
                invoked = await self._request_service_restart(
                    reason="stream_restart_exhausted",
                    details={
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "stream": stream,
                        "attempts": attempt_number,
                    },
                )
                if invoked:
                    return
                recent_service_restart = await self._has_recent_service_restart_attempt()
                if recent_service_restart and not await self._probe_ib_health():
                    return
            else:
                competing_session = self._competing_live_session_snapshot()
                if competing_session is not None:
                    LOGGER.warning(
                        "market.subscription.stream_restart_exhausted_competing_session",
                        extra={
                            "event": "market.subscription.stream_restart_exhausted_competing_session",
                            "subscription_id": subscription_id,
                            "symbol": handle.config.symbol,
                            "stream": stream,
                            "attempts": attempt_number,
                            "competing_symbol": competing_session.get("symbol"),
                        },
                    )
                    await self._restart_ib_gateway(
                        reason="ib_market_data_recovery",
                        details={
                            "subscription_id": subscription_id,
                            "symbol": handle.config.symbol,
                            "stream": stream,
                            "attempts": attempt_number,
                            "source": "stream_watchdog",
                            "competing_symbol": competing_session.get("symbol"),
                            "competing_stream": competing_session.get("stream"),
                        },
                        reconnect_client=True,
                    )
                    return
                invoked = await self._request_service_restart(
                    reason="stream_restart_exhausted",
                    details={
                        "subscription_id": subscription_id,
                        "symbol": handle.config.symbol,
                        "stream": stream,
                        "attempts": attempt_number,
                    },
                )
                if invoked:
                    return
                recent_service_restart = await self._has_recent_service_restart_attempt()
                if recent_service_restart and not await self._probe_ib_health():
                    return
        try:
            if stream == "bars":
                stopped = await handle.stop_bar_stream()
                if not stopped:
                    return
                self._ensure_bootstrap_task(
                    handle,
                    reason="stream_restart",
                )
            elif stream == "dom":
                stopped = await handle.stop_dom_stream()
                if not stopped:
                    return
                handle.ensure_dom_stream_started()
            elif stream == "ticker":
                stopped = await handle.stop_ticker_stream()
                if not stopped:
                    return
                handle.ensure_ticker_stream_started()
            elif stream == "latest_price":
                stopped = await handle.stop_ticker_stream()
                if not stopped:
                    return
                handle.ensure_ticker_stream_started()
        except Exception:  # pragma: no cover - defensive restart logging
            LOGGER.exception(
                "Failed to restart %s stream for %s", stream, subscription_id
            )

    def _stream_restart_is_deferred(
        self,
        handle: _SubscriptionHandle,
        stream: str,
    ) -> bool:
        subscription_id = handle.config.subscription_id
        last_restart_at = self._stream_restart_marks.get(subscription_id, {}).get(stream)
        if last_restart_at is None:
            return False
        attempts = self._stream_resubscribe_attempts.get(subscription_id, {})
        attempt_number = attempts.get(stream, 0) + 1
        cooldown_seconds = self._stream_resubscribe_cooldown_seconds(
            handle,
            stream,
            attempt_number,
        )
        elapsed = max(0.0, (datetime.now(UTC) - last_restart_at).total_seconds())
        return elapsed < cooldown_seconds

    def _stream_resubscribe_cooldown_seconds(
        self,
        handle: _SubscriptionHandle,
        stream: str,
        attempt_number: int,
    ) -> float:
        base = max(
            15.0,
            float(getattr(self.settings, "bootstrap_retry_delay_seconds", 15.0) or 15.0),
        )
        if stream == "latest_price":
            base = max(
                base,
                float(getattr(self.settings, "latest_price_max_delay_seconds", 1.0) or 1.0)
                * 5.0,
            )
        elif stream == "bars":
            try:
                timeframe = handle.config.resolved_bar_timeframe(self.settings)
                interval_seconds = _timeframe_interval(timeframe).total_seconds()
            except Exception:
                interval_seconds = 0.0
            if interval_seconds > 0:
                base = max(base, min(interval_seconds, 60.0))
        backoff = min(max(0, attempt_number - 1), 5)
        return min(300.0, base * (2**backoff))

    def _should_log_stream_event(
        self,
        marks: dict[str, dict[str, datetime]],
        subscription_id: str,
        stream: str,
        *,
        min_interval_seconds: float,
    ) -> bool:
        now = datetime.now(UTC)
        stream_marks = marks.setdefault(subscription_id, {})
        last_logged_at = stream_marks.get(stream)
        if last_logged_at is not None:
            elapsed = max(0.0, (now - last_logged_at).total_seconds())
            if elapsed < max(1.0, min_interval_seconds):
                return False
        stream_marks[stream] = now
        return True

    def _serialize_dom_snapshot(
        self, handle: _SubscriptionHandle, snapshot: DOMSnapshot
    ) -> Mapping[str, Any]:
        bids = [_dom_level_to_dict(level) for level in snapshot.bids]
        asks = [_dom_level_to_dict(level) for level in snapshot.asks]
        metadata = _flatten_subscription_metadata(handle.config.metadata)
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
        metadata = _flatten_subscription_metadata(handle.config.metadata)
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
        contract = handle.config.contract
        contract_id = getattr(contract, "conId", None) if contract is not None else None
        local_symbol = normalize_contract_local_symbol(
            handle.config.local_symbol
            or (getattr(contract, "localSymbol", None) if contract is not None else None)
        )
        payload = {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "local_symbol": local_symbol,
            "localSymbol": local_symbol,
            "contract_id": contract_id,
            "con_id": contract_id,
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
        metadata = _flatten_subscription_metadata(handle.config.metadata)
        self._strip_price_annotations(metadata)
        context = self._normalization_context(handle.config, metadata)
        bar_payload = [self._export_bar(record) for record in bars]
        self._attach_price_annotations(metadata, context)
        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        bar_size = handle.config.resolved_bar_size(self.settings)
        contract = getattr(handle, "contract", None) or handle.config.contract
        local_symbol = handle.config.local_symbol or normalize_contract_local_symbol(
            getattr(contract, "localSymbol", None)
        )
        contract_id = getattr(contract, "conId", None)
        interval_token, _, _, _ = _resolve_bar_interval_metadata(
            timeframe=timeframe,
            bar_size=bar_size,
            timestamp=None,
        )
        if interval_token:
            for record in bar_payload:
                if "interval" not in record:
                    record["interval"] = interval_token
                if "timeframe" not in record:
                    record["timeframe"] = timeframe
                _, _, start_ts, end_ts = _resolve_bar_interval_metadata(
                    timeframe=timeframe,
                    bar_size=bar_size,
                    timestamp=record.get("timestamp"),
                )
                if start_ts is not None:
                    record.setdefault("start", start_ts)
                if end_ts is not None:
                    record.setdefault("end", end_ts)
        if interval_token is None:
            LOGGER.warning(
                "Bar snapshot missing interval metadata",
                extra={
                    "event": "market_data.bar.interval_missing",
                    "subscription_id": handle.config.subscription_id,
                    "symbol": handle.config.symbol,
                    "timeframe": timeframe,
                    "bar_size": bar_size,
                },
            )
        return {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "local_symbol": local_symbol,
            "contract_id": contract_id,
            "timeframe": timeframe,
            "interval": interval_token,
            "bar_size": bar_size,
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
        metadata = _flatten_subscription_metadata(handle.config.metadata)
        self._strip_price_annotations(metadata)
        ctx = context or self._normalization_context(handle.config, metadata)
        bar_payload = self._export_bar(bar)
        self._attach_price_annotations(metadata, ctx)
        timeframe = handle.config.resolved_bar_timeframe(self.settings)
        bar_size = handle.config.resolved_bar_size(self.settings)
        contract = getattr(handle, "contract", None) or handle.config.contract
        local_symbol = handle.config.local_symbol or normalize_contract_local_symbol(
            getattr(contract, "localSymbol", None)
        )
        contract_id = getattr(contract, "conId", None)
        interval_token, _, start_ts, end_ts = _resolve_bar_interval_metadata(
            timeframe=timeframe,
            bar_size=bar_size,
            timestamp=bar_payload.get("timestamp"),
        )
        if interval_token:
            bar_payload.setdefault("interval", interval_token)
            bar_payload.setdefault("timeframe", timeframe)
            if start_ts is not None:
                bar_payload.setdefault("start", start_ts)
            if end_ts is not None:
                bar_payload.setdefault("end", end_ts)
            bar_payload.setdefault(
                "is_closed",
                bool(end_ts is not None and end_ts <= datetime.now(UTC)),
            )
        if interval_token is None:
            LOGGER.warning(
                "Bar update missing interval metadata",
                extra={
                    "event": "market_data.bar.interval_missing",
                    "subscription_id": handle.config.subscription_id,
                    "symbol": handle.config.symbol,
                    "timeframe": timeframe,
                    "bar_size": bar_size,
                },
            )
        payload = {
            "subscription_id": handle.config.subscription_id,
            "symbol": handle.config.symbol,
            "sec_type": handle.config.sec_type,
            "exchange": handle.config.exchange,
            "currency": handle.config.currency,
            "local_symbol": local_symbol,
            "contract_id": contract_id,
            "timeframe": timeframe,
            "interval": interval_token,
            "bar_size": bar_size,
            "duration": handle.config.resolved_bar_duration(self.settings),
            "bar": bar_payload,
            "is_snapshot": False,
            "metadata": metadata,
        }
        if "is_closed" in bar_payload:
            payload["is_closed"] = bar_payload["is_closed"]
        payload["price_scale"] = ctx.scale
        payload["price_scale_source"] = ctx.source
        return payload

    async def perpetual_risk_snapshot(
        self, instrument_id: str
    ) -> Mapping[str, Any]:
        """Refresh and return target-scoped mark/index/funding risk inputs."""

        normalized = str(instrument_id or "").strip()
        if not normalized:
            raise PerpetualMarketDataError("perpetual instrument is required")
        client = await self._ensure_ib_client()
        metadata_method = getattr(client, "market_metadata_v2", None)
        objects_method = getattr(client, "market_data_objects_v1", None)
        if not callable(metadata_method) or not callable(objects_method):
            raise PerpetualMarketDataError(
                "Broker Runner does not expose perpetual market-data contracts"
            )
        manifest = self._broker_manifest_cache
        if manifest is None:
            getter = getattr(client, "get_manifest", None)
            if not callable(getter):
                raise PerpetualMarketDataError("Broker manifest is unavailable")
            manifest = await getter()
            self._broker_manifest_cache = manifest
        capabilities = manifest.get("capabilities")
        assets = capabilities.get("asset_classes", ()) if isinstance(capabilities, Mapping) else ()
        streams = capabilities.get("market_data_streams", ()) if isinstance(capabilities, Mapping) else ()
        if "CRYPTO_PERPETUAL" not in assets or not {"mark", "index", "funding"}.issubset(streams):
            raise PerpetualMarketDataError("active Broker Runner lacks perpetual market-data capabilities")
        native = capabilities.get("native") if isinstance(capabilities, Mapping) else None
        execution_targets = native.get("executionTargets") if isinstance(native, Mapping) else None
        market_targets = native.get("marketDataTargets") if isinstance(native, Mapping) else None
        execution_target = (
            execution_targets.get("CRYPTO_PERPETUAL")
            if isinstance(execution_targets, Mapping)
            else None
        )
        market_target = (
            market_targets.get("CRYPTO_PERPETUAL")
            if isinstance(market_targets, Mapping)
            else None
        )
        if not execution_target or not market_target:
            raise PerpetualMarketDataError("perpetual targets are unavailable")
        metadata_rows = await metadata_method(execution_target)
        metadata = next(
            (
                item
                for item in metadata_rows
                if str(item.get("instrumentId") or "") == normalized
            ),
            None,
        )
        if metadata is None:
            raise PerpetualMarketDataError("perpetual metadata is unavailable")
        aliases = {
            field.alias or name
            for name, field in InstrumentRefV1.model_fields.items()
        }
        instrument = InstrumentRefV1.model_validate(
            {key: value for key, value in metadata.items() if key in aliases}
        )
        if instrument.asset_class != "CRYPTO_PERPETUAL":
            raise PerpetualMarketDataError("perpetual metadata asset class mismatch")
        sources = capabilities.get("market_data_sources")
        source = sources.get("CRYPTO_PERPETUAL") if isinstance(sources, Mapping) else None
        if not isinstance(source, str) or not source.strip():
            raise PerpetualMarketDataError("perpetual market-data source is unavailable")
        instrument_ids = frozenset(str(item["instrumentId"]) for item in metadata_rows
            if item.get("assetClass") == "CRYPTO_PERPETUAL" and item.get("instrumentId"))
        cache = self._perpetual_market_data
        if cache is None or cache.scope != (str(market_target), source, instrument_ids):
            cache = PerpetualMarketDataCache(target_id=market_target, source=source, instrument_ids=instrument_ids)
            self._perpetual_market_data = cache
        cache.ingest(await objects_method(market_target))
        return cache.snapshot(instrument=instrument)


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
        # TWS accepts at most 12 calendar months. A 365-day backfill chunk
        # used to become the unsupported 13 M. Use the supported year unit
        # beyond 12 months without shortening the requested history window.
        if months <= 12:
            return f"{months} M"
    years = math.ceil(total_seconds / (365 * 86400))
    return f"{years} Y"


def _historical_chunk_max_span(interval: timedelta) -> timedelta:
    if interval <= timedelta(minutes=1):
        return timedelta(days=30)
    if interval <= timedelta(minutes=5):
        return timedelta(days=90)
    if interval <= timedelta(hours=1):
        return timedelta(days=180)
    if interval <= timedelta(days=1):
        return timedelta(days=365)
    return timedelta(days=730)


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


def _ib_timezone_alias(name: str) -> str:
    key = name.strip()
    mapping = {
        "America/New_York": "US/Eastern",
        "America/Chicago": "US/Central",
        "America/Denver": "US/Mountain",
        "America/Los_Angeles": "US/Pacific",
        "UTC": "UTC",
        "GMT": "UTC",
    }
    return mapping.get(key, key)


def _normalize_ib_timezone(value: str | tzinfo | None) -> tuple[str, tzinfo]:
    if isinstance(value, str):
        text = value.strip()
        if text:
            try:
                tz = ZoneInfo(text)
            except Exception:
                return ("UTC", UTC)
            alias = _ib_timezone_alias(text)
            if alias.startswith("US/") or alias == "UTC":
                return (alias, tz)
            return ("UTC", UTC)
    if isinstance(value, tzinfo):
        tz = value
        name = getattr(tz, "key", None)
        if not isinstance(name, str) or not name:
            name = tz.tzname(None) or "UTC"
        alias = _ib_timezone_alias(name)
        if alias.startswith("US/") or alias == "UTC":
            return (alias, tz)
        return ("UTC", UTC)
    local = datetime.now().astimezone().tzinfo or UTC
    local_name = getattr(local, "key", None)
    if not isinstance(local_name, str) or not local_name:
        local_name = "UTC"
    alias = _ib_timezone_alias(local_name)
    if alias.startswith("US/") or alias == "UTC":
        return (alias, local)
    return ("UTC", UTC)


def _format_broker_timestamp(value: datetime, tz: str | tzinfo | None = None) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    if tz is None:
        return value.astimezone(UTC).isoformat()
    _suffix, target_tz = _normalize_ib_timezone(tz)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(target_tz).isoformat()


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
    raw_unit = match.group("unit")
    if raw_unit == "M":
        return timedelta(days=value * 30)
    if raw_unit == "Y":
        return timedelta(days=value * 365)
    unit_key = raw_unit.lower()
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
        "mth": 2592000,
        "mon": 2592000,
        "month": 2592000,
        "months": 2592000,
        "y": 31536000,
        "yr": 31536000,
        "year": 31536000,
        "years": 31536000,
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


def _live_bar_stream_duration(timeframe: str) -> str:
    interval = _timeframe_interval(timeframe)
    if interval <= timedelta(seconds=1):
        # IB 1-second keep-up-to-date streams become fragile when bootstrapped
        # with a day-sized window. Keep the warmup range intentionally small.
        return "1800 S"
    if interval <= timedelta(hours=1):
        window = max(interval * 3, timedelta(days=1))
    elif interval <= timedelta(days=1):
        window = max(interval * 3, timedelta(days=14))
    elif interval <= timedelta(weeks=1):
        window = max(interval * 3, timedelta(days=90))
    else:
        window = max(interval * 3, timedelta(days=365))
    end = datetime.now(UTC)
    start = end - window
    return _duration_from_bounds(start, end)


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
    if interval > timedelta(0):
        grace = min(timedelta(seconds=60), max(timedelta(seconds=5), interval * 0.1))
        tolerance = interval + grace
    else:
        tolerance = timedelta(seconds=2)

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
    timeframe: str | None,
    sec_type: str | None,
    exchange: str | None,
    currency: str | None,
    local_symbol: str | None,
) -> bool:
    if config.symbol.upper() != symbol:
        # Previously qualified pair subscriptions may have been stored under
        # the broker base symbol (BTC) instead of the requested pair (BTCUSD).
        # Match only the explicit native asset class and quote currency; never
        # strip arbitrary suffixes or map equities/futures to a different asset.
        if not (
            config.sec_type in {"CASH", "FX", "CRYPTO"}
            and config.currency
            and symbol == config.symbol.upper() + config.currency.upper()
        ):
            return False
    if sec_type is not None and config.sec_type != sec_type:
        return False
    if exchange is not None and (config.exchange or None) != exchange:
        return False
    if currency is not None and (config.currency or None) != currency:
        return False
    if (
        local_symbol is not None
        and (config.local_symbol.upper() if config.local_symbol else None) != local_symbol
    ):
        return False
    if timeframe is not None:
        config_timeframe = _coerce_supported_bar_timeframe(config.bar_timeframe)
        if config_timeframe != timeframe:
            return False
    return True


def _format_not_found_message(
    symbol: str,
    timeframe: str | None,
    sec_type: str | None,
    exchange: str | None,
    currency: str | None,
    local_symbol: str | None,
) -> str:
    qualifiers = _format_qualifiers(sec_type, exchange, currency, local_symbol)
    timeframe_hint = f" timeframe={timeframe}" if timeframe else ""
    if qualifiers:
        return f"No subscription matches symbol {symbol}{timeframe_hint}{qualifiers}"
    return f"No subscription matches symbol {symbol}{timeframe_hint}"


def _format_ambiguous_message(
    symbol: str,
    timeframe: str | None,
    sec_type: str | None,
    exchange: str | None,
    currency: str | None,
    local_symbol: str | None,
    matches: list[str],
) -> str:
    qualifiers = _format_qualifiers(sec_type, exchange, currency, local_symbol)
    timeframe_hint = f" timeframe={timeframe}" if timeframe else ""
    hint = ", ".join(sorted(matches))
    if qualifiers:
        return (
            f"Multiple subscriptions match symbol {symbol}{timeframe_hint}{qualifiers}; "
            "please specify timeframe/exchange/currency/local_symbol. Matches: "
            f"{hint}"
        )
    return (
        f"Multiple subscriptions match symbol {symbol}{timeframe_hint}; "
        "please specify timeframe/exchange/currency/local_symbol. Matches: "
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
async def _resolve_async_iterator(value: Any) -> Any:
    """Normalize a stream provider that may be an awaitable or an async iterator.

    Some client implementations return an awaitable that resolves to an async iterator,
    while test doubles may return an async generator directly. This helper provides a
    unified interface so callers can consistently pass an async iterator into aclosing.
    """
    if inspect.isawaitable(value):
        return await value
    return value


async def _close_async_iterator(value: Any) -> None:
    """Best-effort async iterator cleanup for long-lived IB streams.

    Stream tasks are often cancelled while the underlying async generator is
    blocked awaiting broker data. Calling ``aclose()`` at that exact moment can
    raise ``RuntimeError: aclose(): asynchronous generator is already running``.
    Suppress that specific shutdown race so stream restarts do not poison the
    subscription service.
    """

    close = getattr(value, "aclose", None)
    if not callable(close):
        return
    try:
        await close()
    except RuntimeError as exc:
        if "asynchronous generator is already running" not in str(exc):
            raise
        LOGGER.debug("Suppressed async iterator close race", exc_info=True)


def _safe_current_task() -> asyncio.Task[Any] | None:
    """Return the current asyncio task without exploding during loop teardown."""

    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


