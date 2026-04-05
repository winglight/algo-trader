"""IB news source backed by the market_data service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Mapping, Sequence

import httpx

from src.news_service.background.ingestor import RawNewsRecord
from src.news_service.config import load_settings
from src.news_service.market_data import (
    MarketDataClient,
    MarketDataClientError,
    MarketDataClientUnavailable,
)

from .base import (
    NewsSource,
    SourceExecutionError,
    SourceFetchResult,
    SourceRequestTrace,
    normalize_symbols,
    utc_now,
)


@dataclass(slots=True, frozen=True)
class _TraceRecord:
    symbol: str | None
    provider_codes: tuple[str, ...]
    con_id: int | None
    latency_ms: float | None
    status: str
    item_count: int
    contract_symbol: str | None
    contract_type: str | None


class IbNewsSource(NewsSource):
    """Fetch IB news through the market_data service boundary."""

    def __init__(
        self,
        settings,
        market_data_client: MarketDataClient | None = None,
    ) -> None:
        super().__init__(settings)
        self._market_data_client = market_data_client

    async def fetch(
        self,
        *,
        overrides: Mapping[str, Any] | None = None,
        limit: int = 20,
    ) -> SourceFetchResult:
        params = self.resolve_params(overrides)
        symbols = normalize_symbols(params.get("symbols") or params.get("symbol"))
        if not symbols:
            raise SourceExecutionError(
                error_class="missing_symbol",
                message="IB source requires at least one symbol",
            )

        providers = _normalize_provider_tokens(params.get("providers"))
        published_before = _normalize_published_before(params.get("published_before") or params.get("publishedBefore"))
        client = self._market_data_client or _build_market_data_client()
        records: list[RawNewsRecord] = []
        traces: list[SourceRequestTrace] = []
        diagnostics: dict[str, Any] = {
            "providers_requested": list(providers),
            "providers_discovered": [],
            "contracts": [],
            "published_before": published_before,
        }

        for symbol in symbols:
            symbol_diagnostics = {
                "symbol": symbol,
                "providers_requested": list(providers),
                "published_before": published_before,
            }
            try:
                payload = await client.fetch_ib_news(
                    symbol,
                    providers=list(providers),
                    limit=limit,
                    published_before=published_before,
                )
            except httpx.TimeoutException as exc:
                raise SourceExecutionError(
                    error_class="timeout",
                    message=f"IB news request timed out for {symbol}",
                    diagnostics=symbol_diagnostics,
                ) from exc
            except MarketDataClientUnavailable as exc:
                raise SourceExecutionError(
                    error_class="marketdataclientunavailable",
                    message=str(exc) or "Market data service is unavailable",
                    diagnostics=symbol_diagnostics,
                ) from exc
            except MarketDataClientError as exc:
                raise SourceExecutionError(
                    error_class="market_data_error",
                    message=str(exc) or f"Failed to fetch IB news for {symbol}",
                    diagnostics=symbol_diagnostics,
                ) from exc
            diagnostics["providers_discovered"] = payload.get("providers") or []
            diagnostics["selected_providers"] = payload.get("selected_providers") or []
            diagnostics["contracts"] = payload.get("contracts") or []
            diagnostics["provider_results"] = payload.get("provider_results") or []
            diagnostics["recent_cutoff"] = payload.get("recent_cutoff")
            diagnostics["empty_reason"] = payload.get("empty_reason")
            for raw_trace in payload.get("traces") or []:
                trace = _coerce_trace(raw_trace)
                traces.append(
                    SourceRequestTrace(
                        target="market_data.ib_news",
                        symbol=trace.symbol,
                        provider=",".join(trace.provider_codes) if trace.provider_codes else None,
                        con_id=trace.con_id,
                        latency_ms=trace.latency_ms,
                        status=trace.status,
                        item_count=trace.item_count,
                        details={
                            "provider_codes": list(trace.provider_codes),
                            "contract_symbol": trace.contract_symbol,
                            "contract_type": trace.contract_type,
                        },
                    )
                )
            for item in payload.get("items") or []:
                record = _coerce_record(symbol, item)
                if record is not None:
                    records.append(record)

        deduped = _dedupe_records(records)
        return SourceFetchResult(
            source_id=self.settings.source_id,
            source_type=self.settings.type,
            records=tuple(deduped[: max(1, min(limit, 200))]),
            request_traces=tuple(traces),
            diagnostics=diagnostics,
        )


def _build_market_data_client() -> MarketDataClient:
    settings = load_settings()
    return MarketDataClient(
        settings.market_data.url,
        timeout_seconds=max(settings.market_data.timeout_seconds, 25.0),
    )


def _normalize_provider_tokens(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        parts = [part.strip().upper() for part in value.split(",")]
    elif isinstance(value, Sequence):
        parts = [str(item).strip().upper() for item in value]
    else:
        parts = []
    return tuple(part for part in parts if part)


def _normalize_published_before(value: object) -> str | None:
    token = str(value or "").strip()
    return token or None


def _coerce_trace(value: object) -> _TraceRecord:
    raw = dict(value) if isinstance(value, Mapping) else {}
    provider_codes = tuple(
        str(item).strip().upper()
        for item in raw.get("providers", [])
        if str(item).strip()
    )
    return _TraceRecord(
        symbol=str(raw.get("symbol") or "").strip().upper() or None,
        provider_codes=provider_codes,
        con_id=_coerce_int(raw.get("con_id")),
        latency_ms=_coerce_float(raw.get("latency_ms")),
        status=str(raw.get("status") or "ok").strip() or "ok",
        item_count=int(raw.get("item_count") or 0),
        contract_symbol=str(raw.get("contract_symbol") or "").strip().upper() or None,
        contract_type=str(raw.get("contract_type") or "").strip().upper() or None,
    )


def _coerce_record(requested_symbol: str, value: object) -> RawNewsRecord | None:
    raw = dict(value) if isinstance(value, Mapping) else {}
    title = str(raw.get("title") or "").strip()
    if not title:
        return None
    content = str(raw.get("content") or "").strip()
    published_at = _coerce_datetime(raw.get("published_at"))
    source = str(raw.get("source") or "IB").strip() or "IB"
    return RawNewsRecord(
        source=source,
        title=title,
        summary=content or title,
        content=content or None,
        symbols=[requested_symbol],
        sentiment=0.0,
        published_at=published_at,
    )


def _coerce_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        token = value.strip()
        if not token:
            result = utc_now()
        else:
            try:
                result = datetime.fromisoformat(token.replace("Z", "+00:00"))
            except ValueError:
                try:
                    result = parsedate_to_datetime(token)
                except (TypeError, ValueError):
                    result = utc_now()
    else:
        result = utc_now()
    if result.tzinfo is None:
        return result.replace(tzinfo=UTC)
    return result.astimezone(UTC)


def _coerce_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _coerce_float(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _dedupe_records(records: Sequence[RawNewsRecord]) -> list[RawNewsRecord]:
    ranked = sorted(records, key=lambda entry: entry.published_at, reverse=True)
    result: list[RawNewsRecord] = []
    seen: set[str] = set()
    for entry in ranked:
        fingerprint = f"{entry.source}|{entry.title.strip().lower()}|{entry.published_at.isoformat()}"
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        result.append(entry)
    return result


__all__ = ["IbNewsSource"]
