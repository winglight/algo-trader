"""Historical market data API routes."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import json
import logging
import time
from datetime import UTC, datetime, timedelta
import html
import re
from typing import Any, Mapping, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from ati_shared_sdk.common.market_data import (
    aggregate_records,
    ensure_utc_datetime,
    floor_timestamp,
    normalize_interval_token,
    resolve_interval_spec,
)
from ati_shared_sdk.common.market_hours import is_market_open, next_market_open
from ati_shared_sdk.common.broker.contracts import ContractParams, IBError, INDEX_FUTURE_SYMBOLS
from src.market_data.config import _coerce_supported_bar_timeframe
from src.market_data.query import MarketDataQueryError, MarketDataQueryService
from src.market_data.service import (
    MarketDataService,
    MarketDataServiceError,
    SymbolSubscriptionError,
)
from src.market_data.perpetual import PerpetualMarketDataError

router = APIRouter(prefix="/market", tags=["market-data"])
LOGGER = logging.getLogger(__name__)


@router.get("/perpetual/risk-snapshot")
async def perpetual_risk_snapshot(
    request: Request, instrument_id: str = Query(alias="instrumentId")
) -> Mapping[str, Any]:
    service = getattr(request.app.state, "market_data_service", None)
    method = getattr(service, "perpetual_risk_snapshot", None)
    if not callable(method):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Perpetual market-data service is unavailable",
        )
    try:
        return await method(instrument_id)
    except PerpetualMarketDataError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

_IB_NEWS_TIMEOUT_SECONDS = 20.0
_IB_NEWS_ARTICLE_TIMEOUT_SECONDS = 5.0
_IB_NEWS_ARTICLE_CONCURRENCY = 8
_IB_NEWS_RECENT_HOURS = 24.0
_IB_NEWS_PROXY_SYMBOLS: dict[str, tuple[str, ...]] = {
    "NQ": ("QQQ",),
    "MNQ": ("QQQ",),
    "ES": ("SPY",),
    "MES": ("SPY",),
    "RTY": ("IWM",),
    "M2K": ("IWM",),
    "YM": ("DIA",),
    "MYM": ("DIA",),
}
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
_IB_NEWS_PROVIDER_PRIORITY: tuple[str, ...] = (
    "DJ-N",
    "BRFG",
    "DJNL",
    "DJ-RTA",
    "DJ-RTE",
    "DJ-RTG",
    "DJ-RTPRO",
    "BRFUPDN",
)


def _is_default_index_future_root_symbol(symbol: str) -> bool:
    return str(symbol or "").strip().upper() in INDEX_FUTURE_SYMBOLS


def _get_query_service(request: Request) -> MarketDataQueryService:
    service = getattr(request.app.state, "market_data_query", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data query service unavailable",
        )
    return service


def _get_historical_provider(request: Request):
    resources = getattr(request.app.state, "resources", None)
    if resources is None:
        return None
    return getattr(resources, "provider", None)


async def _broker_adapter_is_simulated(request: Request) -> bool:
    service = getattr(request.app.state, "market_data_service", None)
    checker = getattr(service, "_broker_adapter_is_simulated", None)
    if not callable(checker):
        return False
    try:
        return bool(await checker())
    except Exception:
        return False


def _get_default_timeframe(request: Request) -> str:
    settings = getattr(request.app.state, "settings", None)
    return getattr(settings, "default_timeframe", "bar_1s")


def _coerce_query_timeframe(value: str | None, default: str) -> str:
    raw = value or default
    coerced = _coerce_supported_bar_timeframe(raw)
    if coerced:
        return coerced
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Unsupported timeframe: {raw}",
    )


_FALLBACK_REASONS = {
    "cache_miss",
    "dataset_missing",
    "dataset_empty",
    "window_empty",
    "index_out_of_date",
}

_IB_BACKOFF_MAX_SECONDS = 300.0
_IB_HISTORICAL_TIMEOUT_SECONDS = 45.0
_IB_BACKOFF_INITIAL_SECONDS = 5.0
_IB_HISTORICAL_BACKOFFS: dict[tuple[str, str], dict[str, float]] = {}
_IB_HISTORICAL_BACKFILL_TASKS: dict[tuple[str, str], asyncio.Task[None]] = {}
_IB_HISTORICAL_BACKFILL_PENDING: dict[
    tuple[str, str], list[tuple[datetime, datetime, str | None]]
] = {}
_IB_HISTORICAL_BACKFILL_RETRY_STATE: dict[
    tuple[str, str], dict[str, float | int | bool]
] = {}
_IB_HISTORICAL_RESULT_TTL_SECONDS = 15.0
_IB_HISTORICAL_INFLIGHT: dict[
    tuple[str, str, str | None, str | None, str | None],
    asyncio.Task["_IBHistoricalFetchResult"],
] = {}
_IB_HISTORICAL_RESULT_CACHE: dict[
    tuple[str, str, str | None, str | None, str | None],
    tuple[float, "_IBHistoricalFetchResult"],
] = {}
_IB_HISTORICAL_FETCH_LOCK = asyncio.Lock()
_IB_HISTORICAL_SYMBOL_TIMEFRAME_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}
_IB_HISTORICAL_BACKFILL_MAX_ATTEMPTS = 3
_IB_HISTORICAL_BACKFILL_BASE_DELAY_SECONDS = 5.0


@dataclass(slots=True)
class _IBHistoricalFetchResult:
    items: list[dict[str, Any]]
    timed_out: bool = False


def _historical_backoff_key(symbol: str, timeframe: str) -> tuple[str, str]:
    return (
        str(symbol or "").strip().upper(),
        str(timeframe or "").strip().lower(),
    )


def _ib_historical_symbol_timeframe_lock(
    symbol: str,
    timeframe: str,
) -> asyncio.Lock:
    key = _historical_backoff_key(symbol, timeframe)
    lock = _IB_HISTORICAL_SYMBOL_TIMEFRAME_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _IB_HISTORICAL_SYMBOL_TIMEFRAME_LOCKS[key] = lock
    return lock


def _ib_historical_request_key(
    *,
    symbol: str,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
    timezone: str | None,
) -> tuple[str, str, str | None, str | None, str | None]:
    return (
        str(symbol or "").strip().upper(),
        str(timeframe or "").strip().lower(),
        start.isoformat() if isinstance(start, datetime) else None,
        end.isoformat() if isinstance(end, datetime) else None,
        str(timezone).strip() or None if timezone is not None else None,
    )


def _clone_ib_historical_result(
    result: "_IBHistoricalFetchResult",
) -> "_IBHistoricalFetchResult":
    return _IBHistoricalFetchResult(
        items=[dict(item) for item in result.items],
        timed_out=bool(result.timed_out),
    )


def _historical_backoff_state(symbol: str, timeframe: str) -> dict[str, float]:
    key = _historical_backoff_key(symbol, timeframe)
    state = _IB_HISTORICAL_BACKOFFS.get(key)
    if state is None:
        state = {
            "delay_seconds": _IB_BACKOFF_INITIAL_SECONDS,
            "next_allowed": 0.0,
        }
        _IB_HISTORICAL_BACKOFFS[key] = state
    return state


def _historical_backoff_next_allowed(symbol: str, timeframe: str) -> float:
    state = _historical_backoff_state(symbol, timeframe)
    return float(state.get("next_allowed", 0.0) or 0.0)


def _reset_historical_backoff(symbol: str, timeframe: str) -> None:
    state = _historical_backoff_state(symbol, timeframe)
    state["delay_seconds"] = _IB_BACKOFF_INITIAL_SECONDS
    state["next_allowed"] = 0.0


def _advance_historical_backoff(
    symbol: str,
    timeframe: str,
    *,
    now_mono: float,
) -> float:
    state = _historical_backoff_state(symbol, timeframe)
    current_delay = float(state.get("delay_seconds", _IB_BACKOFF_INITIAL_SECONDS) or _IB_BACKOFF_INITIAL_SECONDS)
    next_delay = min(
        _IB_BACKOFF_MAX_SECONDS,
        max(_IB_BACKOFF_INITIAL_SECONDS, current_delay * 2.0),
    )
    state["delay_seconds"] = next_delay
    state["next_allowed"] = now_mono + next_delay
    return next_delay


def _get_market_service(request: Request) -> MarketDataService | None:
    service = getattr(request.app.state, "market_data_service", None)
    return service


def _clean_news_html(value: str) -> str:
    text = html.unescape(str(value or ""))
    text = _HTML_TAG_PATTERN.sub(" ", text)
    return " ".join(text.split()).strip()


def _parse_ib_news_timestamp(value: object) -> str | None:
    if isinstance(value, datetime):
        timestamp = value if value.tzinfo else value.replace(tzinfo=UTC)
        return timestamp.astimezone(UTC).isoformat()
    token = str(value or "").strip()
    if not token:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y%m%d  %H:%M:%S"):
        try:
            parsed = datetime.strptime(token, fmt).replace(tzinfo=UTC)
            return parsed.isoformat()
        except ValueError:
            continue
    return token


def _is_recent_ib_news(published_at: str | None) -> bool:
    if not published_at:
        return False
    try:
        parsed = datetime.fromisoformat(str(published_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    else:
        parsed = parsed.astimezone(UTC)
    cutoff = datetime.now(UTC) - timedelta(hours=_IB_NEWS_RECENT_HOURS)
    return parsed >= cutoff


def _normalize_headline(value: object) -> str:
    token = str(value or "").strip()
    if not token:
        return ""
    cleaned = re.sub(r"^\{[^}]+\}", "", token).strip()
    return cleaned or token


def _order_ib_news_providers(providers: Sequence[str]) -> list[str]:
    tokens = [str(item).strip().upper() for item in providers if str(item).strip()]
    seen: set[str] = set()
    ordered: list[str] = []
    for code in _IB_NEWS_PROVIDER_PRIORITY:
        if code in tokens and code not in seen:
            ordered.append(code)
            seen.add(code)
    for code in tokens:
        if code not in seen:
            ordered.append(code)
            seen.add(code)
    return ordered


def _build_news_contract_params(symbol: str) -> list[ContractParams]:
    token = str(symbol or "").strip().upper()
    if not token:
        return []
    params: list[ContractParams] = []
    for proxy_symbol in _IB_NEWS_PROXY_SYMBOLS.get(token, ()):
        params.append(
            ContractParams(
                symbol=proxy_symbol,
                sec_type="STK",
                exchange="SMART",
                currency="USD",
            )
        )
    params.append(
        ContractParams(
            symbol=token,
            sec_type="STK",
            exchange="SMART",
            currency="USD",
        )
    )
    params.append(
        ContractParams(
            symbol=token,
            sec_type="FUT",
            exchange="CME",
            currency="USD",
        )
    )
    unique: list[ContractParams] = []
    seen: set[tuple[str, str, str, str]] = set()
    for entry in params:
        key = (
            str(entry.symbol).strip().upper(),
            str(entry.sec_type).strip().upper(),
            str(entry.exchange).strip().upper(),
            str(entry.currency).strip().upper(),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(entry)
    return unique


async def _resolve_ib_news_contracts(
    market_service: MarketDataService,
    *,
    symbol: str,
) -> list[dict[str, Any]]:
    client = await market_service._ensure_ib_client()
    resolved: list[dict[str, Any]] = []
    for params in _build_news_contract_params(symbol):
        try:
            contract = market_service._contract_factory.build(params).contract
            qualified = await asyncio.wait_for(
                client.qualify_contract(contract),
                timeout=_IB_NEWS_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            LOGGER.info(
                "Failed to qualify IB news contract",
                extra={
                    "symbol": symbol,
                    "candidate_symbol": params.symbol,
                    "sec_type": params.sec_type,
                    "exchange": params.exchange,
                    "error": str(exc),
                },
            )
            continue
        resolved.append(
            {
                "symbol": str(params.symbol).strip().upper(),
                "sec_type": str(params.sec_type).strip().upper(),
                "exchange": str(params.exchange).strip().upper(),
                "con_id": getattr(qualified, "conId", None),
                "local_symbol": getattr(qualified, "localSymbol", None),
            }
        )
    return resolved


async def _fetch_ib_news_items(
    market_service: MarketDataService,
    *,
    symbol: str,
    providers: Sequence[str],
    limit: int,
    published_before: datetime | None = None,
) -> dict[str, Any]:
    client = await market_service._ensure_ib_client()
    ib = await client.ensure_connected()
    available_providers = await asyncio.wait_for(
        ib.reqNewsProvidersAsync(),
        timeout=_IB_NEWS_TIMEOUT_SECONDS,
    )
    available_codes = [
        str(getattr(item, "code", "") or "").strip().upper()
        for item in available_providers
        if str(getattr(item, "code", "") or "").strip()
    ]
    requested_codes = [
        code
        for code in (str(item).strip().upper() for item in providers)
        if code and code in available_codes
    ]
    provider_codes = _order_ib_news_providers(requested_codes or available_codes)
    contracts = await _resolve_ib_news_contracts(market_service, symbol=symbol)

    items: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    seen: set[str] = set()

    for contract in contracts:
        con_id = int(contract.get("con_id") or 0)
        if con_id <= 0:
            continue
        for provider_code in provider_codes:
            if len(items) >= limit:
                break
            provider_list = provider_code
            started = time.monotonic()
            status_value = "ok"
            try:
                headlines = await asyncio.wait_for(
                    ib.reqHistoricalNewsAsync(
                        con_id,
                        provider_list,
                        "",
                        _format_ib_news_end_time(published_before),
                        max(limit, 10),
                    ),
                    timeout=_IB_NEWS_TIMEOUT_SECONDS,
                )
                headlines = headlines or []
            except Exception as exc:
                headlines = []
                status_value = exc.__class__.__name__
                LOGGER.info(
                    "IB historical news batch failed",
                    extra={
                        "symbol": symbol,
                        "providers": provider_list,
                        "con_id": con_id,
                        "error": str(exc),
                    },
                )
            traces.append(
                {
                    "symbol": symbol,
                    "contract_symbol": contract.get("symbol"),
                    "con_id": con_id,
                    "providers": [provider_code],
                    "latency_ms": round((time.monotonic() - started) * 1000.0, 3),
                    "status": status_value if headlines else ("empty" if status_value == "ok" else status_value),
                    "item_count": len(headlines),
                }
            )
            remaining = max(limit - len(items), 0)
            if not headlines or remaining <= 0:
                continue
            article_payloads = await _fetch_ib_news_articles(
                ib,
                symbol=symbol,
                contract=contract,
                headlines=headlines[:remaining],
                concurrency=_IB_NEWS_ARTICLE_CONCURRENCY,
            )
            for payload in article_payloads:
                if not _is_recent_ib_news(str(payload.get("published_at") or "")):
                    continue
                dedupe_key = f"{payload['provider']}|{payload['article_id']}"
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                items.append(payload)
                if len(items) >= limit:
                    break
        if len(items) >= limit:
            break

    items.sort(key=lambda entry: str(entry.get("published_at") or ""), reverse=True)
    provider_results = _summarize_ib_provider_results(traces)
    empty_reason = None
    if not items:
        if any(int(entry.get("headline_count") or 0) > 0 for entry in provider_results):
            empty_reason = "providers_returned_only_stale_or_bodyless_news"
        else:
            empty_reason = "no_recent_provider_results"
    return {
        "symbol": symbol,
        "providers": available_codes,
        "selected_providers": provider_codes,
        "contracts": contracts,
        "items": items[:limit],
        "traces": traces,
        "provider_results": provider_results,
        "recent_cutoff": (datetime.now(UTC) - timedelta(hours=_IB_NEWS_RECENT_HOURS)).isoformat(),
        "empty_reason": empty_reason,
        "published_before": published_before.astimezone(UTC).isoformat() if isinstance(published_before, datetime) else None,
    }


def _format_ib_news_end_time(value: datetime | None) -> str:
    if not isinstance(value, datetime):
        return ""
    normalized = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    return normalized.strftime("%Y%m%d %H:%M:%S UTC")


def _summarize_ib_provider_results(traces: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    summary: dict[tuple[str, int], dict[str, Any]] = {}
    for trace in traces:
        providers = trace.get("providers")
        provider = str(providers[0] if isinstance(providers, Sequence) and providers else trace.get("provider") or "").strip().upper()
        con_id = int(trace.get("con_id") or 0)
        key = (provider, con_id)
        entry = summary.setdefault(
            key,
            {
                "provider": provider or None,
                "con_id": con_id or None,
                "contract_symbol": trace.get("contract_symbol"),
                "headline_count": 0,
                "statuses": [],
                "latency_ms": 0.0,
            },
        )
        entry["headline_count"] = max(int(entry["headline_count"]), int(trace.get("item_count") or 0))
        entry["latency_ms"] = max(float(entry["latency_ms"]), float(trace.get("latency_ms") or 0.0))
        status_value = str(trace.get("status") or "").strip()
        if status_value and status_value not in entry["statuses"]:
            entry["statuses"].append(status_value)
    return list(summary.values())


def _parse_published_before(value: datetime | None) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def _fetch_ib_news_articles(
    ib,
    *,
    symbol: str,
    contract: Mapping[str, Any],
    headlines: Sequence[Any],
    concurrency: int,
) -> list[dict[str, Any]]:
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def _fetch_one(headline: Any) -> dict[str, Any]:
        provider_code = str(getattr(headline, "providerCode", "") or "").strip().upper()
        article_id = str(getattr(headline, "articleId", "") or "").strip()
        article_text = ""
        if provider_code and article_id:
            try:
                async with semaphore:
                    article = await asyncio.wait_for(
                        ib.reqNewsArticleAsync(provider_code, article_id),
                        timeout=_IB_NEWS_ARTICLE_TIMEOUT_SECONDS,
                    )
                article_text = _clean_news_html(
                    getattr(article, "articleText", "")
                    or getattr(article, "text", "")
                    or ""
                )
            except Exception as exc:
                LOGGER.info(
                    "IB news article fetch failed",
                    extra={
                        "symbol": symbol,
                        "provider": provider_code,
                        "article_id": article_id,
                        "error": str(exc),
                    },
                )
        return {
            "provider": provider_code,
            "article_id": article_id,
            "contract_symbol": contract.get("symbol"),
            "contract_type": contract.get("sec_type"),
            "con_id": int(contract.get("con_id") or 0),
            "title": _normalize_headline(getattr(headline, "headline", "")),
            "published_at": _parse_ib_news_timestamp(getattr(headline, "time", None)),
            "content": article_text or None,
            "symbols": [symbol],
            "source": f"IB-{provider_code}" if provider_code else "IB",
        }

    results = await asyncio.gather(*[_fetch_one(headline) for headline in headlines], return_exceptions=False)
    return [item for item in results if str(item.get("title") or "").strip()]


def _detect_option_capabilities(service: MarketDataService | None) -> dict[str, Any]:
    contract_support = False
    option_chain_support = False
    greeks_snapshot_support = False
    missing: list[str] = []
    notes: list[str] = []

    contract_factory = getattr(service, "_contract_factory", None) if service is not None else None
    if contract_factory is not None and callable(getattr(contract_factory, "build", None)):
        contract_support = True
    else:
        missing.append("contract_factory")

    ib_factory = getattr(service, "_ib_client_factory", None) if service is not None else None
    ib_client = getattr(service, "_ib_client", None) if service is not None else None
    candidate = ib_client
    if candidate is None and callable(ib_factory):
        try:
            candidate = ib_factory()
        except Exception:
            candidate = None

    if candidate is not None:
        option_chain_support = any(
            callable(getattr(candidate, name, None))
            for name in ("request_option_chain", "get_option_chain", "request_option_parameters")
        )
        greeks_snapshot_support = any(
            callable(getattr(candidate, name, None))
            for name in ("request_option_snapshot", "request_option_greeks")
        )
    if not option_chain_support:
        missing.append("option_chain_query")
        notes.append(
            "当前 IB 包装层尚未提供标准化的期权链查询接口；需要先在 market_data/ib 层补齐 secdef + chain + greeks 查询。"
        )
    if not greeks_snapshot_support:
        missing.append("greeks_snapshot")
        notes.append(
            "当前系统没有统一的期权 Greeks 快照接口，gamma/risk-reward 步骤还不能在 market_data 服务中完整落地。"
        )

    readiness = "ready"
    if not contract_support:
        readiness = "blocked"
    elif missing:
        readiness = "partial"

    return {
        "available": contract_support,
        "contract_support": contract_support,
        "option_chain_support": option_chain_support,
        "greeks_snapshot_support": greeks_snapshot_support,
        "readiness": readiness,
        "missing_capabilities": missing,
        "notes": notes,
    }


def _resolve_ib_timeout(market_service: MarketDataService) -> float:
    settings = getattr(market_service, "settings", None)
    timeout = float(getattr(settings, "ib_historical_timeout_seconds", 0.0) or 0.0)
    if timeout <= 0:
        timeout = float(getattr(settings, "ib_connection_timeout", 0.0) or 0.0)
    if timeout <= 0:
        timeout = _IB_HISTORICAL_TIMEOUT_SECONDS
    return max(1.0, timeout)


async def _fetch_ib_bars(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
    timezone: str | None = None,
) -> _IBHistoricalFetchResult:
    request_key = _ib_historical_request_key(
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        timezone=timezone,
    )
    now_mono = time.monotonic()
    task: asyncio.Task[_IBHistoricalFetchResult] | None = None
    should_await_existing = False
    async with _IB_HISTORICAL_FETCH_LOCK:
        cached_entry = _IB_HISTORICAL_RESULT_CACHE.get(request_key)
        if cached_entry is not None:
            cached_at, cached_result = cached_entry
            if now_mono - cached_at <= _IB_HISTORICAL_RESULT_TTL_SECONDS:
                return _clone_ib_historical_result(cached_result)
            _IB_HISTORICAL_RESULT_CACHE.pop(request_key, None)
        existing_task = _IB_HISTORICAL_INFLIGHT.get(request_key)
        if existing_task is not None and not existing_task.done():
            task = existing_task
            should_await_existing = True
        else:
            task = asyncio.create_task(
                _fetch_ib_bars_uncached(
                    request,
                    symbol=symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                    timezone=timezone,
                )
            )
            _IB_HISTORICAL_INFLIGHT[request_key] = task
    assert task is not None
    if should_await_existing:
        return _clone_ib_historical_result(await asyncio.shield(task))
    try:
        result = await asyncio.shield(task)
    finally:
        async with _IB_HISTORICAL_FETCH_LOCK:
            current = _IB_HISTORICAL_INFLIGHT.get(request_key)
            if current is task:
                _IB_HISTORICAL_INFLIGHT.pop(request_key, None)
            if task.done() and not task.cancelled():
                with contextlib.suppress(Exception):
                    completed = task.result()
                    _IB_HISTORICAL_RESULT_CACHE[request_key] = (
                        time.monotonic(),
                        _clone_ib_historical_result(completed),
                    )
    return _clone_ib_historical_result(result)


async def _fetch_ib_bars_uncached(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
    timezone: str | None = None,
) -> _IBHistoricalFetchResult:
    now_mono = time.monotonic()
    next_allowed = _historical_backoff_next_allowed(symbol, timeframe)
    if now_mono < next_allowed:
        LOGGER.info(
            "IB historical backoff active; skipping request",
            extra={
                "symbol": symbol,
                "timeframe": timeframe,
                "start": start,
                "end": end,
                "next_allowed_in_seconds": round(next_allowed - now_mono, 3),
            },
        )
        return _IBHistoricalFetchResult(items=[])
    market_service = _get_market_service(request)
    if market_service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service unavailable",
        )
    timeout_seconds = _resolve_ib_timeout(market_service)
    start_mono = time.monotonic()
    LOGGER.info(
        "IB historical request starting",
        extra={
            "symbol": symbol,
            "timeframe": timeframe,
            "start": start,
            "end": end,
            "timeout_seconds": timeout_seconds,
        },
    )
    request_lock = _ib_historical_symbol_timeframe_lock(symbol, timeframe)
    if request_lock.locked():
        LOGGER.info(
            "IB historical request waiting for symbol/timeframe lock",
            extra={
                "symbol": symbol,
                "timeframe": timeframe,
                "start": start,
                "end": end,
            },
        )
    try:
        async with request_lock:
            items = await asyncio.wait_for(
                market_service.fetch_direct_bars(
                    symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                    timezone=timezone,
                    use_rth=False,
                ),
                timeout=timeout_seconds,
            )
        _reset_historical_backoff(symbol, timeframe)
        LOGGER.info(
            "IB historical request completed",
            extra={
                "symbol": symbol,
                "timeframe": timeframe,
                "start": start,
                "end": end,
                "elapsed_seconds": round(time.monotonic() - start_mono, 3),
                "items": len(items),
            },
        )
        return _IBHistoricalFetchResult(items=items)
    except TypeError:
        async with request_lock:
            items = await asyncio.wait_for(
                market_service.fetch_direct_bars(
                    symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                    use_rth=False,
                ),
                timeout=timeout_seconds,
            )
        _reset_historical_backoff(symbol, timeframe)
        LOGGER.info(
            "IB historical request completed",
            extra={
                "symbol": symbol,
                "timeframe": timeframe,
                "start": start,
                "end": end,
                "elapsed_seconds": round(time.monotonic() - start_mono, 3),
                "items": len(items),
            },
        )
        return _IBHistoricalFetchResult(items=items)
    except asyncio.TimeoutError:
        _advance_historical_backoff(symbol, timeframe, now_mono=now_mono)
        LOGGER.warning(
            "IB historical request timed out",
            extra={
                "symbol": symbol,
                "timeframe": timeframe,
                "start": start,
                "end": end,
                "timeout_seconds": timeout_seconds,
            },
        )
        return _IBHistoricalFetchResult(items=[], timed_out=True)
    except MarketDataServiceError as exc:
        cause = exc.__cause__
        if isinstance(cause, SymbolSubscriptionError):
            LOGGER.warning(
                "IB historical request failed due to missing subscription config",
                extra={
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "start": start,
                    "end": end,
                    "error": str(exc),
                },
            )
            return _IBHistoricalFetchResult(items=[])
        next_delay = _advance_historical_backoff(symbol, timeframe, now_mono=now_mono)
        LOGGER.warning(
            "IB historical request failed",
            extra={
                "symbol": symbol,
                "timeframe": timeframe,
                "start": start,
                "end": end,
                "error": str(exc),
                "next_allowed_in_seconds": round(next_delay, 3),
            },
        )
        # Falling back to Interactive Brokers is a best-effort attempt. When the
        # upstream request fails we should not surface a 503 response to the
        # client because the cached data pipeline can still return an empty
        # result set. Returning an empty list keeps the response successful and
        # allows the UI to render without blocking on IB availability.
        return _IBHistoricalFetchResult(items=[])
    except IBError as exc:
        next_delay = _advance_historical_backoff(symbol, timeframe, now_mono=now_mono)
        LOGGER.warning(
            "IB historical request failed",
            extra={
                "symbol": symbol,
                "timeframe": timeframe,
                "start": start,
                "end": end,
                "error": str(exc),
                "next_allowed_in_seconds": round(next_delay, 3),
            },
        )
        return _IBHistoricalFetchResult(items=[])
    except Exception as exc:
        if isinstance(exc, asyncio.CancelledError):
            raise
        next_delay = _advance_historical_backoff(symbol, timeframe, now_mono=now_mono)
        LOGGER.warning(
            "IB historical request failed",
            extra={
                "symbol": symbol,
                "timeframe": timeframe,
                "start": start,
                "end": end,
                "error": str(exc),
                "next_allowed_in_seconds": round(next_delay, 3),
            },
        )
        return _IBHistoricalFetchResult(items=[])


def _should_use_ib_fallback(exc: MarketDataQueryError) -> bool:
    return exc.status_code == status.HTTP_404_NOT_FOUND and exc.reason in _FALLBACK_REASONS


def _decorate_bar_records(
    records: Sequence[Mapping[str, Any]],
    *,
    timeframe: str,
) -> list[dict[str, Any]]:
    interval_token = normalize_interval_token(timeframe)
    interval_seconds: int | None = None
    if interval_token:
        with contextlib.suppress(ValueError):
            interval_seconds = resolve_interval_spec(interval_token).seconds

    decorated: list[dict[str, Any]] = []
    for item in records:
        record = dict(item)
        record.setdefault("timeframe", timeframe)
        if interval_token:
            record.setdefault("interval", interval_token)
        if interval_seconds:
            timestamp = _parse_record_timestamp(record)
            if timestamp is not None:
                bucket_start = floor_timestamp(timestamp, interval_seconds)
                if timestamp == bucket_start:
                    start_ts = bucket_start - timedelta(seconds=interval_seconds)
                    end_ts = bucket_start
                else:
                    start_ts = bucket_start
                    end_ts = bucket_start + timedelta(seconds=interval_seconds)
                record.setdefault("start", start_ts.isoformat())
                record.setdefault("end", end_ts.isoformat())
        decorated.append(record)
    return decorated


def _build_historical_response(
    *,
    symbol: str,
    timeframe: str,
    items: list[Mapping[str, Any]],
    start: datetime | None,
    end: datetime | None,
) -> dict[str, object]:
    timestamps: list[datetime] = []
    for record in items:
        parsed = _parse_record_timestamp(record)
        if parsed is not None:
            timestamps.append(parsed)
    if timestamps:
        timestamps.sort()
        start = timestamps[0]
        end = timestamps[-1]
    normalized_items = _decorate_bar_records(items, timeframe=timeframe)
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "interval": normalize_interval_token(timeframe),
        "count": len(normalized_items),
        "items": normalized_items,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }


async def _load_history_cache_records(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
) -> list[dict[str, Any]]:
    manager = getattr(request.app.state, "history_cache_manager", None)
    if manager is None:
        return []
    read_bars = getattr(manager, "read_bars", None)
    if read_bars is None:
        return []
    try:
        records = await read_bars(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
        )
    except Exception:
        LOGGER.exception(
            "Failed to read market history cache",
            extra={"symbol": symbol, "timeframe": timeframe},
        )
        return []
    return [dict(item) for item in records if isinstance(item, Mapping)]


def _historical_backfill_task_key(
    symbol: str,
    timeframe: str,
) -> tuple[str, str]:
    return (
        str(symbol or "").strip().upper(),
        str(timeframe or "").strip().lower(),
    )


def _backfill_retry_state(
    key: tuple[str, str],
) -> dict[str, float | int | bool]:
    state = _IB_HISTORICAL_BACKFILL_RETRY_STATE.get(key)
    if state is None:
        state = {
            "attempts": 0,
            "next_allowed": 0.0,
            "exhausted": False,
        }
        _IB_HISTORICAL_BACKFILL_RETRY_STATE[key] = state
    return state


def _reset_backfill_retry_state(key: tuple[str, str]) -> None:
    _IB_HISTORICAL_BACKFILL_RETRY_STATE.pop(key, None)


def _backfill_retry_delay_seconds(attempt: int) -> float:
    bounded_attempt = max(1, int(attempt))
    return _IB_HISTORICAL_BACKFILL_BASE_DELAY_SECONDS * (2.0 ** (bounded_attempt - 1))


def _is_non_trading_backfill_range(
    *,
    symbol: str,
    timeframe: str,
    start: datetime,
    end: datetime,
) -> bool:
    start_utc = ensure_utc_datetime(start)
    end_utc = ensure_utc_datetime(end)
    if start_utc is None or end_utc is None or end_utc <= start_utc:
        return False
    if is_market_open(start_utc, symbol=symbol):
        return False
    next_open = next_market_open(start_utc, symbol=symbol)
    if next_open.tzinfo is None:
        next_open = next_open.replace(tzinfo=UTC)
    next_open_utc = next_open.astimezone(UTC)
    return next_open_utc >= end_utc


def _detect_historical_gap_ranges(
    *,
    timeframe: str,
    items: Sequence[Mapping[str, Any]],
    request_start: datetime | None,
    request_end: datetime | None,
) -> list[tuple[datetime, datetime]]:
    if request_start is None or request_end is None:
        return []

    try:
        interval_seconds = max(resolve_interval_spec(timeframe.replace("bar_", "")).seconds, 1)
    except Exception:
        return []

    start_point = ensure_utc_datetime(request_start)
    end_point = ensure_utc_datetime(request_end)
    if start_point is None or end_point is None or end_point <= start_point:
        return []

    interval = timedelta(seconds=interval_seconds)
    tolerance = interval * 2
    timestamps = sorted(
        parsed
        for parsed in (_parse_record_timestamp(item) for item in items)
        if parsed is not None
    )
    if not timestamps:
        return [(start_point, end_point)]

    missing: list[tuple[datetime, datetime]] = []
    first = timestamps[0]
    if first - start_point > tolerance:
        missing.append((start_point, first))

    previous = first
    for current in timestamps[1:]:
        if current - previous > tolerance:
            missing.append((previous + interval, current))
        previous = current

    if end_point - timestamps[-1] > tolerance:
        missing.append((timestamps[-1] + interval, end_point))

    return [(start, end) for start, end in missing if end > start]


async def _run_historical_backfill_task(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
) -> None:
    key = _historical_backfill_task_key(symbol, timeframe)
    try:
        while True:
            pending = _IB_HISTORICAL_BACKFILL_PENDING.get(key) or []
            if not pending:
                return
            start, end, timezone = pending.pop(0)
            if pending:
                _IB_HISTORICAL_BACKFILL_PENDING[key] = pending
            else:
                _IB_HISTORICAL_BACKFILL_PENDING.pop(key, None)

            if _is_non_trading_backfill_range(
                symbol=symbol,
                timeframe=timeframe,
                start=start,
                end=end,
            ):
                LOGGER.info(
                    "Skipping historical backfill for non-trading range",
                    extra={
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                    },
                )
                continue

            attempt = 1
            while True:
                fetch_result = await _fetch_ib_bars(
                    request,
                    symbol=symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                    timezone=timezone,
                )
                if fetch_result.items:
                    await _cache_ib_historical_records(
                        request,
                        symbol=symbol,
                        timeframe=timeframe,
                        items=fetch_result.items,
                    )
                    LOGGER.info(
                        "Historical backfill task cached bars",
                        extra={
                            "symbol": symbol,
                            "timeframe": timeframe,
                            "start": start.isoformat(),
                            "end": end.isoformat(),
                            "items": len(fetch_result.items),
                            "attempt": attempt,
                        },
                    )
                    _reset_backfill_retry_state(key)
                    break
                if not fetch_result.timed_out:
                    LOGGER.info(
                        "Historical backfill task finished without new bars",
                        extra={
                            "symbol": symbol,
                            "timeframe": timeframe,
                            "start": start.isoformat(),
                            "end": end.isoformat(),
                            "timed_out": False,
                            "attempt": attempt,
                        },
                    )
                    _reset_backfill_retry_state(key)
                    break
                if attempt >= _IB_HISTORICAL_BACKFILL_MAX_ATTEMPTS:
                    state = _backfill_retry_state(key)
                    state["attempts"] = attempt
                    state["exhausted"] = True
                    state["next_allowed"] = time.monotonic() + _backfill_retry_delay_seconds(attempt)
                    LOGGER.warning(
                        "Historical backfill retries exhausted",
                        extra={
                            "symbol": symbol,
                            "timeframe": timeframe,
                            "start": start.isoformat(),
                            "end": end.isoformat(),
                            "attempts": attempt,
                        },
                    )
                    break
                delay_seconds = _backfill_retry_delay_seconds(attempt)
                state = _backfill_retry_state(key)
                state["attempts"] = attempt
                state["exhausted"] = False
                state["next_allowed"] = time.monotonic() + delay_seconds
                LOGGER.info(
                    "Historical backfill timed out; retry scheduled",
                    extra={
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                        "attempt": attempt,
                        "retry_in_seconds": round(delay_seconds, 3),
                    },
                )
                await asyncio.sleep(delay_seconds)
                attempt += 1
    except asyncio.CancelledError:
        raise
    except Exception:
        LOGGER.exception(
            "Historical backfill task failed",
            extra={
                "symbol": symbol,
                "timeframe": timeframe,
            },
        )
    finally:
        _IB_HISTORICAL_BACKFILL_TASKS.pop(key, None)
        if _IB_HISTORICAL_BACKFILL_PENDING.get(key):
            _IB_HISTORICAL_BACKFILL_TASKS[key] = asyncio.create_task(
                _run_historical_backfill_task(
                    request,
                    symbol=symbol,
                    timeframe=timeframe,
                ),
                name=f"market-historical-backfill-{key[0]}-{key[1]}",
            )


async def _schedule_historical_backfill_tasks(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    ranges: Sequence[tuple[datetime, datetime]],
    timezone: str | None = None,
) -> None:
    for start, end in ranges:
        start_utc = ensure_utc_datetime(start)
        end_utc = ensure_utc_datetime(end)
        if start_utc is None or end_utc is None or end_utc <= start_utc:
            continue
        if _is_non_trading_backfill_range(
            symbol=symbol,
            timeframe=timeframe,
            start=start_utc,
            end=end_utc,
        ):
            LOGGER.info(
                "Skipping historical backfill for non-trading range",
                extra={
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "start": start_utc.isoformat(),
                    "end": end_utc.isoformat(),
                },
            )
            continue
        key = _historical_backfill_task_key(symbol, timeframe)
        retry_state = _backfill_retry_state(key)
        if bool(retry_state.get("exhausted")):
            LOGGER.info(
                "Skipping historical backfill because retries are exhausted",
                extra={
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "start": start_utc.isoformat(),
                    "end": end_utc.isoformat(),
                    "attempts": int(retry_state.get("attempts", 0) or 0),
                },
            )
            continue
        next_allowed = float(retry_state.get("next_allowed", 0.0) or 0.0)
        if time.monotonic() < next_allowed:
            LOGGER.info(
                "Skipping historical backfill because retry backoff is active",
                extra={
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "start": start_utc.isoformat(),
                    "end": end_utc.isoformat(),
                    "next_allowed_in_seconds": round(next_allowed - time.monotonic(), 3),
                },
            )
            continue
        existing = _IB_HISTORICAL_BACKFILL_TASKS.get(key)
        pending = _IB_HISTORICAL_BACKFILL_PENDING.setdefault(key, [])
        if not any(
            pending_start == start_utc and pending_end == end_utc
            for pending_start, pending_end, _ in pending
        ):
            pending.append((start_utc, end_utc, timezone))
        if existing is not None and not existing.done():
            continue
        task = asyncio.create_task(
            _run_historical_backfill_task(
                request,
                symbol=symbol,
                timeframe=timeframe,
            ),
            name=f"market-historical-backfill-{key[0]}-{key[1]}",
        )
        _IB_HISTORICAL_BACKFILL_TASKS[key] = task


async def _historical_ib_fallback(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
    timezone: str | None = None,
) -> dict[str, object]:
    fetch_result = await _fetch_ib_bars(
        request,
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        timezone=timezone,
    )
    fallback_items = fetch_result.items
    if fetch_result.timed_out:
        await _schedule_historical_backfill_tasks(
            request,
            symbol=symbol,
            timeframe=timeframe,
            ranges=_detect_historical_gap_ranges(
                timeframe=timeframe,
                items=[],
                request_start=start,
                request_end=end,
            ),
            timezone=timezone,
        )
    if fallback_items:
        await _cache_ib_historical_records(
            request,
            symbol=symbol,
            timeframe=timeframe,
            items=fallback_items,
        )
    return _build_historical_response(
        symbol=symbol,
        timeframe=timeframe,
        items=fallback_items,
        start=start,
        end=end,
    )


def _build_kline_response(
    *,
    symbol: str,
    timeframe: str,
    interval_seconds: int,
    duration_seconds: int,
    items: list[Mapping[str, Any]],
    end: datetime | None,
) -> dict[str, object]:
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "interval_seconds": interval_seconds,
        "duration_seconds": duration_seconds,
        "count": len(items),
        "items": items,
        "end": end.isoformat() if end else None,
    }


def _merge_bar_records(*collections: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[datetime, dict[str, Any]] = {}
    for collection in collections:
        for record in collection:
            parsed = _parse_record_timestamp(record)
            if parsed is None:
                continue
            merged[parsed] = dict(record)
    return [merged[key] for key in sorted(merged)]


def _resolve_bar_interval(timeframe: str) -> timedelta | None:
    try:
        spec = resolve_interval_spec(timeframe.replace("bar_", ""))
    except Exception:
        return None
    return timedelta(seconds=max(spec.seconds, 1))


def _targets_latest_historical_window(
    *,
    end: datetime | None,
    interval: timedelta,
) -> tuple[bool, datetime]:
    end_point = ensure_utc_datetime(end) or datetime.now(UTC)
    latest_threshold = datetime.now(UTC) - max(interval * 3, timedelta(hours=1))
    return end is None or end_point >= latest_threshold, end_point


def _normalize_ib_cache_records(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in items:
        record = dict(item)
        timestamp = record.get("timestamp")
        if isinstance(timestamp, str):
            text = timestamp.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                continue
            record["timestamp"] = ensure_utc_datetime(parsed)
        elif isinstance(timestamp, datetime):
            record["timestamp"] = ensure_utc_datetime(timestamp)
        else:
            continue
        normalized.append(record)
    return normalized


async def _cache_ib_historical_records(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    items: Sequence[Mapping[str, Any]],
) -> None:
    manager = getattr(request.app.state, "history_cache_manager", None)
    if manager is None or not items:
        return
    if await _broker_adapter_is_simulated(request):
        return
    normalized = _normalize_ib_cache_records(items)
    if not normalized:
        return
    try:
        await manager.store_bars(symbol=symbol, timeframe=timeframe, bars=normalized)
    except Exception:
        LOGGER.debug(
            "Failed to cache broker historical bars in Redis",
            extra={"symbol": symbol, "timeframe": timeframe},
            exc_info=True,
        )


async def _supplement_latest_historical_bars(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    cached_items: Sequence[Mapping[str, Any]],
    start: datetime | None,
    end: datetime | None,
    timezone: str | None = None,
) -> list[dict[str, Any]]:
    interval = _resolve_bar_interval(timeframe)
    if interval is None:
        return [dict(item) for item in cached_items]

    targets_latest_window, end_point = _targets_latest_historical_window(
        end=end,
        interval=interval,
    )
    if not targets_latest_window:
        return [dict(item) for item in cached_items]

    timestamps = sorted(
        parsed for parsed in (_parse_record_timestamp(item) for item in cached_items) if parsed is not None
    )
    tolerance = interval * 2
    latest_cached = timestamps[-1] if timestamps else None
    if latest_cached is not None and end_point - latest_cached <= tolerance:
        return [dict(item) for item in cached_items]

    refresh_start = ensure_utc_datetime(start) if start else None
    if latest_cached is not None:
        next_expected = latest_cached + interval
        refresh_start = max(refresh_start, next_expected) if refresh_start else next_expected
    if refresh_start is None or refresh_start > end_point:
        return [dict(item) for item in cached_items]

    fetch_result = await _fetch_ib_bars(
        request,
        symbol=symbol,
        timeframe=timeframe,
        start=refresh_start,
        end=end_point,
        timezone=timezone,
    )
    refreshed_items = fetch_result.items
    if not refreshed_items:
        if fetch_result.timed_out:
            await _schedule_historical_backfill_tasks(
                request,
                symbol=symbol,
                timeframe=timeframe,
                ranges=[(refresh_start, end_point)],
                timezone=timezone,
            )
        return [dict(item) for item in cached_items]

    await _cache_ib_historical_records(
        request,
        symbol=symbol,
        timeframe=timeframe,
        items=refreshed_items,
    )
    return _merge_bar_records(list(cached_items), list(refreshed_items))


async def _kline_ib_fallback(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    interval_seconds: int,
    duration_seconds: int,
    end: datetime | None,
    timezone: str | None = None,
) -> dict[str, object]:
    end_point = ensure_utc_datetime(end) or datetime.now(UTC)
    start_point = end_point - timedelta(seconds=duration_seconds)
    fetch_result = await _fetch_ib_bars(
        request,
        symbol=symbol,
        timeframe=timeframe,
        start=start_point,
        end=end_point,
        timezone=timezone,
    )
    fallback_items = fetch_result.items
    aggregated_items = _aggregate_fallback_records(
        fallback_items,
        interval_seconds=interval_seconds,
        start=start_point,
        end=end_point,
        symbol=symbol,
    )
    return _build_kline_response(
        symbol=symbol,
        timeframe=timeframe,
        interval_seconds=interval_seconds,
        duration_seconds=duration_seconds,
        items=aggregated_items,
        end=end_point,
    )


def _parse_record_timestamp(record: Mapping[str, Any]) -> datetime | None:
    timestamp = record.get("timestamp")
    if isinstance(timestamp, datetime):
        parsed = timestamp
    elif isinstance(timestamp, str):
        try:
            parsed = datetime.fromisoformat(timestamp)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _record_in_window(record: Mapping[str, Any], start: datetime, end: datetime) -> bool:
    parsed = _parse_record_timestamp(record)
    if parsed is None:
        return False
    return start <= parsed <= end


def _history_cache_covers_window(
    items: Sequence[Mapping[str, Any]],
    *,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
) -> bool:
    if not items:
        return False
    if start is None and end is None:
        return True

    interval = _resolve_bar_interval(timeframe) or timedelta(seconds=1)
    tolerance = interval * 2
    if start is not None and end is not None:
        requested_span = ensure_utc_datetime(end) - ensure_utc_datetime(start)
        if requested_span >= timedelta(days=7):
            # Long historical windows commonly begin/end on weekends or market
            # holidays. Treat those non-trading edges as covered so an
            # otherwise complete symbol cache is reused instead of refetched.
            tolerance = max(tolerance, timedelta(days=4))
    first = _parse_record_timestamp(items[0])
    last = _parse_record_timestamp(items[-1])
    if first is None or last is None:
        return False

    start_utc = ensure_utc_datetime(start) if start is not None else None
    end_utc = ensure_utc_datetime(end) if end is not None else None
    if start_utc is not None and first - start_utc > tolerance:
        return False
    if end_utc is not None and end_utc - last > tolerance:
        return False
    return True


async def _load_live_bar_records(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    market_service = _get_market_service(request)
    if market_service is None:
        return []

    try:
        subscription = await market_service.resolve_active_subscription(
            symbol,
            timeframe=timeframe,
        )
    except SymbolSubscriptionError:
        return []
    except Exception:
        LOGGER.debug(
            "Failed to resolve live subscription for kline query",
            extra={"symbol": symbol, "timeframe": timeframe},
            exc_info=True,
        )
        return []

    resolved_timeframe = _coerce_supported_bar_timeframe(
        subscription.resolved_bar_timeframe(market_service.settings)
    )
    if resolved_timeframe != timeframe:
        return []

    try:
        history = await market_service.get_historical_bars(subscription.subscription_id) or []
        latest = await market_service.get_latest_bar(subscription.subscription_id, force_refresh=False)
    except Exception:
        LOGGER.debug(
            "Failed to read live bar cache for kline query",
            extra={"symbol": symbol, "timeframe": timeframe},
            exc_info=True,
        )
        return []

    filtered_history = [
        record for record in history if _record_in_window(record, start, end)
    ]
    latest_records = (
        [latest]
        if isinstance(latest, Mapping) and _record_in_window(latest, start, end)
        else []
    )
    return _merge_bar_records(filtered_history, latest_records)


def _aggregate_fallback_records(
    records: list[Mapping[str, Any]],
    *,
    interval_seconds: int,
    start: datetime,
    end: datetime,
    symbol: str,
) -> list[dict[str, Any]]:
    interval = timedelta(seconds=max(interval_seconds, 1))
    aggregated = aggregate_records(
        records,
        symbol=symbol,
        interval=interval,
        timestamp_getter=_parse_record_timestamp,
        start=start,
        end=end,
    )
    duration = float(interval.total_seconds())
    result: list[dict[str, Any]] = []
    for bucket in aggregated:
        start_value = bucket.get("start")
        if isinstance(start_value, datetime):
            timestamp_value = start_value.isoformat()
        else:
            timestamp_value = str(start_value)
        result.append(
            {
                "symbol": symbol,
                "timestamp": timestamp_value,
                "open": float(bucket.get("open", 0.0)),
                "high": float(bucket.get("high", 0.0)),
                "low": float(bucket.get("low", 0.0)),
                "close": float(bucket.get("close", 0.0)),
                "volume": float(bucket.get("volume", 0.0)),
                "duration_seconds": duration,
            }
        )
    return result


@router.get("/options/capabilities", summary="Report options data readiness for Strategy Studio")
async def get_options_capabilities(request: Request) -> dict[str, Any]:
    service = _get_market_service(request)
    payload = _detect_option_capabilities(service)
    payload["service_ready"] = service is not None
    return payload


@router.get("/options/chain", summary="Fetch normalized option chain data from IB")
async def get_option_chain(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Underlying symbol"),
    sec_type: str = Query("STK", description="Underlying security type"),
    exchange: str | None = Query(None, description="Underlying or option exchange"),
    currency: str | None = Query(None, description="Quote currency"),
    target_dte_days: int = Query(7, ge=0, le=90, description="Preferred target DTE"),
    min_dte_days: int = Query(3, ge=0, le=90, description="Minimum accepted DTE"),
    max_dte_days: int = Query(14, ge=0, le=180, description="Maximum accepted DTE"),
    strike_count: int = Query(3, ge=1, le=10, description="Strikes to include on each side of ATM"),
    include_quotes: bool = Query(True, description="Whether to fetch quote and greeks snapshots"),
    right: str | None = Query(None, description="Optional option side filter: C or P"),
) -> dict[str, Any]:
    service = _get_market_service(request)
    if service is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Market data service unavailable")
    try:
        return await service.get_option_chain(
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            target_dte_days=target_dte_days,
            min_dte_days=min_dte_days,
            max_dte_days=max_dte_days,
            strike_count=strike_count,
            include_quotes=include_quotes,
            right=right,
        )
    except MarketDataServiceError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/options/snapshot", summary="Fetch a single option contract snapshot from IB")
async def get_option_snapshot(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Underlying symbol"),
    expiry: str = Query(..., min_length=6, description="Contract expiry, e.g. 20260320"),
    strike: float = Query(..., gt=0, description="Contract strike"),
    right: str = Query(..., min_length=1, description="Contract side: C or P"),
    exchange: str | None = Query(None, description="Option exchange"),
    currency: str | None = Query(None, description="Quote currency"),
    multiplier: str | None = Query(None, description="Contract multiplier"),
    trading_class: str | None = Query(None, description="IB trading class"),
) -> dict[str, Any]:
    service = _get_market_service(request)
    if service is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Market data service unavailable")
    try:
        return await service.get_option_snapshot(
            symbol=symbol,
            expiry=expiry,
            strike=strike,
            right=right,
            exchange=exchange,
            currency=currency,
            multiplier=multiplier,
            trading_class=trading_class,
        )
    except MarketDataServiceError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


async def _stream_historical_generator(
    request: Request,
    *,
    symbol: str,
    timeframe: str,
    start: datetime | None,
    end: datetime | None,
    timezone: str | None = None,
    use_fallback: bool = False,
    query_service: MarketDataQueryService | None = None,
) -> Any:
    """Generate streaming response with heartbeats while fetching data."""
    # Try fetching from local cache first if not explicitly forcing IB and service is available
    if not use_fallback and query_service:
        try:
            items = await query_service.fetch_range(
                symbol, timeframe=timeframe, start=start, end=end
            )
            if items:
                missing_ranges = _detect_historical_gap_ranges(
                    timeframe=timeframe,
                    items=items,
                    request_start=start,
                    request_end=end,
                )
                if missing_ranges:
                    await _schedule_historical_backfill_tasks(
                        request,
                        symbol=symbol,
                        timeframe=timeframe,
                        ranges=missing_ranges,
                        timezone=timezone,
                    )
                response = _build_historical_response(
                    symbol=symbol,
                    timeframe=timeframe,
                    items=items,
                    start=start,
                    end=end,
                )
                yield json.dumps(response, default=str)
                return
        except MarketDataQueryError as exc:
            if not _should_use_ib_fallback(exc):
                yield json.dumps({"error": str(exc), "status_code": exc.status_code})
                return
            # If fallback needed, proceed to IB fetch
            pass

    # Fetch from IB with heartbeats
    now_mono = time.monotonic()
    next_allowed = _historical_backoff_next_allowed(symbol, timeframe)

    if now_mono < next_allowed:
        yield json.dumps({
            "items": [], 
            "count": 0, 
            "symbol": symbol, 
            "timeframe": timeframe,
            "warning": "IB backoff active"
        })
        return

    market_service = _get_market_service(request)
    if market_service is None:
        yield json.dumps({"error": "Market data service unavailable", "status_code": 503})
        return

    timeout_seconds = _resolve_ib_timeout(market_service)
    
    # Create the fetch task
    fetch_coro = market_service.fetch_direct_bars(
        symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        timezone=timezone,
        use_rth=False,
    )
    task = asyncio.create_task(fetch_coro)
    start_mono = time.monotonic()

    # Yield heartbeats while waiting
    while not task.done():
        if time.monotonic() - start_mono > timeout_seconds:
            task.cancel()
            _advance_historical_backoff(symbol, timeframe, now_mono=now_mono)
            await _schedule_historical_backfill_tasks(
                request,
                symbol=symbol,
                timeframe=timeframe,
                ranges=_detect_historical_gap_ranges(
                    timeframe=timeframe,
                    items=[],
                    request_start=start,
                    request_end=end,
                ),
                timezone=timezone,
            )
            yield json.dumps({"error": "IB request timed out", "status_code": 504})
            return
        
        yield " "  # Heartbeat (whitespace)
        await asyncio.sleep(1.0)

    # Process result
    try:
        items = await task
        _reset_historical_backoff(symbol, timeframe)
        
        # Cache logic (similar to _historical_ib_fallback)
        manager = getattr(request.app.state, "history_cache_manager", None)
        if manager is not None and items:
            normalized: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                record = dict(item)
                timestamp = record.get("timestamp")
                if isinstance(timestamp, str):
                    text = timestamp.strip()
                    if text.endswith("Z"):
                        text = text[:-1] + "+00:00"
                    try:
                        parsed = datetime.fromisoformat(text)
                    except ValueError:
                        continue
                    record["timestamp"] = ensure_utc_datetime(parsed)
                elif isinstance(timestamp, datetime):
                    record["timestamp"] = ensure_utc_datetime(timestamp)
                else:
                    continue
                normalized.append(record)
            
            if normalized and not await _broker_adapter_is_simulated(request):
                try:
                    await manager.store_bars(
                        symbol=symbol,
                        timeframe=timeframe,
                        bars=normalized,
                    )
                except Exception:
                    LOGGER.debug("Failed to cache broker bars in Redis", exc_info=True)

        response = _build_historical_response(
            symbol=symbol,
            timeframe=timeframe,
            items=items,
            start=start,
            end=end,
        )
        yield json.dumps(response, default=str)

    except Exception as exc:
        # Handle errors similarly to _fetch_ib_bars
        if isinstance(exc, asyncio.CancelledError):
            raise

        # Backoff logic
        _advance_historical_backoff(symbol, timeframe, now_mono=now_mono)
        
        error_msg = str(exc)
        if isinstance(exc, MarketDataServiceError):
             cause = exc.__cause__
             if isinstance(cause, SymbolSubscriptionError):
                 LOGGER.warning("IB request failed due to missing subscription config")
                 # Return empty result as per original logic
                 yield json.dumps({
                     "items": [], 
                     "count": 0, 
                     "symbol": symbol, 
                     "timeframe": timeframe,
                     "error": error_msg
                 })
                 return

        LOGGER.warning(f"IB historical request failed: {error_msg}")
        yield json.dumps({
             "items": [], 
             "count": 0, 
             "symbol": symbol, 
             "timeframe": timeframe,
             "error": error_msg
        })


@router.get("/historical", summary="Fetch cached historical bars")
async def get_historical(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(None, description="Timeframe identifier (e.g. bar_1s)"),
    start: datetime | None = Query(None, description="Inclusive start timestamp"),
    end: datetime | None = Query(None, description="Inclusive end timestamp"),
    source: str | None = Query(None, description="Preferred data source (e.g. ib)"),
    schedule_backfill: bool = Query(True, description="Schedule backfill tasks when cached data has gaps"),
    timezone: str | None = Query(None, description="Explicit timezone for IB date-time (e.g. America/New_York)"),
    stream: bool = Query(False, description="Use streaming response with heartbeats to prevent timeouts"),
    service: MarketDataQueryService = Depends(_get_query_service),
    default_timeframe: str = Depends(_get_default_timeframe),
) -> Any:
    if start and end and end < start:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="end must be greater than or equal to start",
        )

    timeframe_value = _coerce_query_timeframe(timeframe, default_timeframe)
    source_value = (source or "").strip().lower() or None
    cache_only = source_value == "cache"

    try:
        if stream:
            return StreamingResponse(
                _stream_historical_generator(
                    request,
                    symbol=symbol,
                    timeframe=timeframe_value,
                    start=start,
                    end=end,
                    timezone=timezone,
                    use_fallback=(source_value == "ib"),
                    query_service=service
                ),
                media_type="application/json"
            )

        if source_value == "ib":
            cached_items = await _load_history_cache_records(
                request,
                symbol=symbol,
                timeframe=timeframe_value,
                start=start,
                end=end,
            )
            if _history_cache_covers_window(
                cached_items,
                timeframe=timeframe_value,
                start=start,
                end=end,
            ):
                return _build_historical_response(
                    symbol=symbol,
                    timeframe=timeframe_value,
                    items=cached_items,
                    start=start,
                    end=end,
                )
            fetch_result = await _fetch_ib_bars(
                request,
                symbol=symbol,
                timeframe=timeframe_value,
                start=start,
                end=end,
                timezone=timezone,
            )
            items = fetch_result.items
            if fetch_result.timed_out:
                await _schedule_historical_backfill_tasks(
                    request,
                    symbol=symbol,
                    timeframe=timeframe_value,
                    ranges=_detect_historical_gap_ranges(
                        timeframe=timeframe_value,
                        items=[],
                        request_start=start,
                        request_end=end,
                    ),
                    timezone=timezone,
                )
            elif items:
                await _cache_ib_historical_records(
                    request,
                    symbol=symbol,
                    timeframe=timeframe_value,
                    items=items,
                )
            return _build_historical_response(
                symbol=symbol,
                timeframe=timeframe_value,
                items=items,
                start=start,
                end=end,
            )
        if cache_only:
            items = await _load_history_cache_records(
                request,
                symbol=symbol,
                timeframe=timeframe_value,
                start=start,
                end=end,
            )
            return _build_historical_response(
                symbol=symbol,
                timeframe=timeframe_value,
                items=items,
                start=start,
                end=end,
            )
        try:
            items = await _load_history_cache_records(
                request,
                symbol=symbol,
                timeframe=timeframe_value,
                start=start,
                end=end,
            )
            if _history_cache_covers_window(
                items,
                timeframe=timeframe_value,
                start=start,
                end=end,
            ):
                return _build_historical_response(
                    symbol=symbol,
                    timeframe=timeframe_value,
                    items=items,
                    start=start,
                    end=end,
                )
            items = await service.fetch_range(
                symbol,
                timeframe=timeframe_value,
                start=start,
                end=end,
            )
            if not cache_only:
                items = await _supplement_latest_historical_bars(
                    request,
                    symbol=symbol,
                    timeframe=timeframe_value,
                    cached_items=items,
                    start=start,
                    end=end,
                    timezone=timezone,
                )
            if cache_only:
                missing_ranges = _detect_historical_gap_ranges(
                    timeframe=timeframe_value,
                    items=items,
                    request_start=start,
                    request_end=end,
                )
                if schedule_backfill and missing_ranges:
                    await _schedule_historical_backfill_tasks(
                        request,
                        symbol=symbol,
                        timeframe=timeframe_value,
                        ranges=missing_ranges,
                        timezone=timezone,
                    )
                return _build_historical_response(
                    symbol=symbol,
                    timeframe=timeframe_value,
                    items=items,
                    start=start,
                    end=end,
                )
            missing_ranges = _detect_historical_gap_ranges(
                timeframe=timeframe_value,
                items=items,
                request_start=start,
                request_end=end,
            )
            if missing_ranges:
                await _schedule_historical_backfill_tasks(
                    request,
                    symbol=symbol,
                    timeframe=timeframe_value,
                    ranges=missing_ranges,
                    timezone=timezone,
                )
            if not items and schedule_backfill:
                await _schedule_historical_backfill_tasks(
                    request,
                    symbol=symbol,
                    timeframe=timeframe_value,
                    ranges=_detect_historical_gap_ranges(
                        timeframe=timeframe_value,
                        items=[],
                        request_start=start,
                        request_end=end,
                    ),
                    timezone=timezone,
                )
        except MarketDataQueryError as exc:
            if cache_only and _should_use_ib_fallback(exc):
                if schedule_backfill:
                    await _schedule_historical_backfill_tasks(
                        request,
                        symbol=symbol,
                        timeframe=timeframe_value,
                        ranges=_detect_historical_gap_ranges(
                            timeframe=timeframe_value,
                            items=[],
                            request_start=start,
                            request_end=end,
                        ),
                        timezone=timezone,
                    )
                return _build_historical_response(
                    symbol=symbol,
                    timeframe=timeframe_value,
                    items=[],
                    start=start,
                    end=end,
                )
            if _should_use_ib_fallback(exc):
                interval = _resolve_bar_interval(timeframe_value)
                targets_latest_window = False
                if interval is not None:
                    targets_latest_window, _ = _targets_latest_historical_window(
                        end=end,
                        interval=interval,
                    )
                if targets_latest_window:
                    return await _historical_ib_fallback(
                        request,
                        symbol=symbol,
                        timeframe=timeframe_value,
                        start=start,
                        end=end,
                        timezone=timezone,
                    )
                if schedule_backfill:
                    await _schedule_historical_backfill_tasks(
                        request,
                        symbol=symbol,
                        timeframe=timeframe_value,
                        ranges=_detect_historical_gap_ranges(
                            timeframe=timeframe_value,
                            items=[],
                            request_start=start,
                            request_end=end,
                        ),
                        timezone=timezone,
                    )
                return _build_historical_response(
                    symbol=symbol,
                    timeframe=timeframe_value,
                    items=[],
                    start=start,
                    end=end,
                )

            detail: dict[str, object] = {"message": str(exc)}
            if exc.reason:
                detail["reason"] = exc.reason
            if exc.hint:
                detail["hint"] = exc.hint
            raise HTTPException(status_code=exc.status_code, detail=detail) from exc
        if not items:
            return _build_historical_response(
                symbol=symbol,
                timeframe=timeframe_value,
                items=[],
                start=start,
                end=end,
            )
        return _build_historical_response(
            symbol=symbol,
            timeframe=timeframe_value,
            items=items,
            start=start,
            end=end,
        )
    except asyncio.CancelledError:
        raise
    except HTTPException:
        raise
    except Exception:
        LOGGER.exception(
            "Unexpected historical query failure: symbol=%s timeframe=%s source=%s",
            symbol,
            timeframe_value,
            source_value,
        )
        return _build_historical_response(
            symbol=symbol,
            timeframe=timeframe_value,
            items=[],
            start=start,
            end=end,
        )


@router.get("/kline", summary="Aggregate historical bars into higher intervals")
async def get_kline(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(
        None, description="Source timeframe for aggregation"
    ),
    interval_seconds: int = Query(
        ..., gt=0, description="Aggregation interval in seconds"
    ),
    duration_seconds: int = Query(
        ..., gt=0, description="Total duration to cover in seconds"
    ),
    end: datetime | None = Query(
        None, description="End timestamp for aggregation (defaults to now)"
    ),
    timezone: str | None = Query(None, description="Explicit timezone for IB date-time (e.g. America/New_York)"),
    service: MarketDataQueryService = Depends(_get_query_service),
    default_timeframe: str = Depends(_get_default_timeframe),
) -> dict[str, object]:
    timeframe_value = _coerce_query_timeframe(timeframe, default_timeframe)
    duration = timedelta(seconds=duration_seconds)
    end_point = ensure_utc_datetime(end) or datetime.now(UTC)
    start_point = end_point - duration
    source_items: list[dict[str, Any]] = []
    if _is_default_index_future_root_symbol(symbol):
        return await _kline_ib_fallback(
            request,
            symbol=symbol,
            timeframe=timeframe_value,
            interval_seconds=interval_seconds,
            duration_seconds=duration_seconds,
            end=end_point,
            timezone=timezone,
        )
    try:
        source_items = await service.fetch_range(
            symbol,
            timeframe=timeframe_value,
            start=start_point,
            end=end_point,
        )
    except MarketDataQueryError as exc:
        if not _should_use_ib_fallback(exc):
            detail: dict[str, object] = {"message": str(exc)}
            if exc.reason:
                detail["reason"] = exc.reason
            if exc.hint:
                detail["hint"] = exc.hint
            raise HTTPException(status_code=exc.status_code, detail=detail) from exc

    live_items = await _load_live_bar_records(
        request,
        symbol=symbol,
        timeframe=timeframe_value,
        start=start_point,
        end=end_point,
    )
    items = _aggregate_fallback_records(
        _merge_bar_records(source_items, live_items),
        interval_seconds=interval_seconds,
        start=start_point,
        end=end_point,
        symbol=symbol,
    )

    if not items:
        return _build_kline_response(
            symbol=symbol,
            timeframe=timeframe_value,
            interval_seconds=interval_seconds,
            duration_seconds=duration_seconds,
            items=[],
            end=end_point,
        )

    return _build_kline_response(
        symbol=symbol,
        timeframe=timeframe_value,
        interval_seconds=interval_seconds,
        duration_seconds=duration_seconds,
        items=items,
        end=end_point,
    )


@router.get("/availability", summary="Return cached data availability for a symbol")
async def get_availability(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Symbol identifier"),
    timeframe: str | None = Query(None, description="Timeframe identifier (e.g. bar_1s)"),
    refresh: bool = Query(
        False, description="Force refresh from the local index before responding"
    ),
    service: MarketDataQueryService = Depends(_get_query_service),
    default_timeframe: str = Depends(_get_default_timeframe),
) -> dict[str, object]:
    timeframe_value = _coerce_query_timeframe(timeframe, default_timeframe)
    availability = await service.availability(
        symbol,
        timeframe=timeframe_value,
        refresh=refresh,
    )

    if availability is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Availability index is not configured",
        )

    return availability


@router.get("/news/providers", summary="List IB news providers")
async def list_ib_news_providers(request: Request) -> dict[str, object]:
    market_service = _get_market_service(request)
    if market_service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service unavailable",
        )
    client = await market_service._ensure_ib_client()
    ib = await client.ensure_connected()
    providers = await asyncio.wait_for(
        ib.reqNewsProvidersAsync(),
        timeout=_IB_NEWS_TIMEOUT_SECONDS,
    )
    items = [
        {
            "code": str(getattr(item, "code", "") or "").strip().upper(),
            "name": str(getattr(item, "name", "") or "").strip() or None,
        }
        for item in providers
        if str(getattr(item, "code", "") or "").strip()
    ]
    return {"items": items}


@router.get("/news/historical", summary="Fetch historical IB news for a symbol")
async def get_ib_news(
    request: Request,
    symbol: str = Query(..., min_length=1, description="Trading symbol"),
    limit: int = Query(20, ge=1, le=100, description="Maximum headline count"),
    published_before: datetime | None = Query(
        None,
        description="Optional exclusive upper bound for published_at in UTC",
    ),
    providers: str | None = Query(
        None,
        description="Optional comma-separated IB provider codes; defaults to all discovered providers",
    ),
) -> dict[str, object]:
    market_service = _get_market_service(request)
    if market_service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Market data service unavailable",
        )
    provider_codes = [
        token.strip().upper()
        for token in str(providers or "").split(",")
        if token.strip()
    ]
    payload = await _fetch_ib_news_items(
        market_service,
        symbol=symbol.strip().upper(),
        providers=provider_codes,
        limit=max(1, min(limit, 100)),
        published_before=_parse_published_before(published_before),
    )
    return payload
