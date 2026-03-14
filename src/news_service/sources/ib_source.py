"""IB news source implementation with diagnostics-first behavior."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import perf_counter
from typing import Any, Mapping, Sequence

from src.news_service.background.ingestor import RawNewsRecord

from .base import (
    NewsSource,
    SourceExecutionError,
    SourceFetchResult,
    SourceRequestTrace,
    normalize_mapping,
    normalize_symbols,
    utc_now,
)


@dataclass(slots=True, frozen=True)
class _ResolvedContract:
    symbol: str
    con_id: int | None


class IbNewsSource(NewsSource):
    """Diagnostics-oriented IB source.

    The implementation supports deterministic local diagnostics/testing even when no
    real-time IB gateway is configured. In production, callers can inject fetched
    records through params while keeping request-level diagnostics consistent.
    """

    async def fetch(
        self,
        *,
        overrides: Mapping[str, Any] | None = None,
        limit: int = 20,
    ) -> SourceFetchResult:
        params = self.resolve_params(overrides)
        providers = _normalize_tokens(params.get("providers"), default=("BRFG",))
        symbols = normalize_symbols(params.get("symbols") or params.get("symbol"))
        if not symbols:
            raise SourceExecutionError(
                error_class="missing_symbol",
                message="IB source requires at least one symbol",
            )

        simulate_error = str(params.get("simulate_error") or "").strip()
        if simulate_error:
            raise SourceExecutionError(
                error_class=simulate_error,
                message=f"IB source simulated failure: {simulate_error}",
            )

        empty_reason = str(params.get("empty_reason") or "no_data").strip() or "no_data"
        simulate_empty = _is_truthy(params.get("simulate_empty"))

        contracts = _resolve_contracts(symbols, params)
        sample_items = _normalize_sample_items(params.get("mock_items"), source_id=self.settings.source_id)

        traces: list[SourceRequestTrace] = []
        records: list[RawNewsRecord] = []
        max_items = max(1, min(limit, 200))

        for provider in providers:
            for contract in contracts:
                request_started = perf_counter()
                if simulate_empty:
                    matched_items: list[RawNewsRecord] = []
                else:
                    matched_items = [
                        item
                        for item in sample_items
                        if contract.symbol in item.symbols or not item.symbols
                    ]
                remaining = max_items - len(records)
                if remaining <= 0:
                    break
                selected = matched_items[:remaining]
                records.extend(selected)

                traces.append(
                    SourceRequestTrace(
                        target=f"ib.provider:{provider}",
                        symbol=contract.symbol,
                        provider=provider,
                        con_id=contract.con_id,
                        latency_ms=round((perf_counter() - request_started) * 1000.0, 3),
                        status="ok" if selected else "empty",
                        item_count=len(selected),
                        details={
                            "lookback_minutes": _coerce_int(params.get("lookback_minutes"), 90),
                            "diagnostic_mode": _is_truthy(params.get("diagnostic_mode"), default=True),
                        },
                    )
                )
            if len(records) >= max_items:
                break

        diagnostics = {
            "providers": list(providers),
            "contracts": [
                {"symbol": contract.symbol, "con_id": contract.con_id}
                for contract in contracts
            ],
            "empty_reason": empty_reason if not records else None,
            "mode": "simulated" if sample_items else "diagnostic",
            "note": "No synthetic headlines are generated; configure real IB integration or pass mock_items for diagnostics",
        }

        return SourceFetchResult(
            source_id=self.settings.source_id,
            source_type=self.settings.type,
            records=tuple(records),
            request_traces=tuple(traces),
            diagnostics=diagnostics,
            error_class=None,
            error_message=None,
        )


def _normalize_tokens(value: object, *, default: Sequence[str]) -> tuple[str, ...]:
    if isinstance(value, str):
        tokens = [part.strip().upper() for part in value.split(",")]
    elif isinstance(value, Sequence):
        tokens = [str(item).strip().upper() for item in value]
    else:
        tokens = []
    normalized = tuple(token for token in tokens if token)
    return normalized if normalized else tuple(default)


def _resolve_contracts(symbols: Sequence[str], params: Mapping[str, Any]) -> tuple[_ResolvedContract, ...]:
    mapping = normalize_mapping(params.get("symbol_conids") or params.get("conids"))
    contracts: list[_ResolvedContract] = []
    for symbol in symbols:
        raw_con_id = mapping.get(symbol) or mapping.get(symbol.upper())
        contracts.append(_ResolvedContract(symbol=symbol, con_id=_coerce_int(raw_con_id, None)))
    return tuple(contracts)


def _normalize_sample_items(value: object, *, source_id: str) -> tuple[RawNewsRecord, ...]:
    if not isinstance(value, Sequence):
        return ()

    normalized: list[RawNewsRecord] = []
    for index, raw in enumerate(value):
        if not isinstance(raw, Mapping):
            continue
        title = str(raw.get("title") or "").strip()
        if not title:
            continue
        summary = str(raw.get("summary") or raw.get("content") or title).strip()
        content = str(raw.get("content") or raw.get("detail") or raw.get("body") or "").strip()
        symbols = normalize_symbols(raw.get("symbols") or raw.get("symbol"))
        sentiment = _coerce_float(raw.get("sentiment"), 0.0)
        published_at = _coerce_datetime(
            raw.get("published_at") or raw.get("publishedAt") or raw.get("time")
        )
        provider = str(raw.get("provider") or raw.get("provider_code") or raw.get("providerCode") or "").strip()
        source_value = f"IB-{provider}" if provider else _source_from_title(title)

        normalized.append(
            RawNewsRecord(
                source=source_value,
                title=title,
                summary=summary,
                content=content or (summary if summary != title else None),
                symbols=symbols,
                sentiment=sentiment,
                published_at=published_at,
            )
        )
        if index >= 300:
            break
    return tuple(normalized)


def _coerce_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, (int, float)):
        result = datetime.fromtimestamp(float(value), tz=UTC)
    elif isinstance(value, str):
        token = value.strip()
        if not token:
            result = utc_now()
        else:
            try:
                result = datetime.fromisoformat(token)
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

def _coerce_int(value: object, default: int | None) -> int | None:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return default


def _coerce_float(value: object, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        try:
            return float(str(value).strip())
        except (TypeError, ValueError):
            return default


def _is_truthy(value: object, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    token = str(value).strip().lower()
    if not token:
        return default
    return token in {"1", "true", "yes", "on"}


def _source_from_title(title: str) -> str | None:
    token = str(title or "").strip()
    if not token:
        return None
    for separator in (" - ", " — ", " | "):
        if separator not in token:
            continue
        candidate = token.rsplit(separator, 1)[-1].strip()
        if candidate:
            return candidate
    return None


__all__ = ["IbNewsSource"]
