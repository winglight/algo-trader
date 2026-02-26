"""Web crawler source implementation (list/detail pipeline)."""

from __future__ import annotations

import html
import re
from datetime import UTC
from time import perf_counter
from typing import Any, Mapping, Sequence
from urllib.parse import urljoin

import httpx

from src.news_service.background.ingestor import RawNewsRecord

from .base import NewsSource, SourceExecutionError, SourceFetchResult, SourceRequestTrace, normalize_mapping, utc_now

_HREF_PATTERN = re.compile(r"href=['\"]([^'\"]+)['\"]", re.IGNORECASE)
_TAG_PATTERN = re.compile(r"<[^>]+>")
_TITLE_PATTERN = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_H1_PATTERN = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_PARAGRAPH_PATTERN = re.compile(r"<p[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
_UPPER_TOKEN_PATTERN = re.compile(r"\b[A-Z]{2,6}\b")


class CrawlerNewsSource(NewsSource):
    """Two-stage crawler source: list pages -> detail pages."""

    async def fetch(
        self,
        *,
        overrides: Mapping[str, Any] | None = None,
        limit: int = 20,
    ) -> SourceFetchResult:
        params = self.resolve_params(overrides)
        list_urls = _normalize_urls(params.get("list_urls") or params.get("listUrls"))
        if not list_urls:
            raise SourceExecutionError(
                error_class="missing_list_urls",
                message="Crawler source requires list_urls",
            )

        mock_pages = normalize_mapping(params.get("mock_pages") or params.get("mockPages"))
        timeout_seconds = _coerce_float(params.get("request_timeout_seconds"), 8.0)
        max_details = max(1, _coerce_int(params.get("max_detail_pages"), max(limit, 1)))

        traces: list[SourceRequestTrace] = []
        detail_urls: list[str] = []

        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            for list_url in list_urls:
                page, trace = await _fetch_page(
                    client,
                    list_url,
                    mock_pages=mock_pages,
                    symbol=None,
                )
                traces.append(trace)
                if page is None:
                    continue
                links = _extract_links(page, base_url=list_url)
                detail_urls.extend(links)

            deduped_detail_urls = _dedupe_urls(detail_urls)
            if not deduped_detail_urls:
                deduped_detail_urls = list(list_urls)
            deduped_detail_urls = deduped_detail_urls[:max_details]

            records: list[RawNewsRecord] = []
            for detail_url in deduped_detail_urls:
                if len(records) >= limit:
                    break
                page, trace = await _fetch_page(
                    client,
                    detail_url,
                    mock_pages=mock_pages,
                    symbol=None,
                )
                traces.append(trace)
                if page is None:
                    continue
                title = _extract_text(page, _TITLE_PATTERN) or _extract_text(page, _H1_PATTERN)
                if not title:
                    title = f"Crawler headline: {detail_url}"
                summary = _extract_text(page, _PARAGRAPH_PATTERN) or title
                symbols = _resolve_symbols(
                    title=title,
                    summary=summary,
                    mapping=normalize_mapping(params.get("symbols_mapping") or params.get("symbolsMapping")),
                )

                records.append(
                    RawNewsRecord(
                        source=self.settings.source_id,
                        title=title,
                        summary=summary,
                        symbols=symbols,
                        sentiment=0.0,
                        published_at=utc_now().replace(tzinfo=UTC),
                    )
                )

        diagnostics = {
            "list_urls": list_urls,
            "detail_urls": deduped_detail_urls,
            "list_selector": params.get("list_selector") or params.get("listSelector"),
            "detail_selector": params.get("detail_selector") or params.get("detailSelector"),
            "headless": _coerce_bool(params.get("headless"), True),
        }

        return SourceFetchResult(
            source_id=self.settings.source_id,
            source_type=self.settings.type,
            records=tuple(records),
            request_traces=tuple(traces),
            diagnostics=diagnostics,
        )


async def _fetch_page(
    client: httpx.AsyncClient,
    url: str,
    *,
    mock_pages: Mapping[str, Any],
    symbol: str | None,
) -> tuple[str | None, SourceRequestTrace]:
    started = perf_counter()
    mock_value = mock_pages.get(url)
    if isinstance(mock_value, str):
        latency = round((perf_counter() - started) * 1000.0, 3)
        return mock_value, SourceRequestTrace(
            target=url,
            symbol=symbol,
            latency_ms=latency,
            status="ok",
            item_count=1,
            details={"transport": "mock"},
        )

    try:
        response = await client.get(url)
        response.raise_for_status()
        text = response.text
        status = "ok"
        error_class = None
    except Exception as exc:
        text = None
        status = "error"
        error_class = exc.__class__.__name__

    latency = round((perf_counter() - started) * 1000.0, 3)
    trace = SourceRequestTrace(
        target=url,
        symbol=symbol,
        latency_ms=latency,
        status=status,
        error_class=error_class,
        item_count=1 if text else 0,
        details={"transport": "http"},
    )
    return text, trace


def _extract_links(page: str, *, base_url: str) -> list[str]:
    links = [html.unescape(match.group(1).strip()) for match in _HREF_PATTERN.finditer(page)]
    return [urljoin(base_url, link) for link in links if link]


def _extract_text(page: str, pattern: re.Pattern[str]) -> str:
    match = pattern.search(page)
    if match is None:
        return ""
    raw = html.unescape(match.group(1))
    cleaned = _TAG_PATTERN.sub(" ", raw)
    return " ".join(cleaned.split())


def _resolve_symbols(
    *,
    title: str,
    summary: str,
    mapping: Mapping[str, Any],
) -> list[str]:
    combined = f"{title} {summary}"
    symbols: set[str] = set()

    for token, mapped in mapping.items():
        if token and token.lower() in combined.lower():
            for symbol in _as_symbol_list(mapped):
                symbols.add(symbol)

    if not symbols:
        for symbol in _UPPER_TOKEN_PATTERN.findall(combined.upper()):
            if symbol not in {"THE", "WITH", "FROM", "THIS", "THAT"}:
                symbols.add(symbol)
            if len(symbols) >= 3:
                break

    return sorted(symbols)


def _as_symbol_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        token = value.strip().upper()
        return [token] if token else []
    if not isinstance(value, Sequence):
        return []
    result: list[str] = []
    for item in value:
        token = str(item).strip().upper()
        if token:
            result.append(token)
    return result


def _normalize_urls(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        candidates = [part.strip() for part in value.split(",")]
    elif isinstance(value, Sequence):
        candidates = [str(item).strip() for item in value]
    else:
        return []
    return [item for item in candidates if item]


def _dedupe_urls(urls: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        result.append(url)
    return result


def _coerce_int(value: object, default: int) -> int:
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


def _coerce_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return default
    return text in {"1", "true", "yes", "on"}


__all__ = ["CrawlerNewsSource"]
