"""Web crawler source implementation (list/detail pipeline)."""

from __future__ import annotations

import asyncio
import html
import re
from datetime import UTC
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from time import perf_counter
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

import httpx
from playwright.sync_api import sync_playwright

from src.news_service.background.ingestor import RawNewsRecord

from .base import NewsSource, SourceExecutionError, SourceFetchResult, SourceRequestTrace, normalize_mapping, normalize_symbols, utc_now

_HREF_PATTERN = re.compile(r"href=['\"]([^'\"]+)['\"]", re.IGNORECASE)
_TAG_PATTERN = re.compile(r"<[^>]+>")
_TITLE_PATTERN = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_H1_PATTERN = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_PARAGRAPH_PATTERN = re.compile(r"<p[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
_CONTENT_ENCODED_PATTERN = re.compile(r"<content:encoded\b[^>]*>(.*?)</content:encoded>", re.IGNORECASE | re.DOTALL)
_UPPER_TOKEN_PATTERN = re.compile(r"\b[A-Z]{2,6}\b")
_RSS_ITEM_PATTERN = re.compile(r"<item\b[^>]*>(.*?)</item>", re.IGNORECASE | re.DOTALL)
_RSS_TITLE_PATTERN = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_RSS_LINK_PATTERN = re.compile(r"<link\b[^>]*>(.*?)</link>", re.IGNORECASE | re.DOTALL)
_RSS_DESCRIPTION_PATTERN = re.compile(r"<description\b[^>]*>(.*?)</description>", re.IGNORECASE | re.DOTALL)
_RSS_PUBDATE_PATTERN = re.compile(r"<pubDate\b[^>]*>(.*?)</pubDate>", re.IGNORECASE | re.DOTALL)
_RSS_SOURCE_PATTERN = re.compile(r"<source\b[^>]*>(.*?)</source>", re.IGNORECASE | re.DOTALL)
_CDATA_PATTERN = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.IGNORECASE | re.DOTALL)
_BLOCKED_PAGE_MARKERS = (
    "Please enable JS and disable any ad blocker",
    "DataDome CAPTCHA",
    "captcha-delivery.com",
)
_DETAIL_ERROR_MARKERS = (
    "requested url / was not found on this server",
    "404 not found",
    "page not found",
    "access denied",
    "enable javascript",
    "please enable js",
)
_RECENT_NEWS_HOURS = 24


class CrawlerNewsSource(NewsSource):
    """Two-stage crawler source: list pages -> detail pages."""

    async def fetch(
        self,
        *,
        overrides: Mapping[str, Any] | None = None,
        limit: int = 20,
    ) -> SourceFetchResult:
        params = self.resolve_params(overrides)
        configured_symbols = normalize_symbols(params.get("symbols") or params.get("symbol"))
        explicit_list_urls = _normalize_urls(params.get("list_urls") or params.get("listUrls"))
        list_urls = [
            url
            for url in explicit_list_urls
            if not configured_symbols
            or not _infer_symbols_from_list_url(url, configured_symbols)
            or any(symbol in configured_symbols for symbol in _infer_symbols_from_list_url(url, configured_symbols))
        ]
        if not list_urls and configured_symbols:
            list_urls = _build_google_news_urls(configured_symbols)
        if not list_urls:
            raise SourceExecutionError(
                error_class="missing_list_urls",
                message="Crawler source requires list_urls or symbols",
            )

        mock_pages = normalize_mapping(params.get("mock_pages") or params.get("mockPages"))
        timeout_seconds = _coerce_float(params.get("request_timeout_seconds"), 8.0)
        max_details = max(1, _coerce_int(params.get("max_detail_pages"), max(limit, 1)))
        enable_browser_fallback = _coerce_bool(
            params.get("enable_browser_fallback") if "enable_browser_fallback" in params else params.get("enableBrowserFallback"),
            False,
        )
        enable_rendered_detail_fallback = _coerce_bool(
            params.get("enable_rendered_detail_fallback")
            if "enable_rendered_detail_fallback" in params
            else params.get("enableRenderedDetailFallback"),
            True,
        )
        rss_detail_enrichment_limit = max(
            0,
            _coerce_int(
                params.get("rss_detail_enrichment_limit")
                if "rss_detail_enrichment_limit" in params
                else params.get("rssDetailEnrichmentLimit"),
                min(limit, 5),
            ),
        )

        traces: list[SourceRequestTrace] = []
        detail_urls: list[str] = []
        records: list[RawNewsRecord] = []
        rss_candidates: list[tuple[RawNewsRecord, str]] = []
        rss_item_count = 0
        blocked_targets: list[str] = []
        symbol_mapping = normalize_mapping(params.get("symbols_mapping") or params.get("symbolsMapping"))

        async with httpx.AsyncClient(
            timeout=timeout_seconds,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/123.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "application/rss+xml, application/xml, text/html;q=0.9, */*;q=0.8",
            },
        ) as client:
            for list_url in list_urls:
                page, trace = await _fetch_page(
                    client,
                    list_url,
                    mock_pages=mock_pages,
                    symbol=None,
                    allow_browser_fallback=enable_browser_fallback,
                )
                traces.append(trace)
                if trace.status == "blocked":
                    blocked_targets.append(list_url)
                if page is None:
                    continue
                rss_entries = _extract_rss_entries(
                    page,
                    mapping=symbol_mapping,
                    fallback_symbols=(),
                )
                rss_item_count += len(rss_entries)
                for record, link in rss_entries:
                    filtered_symbols = _filter_symbols(record.symbols, configured_symbols)
                    if configured_symbols and not filtered_symbols:
                        continue
                    rss_candidates.append(
                        (
                            RawNewsRecord(
                                source=record.source,
                                title=record.title,
                                summary=record.summary,
                                content=record.content,
                                symbols=filtered_symbols,
                                sentiment=record.sentiment,
                                published_at=record.published_at,
                            ),
                            link,
                        )
                    )
                if len(records) >= limit:
                    continue
                links = _extract_links(page, base_url=list_url)
                detail_urls.extend(links)

            selected_rss_entries = _select_recent_rss_entries(rss_candidates, limit=limit)
            if selected_rss_entries:
                selected_records = [entry[0] for entry in selected_rss_entries]
                link_mapping = {
                    entry[0].title: entry[1]
                    for entry in selected_rss_entries
                    if entry[0].title and entry[1]
                }
                enriched_records = await _enrich_rss_details(
                    client,
                    selected_records,
                    link_mapping=link_mapping,
                    mock_pages=mock_pages,
                    detail_enrichment_limit=rss_detail_enrichment_limit,
                    enable_rendered_detail_fallback=enable_rendered_detail_fallback,
                    allow_browser_fallback=enable_browser_fallback,
                )
                records.extend(enriched_records)

            deduped_detail_urls = _dedupe_urls(detail_urls)
            if not deduped_detail_urls:
                deduped_detail_urls = list(list_urls)
            deduped_detail_urls = deduped_detail_urls[:max_details]

            for detail_url in deduped_detail_urls:
                if len(records) >= limit:
                    break
                page, trace = await _fetch_page(
                    client,
                    detail_url,
                    mock_pages=mock_pages,
                    symbol=None,
                    allow_browser_fallback=enable_browser_fallback,
                )
                traces.append(trace)
                if trace.status == "blocked":
                    blocked_targets.append(detail_url)
                if page is None:
                    continue
                title = _extract_text(page, _TITLE_PATTERN) or _extract_text(page, _H1_PATTERN)
                if not title:
                    continue
                summary = _extract_text(page, _PARAGRAPH_PATTERN) or title
                if not _is_meaningful_text(summary):
                    continue
                detail_text = ""
                if enable_rendered_detail_fallback and detail_url not in mock_pages:
                    detail_text = await _fetch_rendered_article_detail(detail_url, title=title)
                if not _is_better_detail(detail_text, title):
                    detail_text = _extract_detail_text(page)
                symbols = _resolve_symbols(
                    title=title,
                    summary=summary,
                    mapping=symbol_mapping,
                    fallback_symbols=(),
                )
                symbols = _filter_symbols(symbols, configured_symbols)
                if configured_symbols and not symbols:
                    continue

                records.append(
                    RawNewsRecord(
                        source=_source_from_title(title),
                        title=title,
                        summary=summary,
                        content=detail_text if _is_better_detail(detail_text, title) else None,
                        symbols=symbols,
                        sentiment=0.0,
                        published_at=utc_now().replace(tzinfo=UTC),
                    )
                )

        diagnostics = {
            "list_urls": list_urls,
            "detail_urls": deduped_detail_urls,
            "rss_item_count": rss_item_count,
            "blocked_targets": blocked_targets,
            "list_selector": params.get("list_selector") or params.get("listSelector"),
            "detail_selector": params.get("detail_selector") or params.get("detailSelector"),
            "headless": _coerce_bool(params.get("headless"), True),
            "enable_browser_fallback": enable_browser_fallback,
            "enable_rendered_detail_fallback": enable_rendered_detail_fallback,
            "rss_detail_enrichment_limit": rss_detail_enrichment_limit,
        }

        if not records and blocked_targets:
            raise SourceExecutionError(
                error_class="blocked_by_antibot",
                message="Upstream site blocked automated access",
            )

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
    allow_browser_fallback: bool = True,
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
        transport = "http"
        if allow_browser_fallback and _page_requires_browser(text):
            rendered = await _fetch_page_in_browser(url)
            if rendered:
                text = rendered
                transport = "browser"
        if _page_is_blocked(text):
            status = "blocked"
            error_class = "blocked_by_antibot"
    except Exception as exc:
        text = None
        status = "error"
        error_class = exc.__class__.__name__
        transport = "http"
        if allow_browser_fallback:
            rendered = await _fetch_page_in_browser(url)
            if rendered:
                text = rendered
                transport = "browser"
                if _page_is_blocked(text):
                    status = "blocked"
                    error_class = "blocked_by_antibot"
                else:
                    status = "ok"
                    error_class = None

    latency = round((perf_counter() - started) * 1000.0, 3)
    trace = SourceRequestTrace(
        target=url,
        symbol=symbol,
        latency_ms=latency,
        status=status,
        error_class=error_class,
        item_count=1 if text else 0,
        details={"transport": transport},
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
    fallback_symbols: Sequence[str] | None = None,
) -> list[str]:
    combined = f"{title} {summary}"
    symbols: set[str] = set()

    for token, mapped in mapping.items():
        if not token:
            continue
        token_pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(token.upper())}(?![A-Z0-9])")
        if token_pattern.search(combined.upper()):
            for symbol in _as_symbol_list(mapped):
                symbols.add(symbol)

    if not symbols:
        for symbol in _UPPER_TOKEN_PATTERN.findall(combined.upper()):
            if symbol not in {"THE", "WITH", "FROM", "THIS", "THAT"}:
                symbols.add(symbol)
            if len(symbols) >= 3:
                break
    if not symbols and fallback_symbols:
        for fallback in fallback_symbols:
            token = str(fallback).strip().upper()
            if token:
                symbols.add(token)

    return sorted(symbols)


def _filter_symbols(symbols: Sequence[str], allowed: Sequence[str]) -> list[str]:
    normalized_allowed = {str(item).strip().upper() for item in allowed if str(item).strip()}
    if not normalized_allowed:
        return [str(item).strip().upper() for item in symbols if str(item).strip()]
    return [
        token
        for token in (str(item).strip().upper() for item in symbols)
        if token and token in normalized_allowed
    ]


def _filter_records_by_symbols(
    records: Sequence[RawNewsRecord],
    allowed: Sequence[str],
) -> list[RawNewsRecord]:
    normalized_allowed = {str(item).strip().upper() for item in allowed if str(item).strip()}
    if not normalized_allowed:
        return list(records)
    filtered: list[RawNewsRecord] = []
    for record in records:
        symbols = _filter_symbols(record.symbols, tuple(normalized_allowed))
        if not symbols:
            continue
        filtered.append(
            RawNewsRecord(
                source=record.source,
                title=record.title,
                summary=record.summary,
                content=record.content,
                symbols=symbols,
                sentiment=record.sentiment,
                published_at=record.published_at,
            )
        )
    return filtered


def _is_meaningful_text(value: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    if text.lower().startswith("crawler headline:"):
        return False
    return len(text) >= 20


def _extract_rss_entries(
    page: str,
    *,
    mapping: Mapping[str, Any],
    fallback_symbols: Sequence[str],
) -> list[tuple[RawNewsRecord, str]]:
    records: list[tuple[RawNewsRecord, str]] = []
    for block in _RSS_ITEM_PATTERN.findall(page):
        title = _clean_fragment(_extract_fragment(block, _RSS_TITLE_PATTERN))
        if not title:
            continue
        summary = _clean_fragment(_extract_fragment(block, _RSS_DESCRIPTION_PATTERN)) or title
        content_encoded = _clean_fragment(_extract_fragment(block, _CONTENT_ENCODED_PATTERN))
        source = _clean_fragment(_extract_fragment(block, _RSS_SOURCE_PATTERN))
        if not source:
            source = _source_from_title(title) or ""
        symbols = _resolve_symbols(
            title=title,
            summary=summary,
            mapping=mapping,
            fallback_symbols=fallback_symbols,
        )
        published_at = _parse_rss_pubdate(_extract_fragment(block, _RSS_PUBDATE_PATTERN))
        link = _clean_fragment(_extract_fragment(block, _RSS_LINK_PATTERN))
        records.append(
            (
                RawNewsRecord(
                    source=source or None,
                    title=title if not link else f"{title}",
                    summary=summary,
                    content=content_encoded if _is_better_detail(content_encoded, title) else None,
                    symbols=symbols,
                    sentiment=0.0,
                    published_at=published_at,
                ),
                link,
            )
        )
    return records


def _select_recent_rss_entries(
    entries: Sequence[tuple[RawNewsRecord, str]],
    *,
    limit: int,
) -> list[tuple[RawNewsRecord, str]]:
    ranked = sorted(entries, key=lambda entry: entry[0].published_at, reverse=True)
    cutoff = datetime.now(UTC) - timedelta(hours=_RECENT_NEWS_HOURS)
    seen: set[str] = set()
    selected: list[tuple[RawNewsRecord, str]] = []
    for record, link in ranked:
        if record.published_at.astimezone(UTC) < cutoff:
            continue
        fingerprint = f"{record.title.strip().lower()}|{record.published_at.isoformat()}"
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        selected.append((record, link))
        if len(selected) >= limit:
            break
    return selected


async def _enrich_rss_details(
    client: httpx.AsyncClient,
    records: Sequence[RawNewsRecord],
    *,
    link_mapping: Mapping[str, str],
    mock_pages: Mapping[str, Any],
    detail_enrichment_limit: int,
    enable_rendered_detail_fallback: bool,
    allow_browser_fallback: bool,
) -> list[RawNewsRecord]:
    enriched: list[RawNewsRecord] = []
    for index, record in enumerate(records):
        link = str(link_mapping.get(record.title) or "").strip()
        content = str(record.content or "").strip()
        has_content = _is_better_detail(content, record.title)
        if index < detail_enrichment_limit and link and not has_content:
            page, _ = await _fetch_page(
                client,
                link,
                mock_pages=mock_pages,
                symbol=None,
                allow_browser_fallback=allow_browser_fallback,
            )
            detail = ""
            if enable_rendered_detail_fallback and link not in mock_pages:
                detail = await _fetch_rendered_article_detail(link, title=record.title)
            if page and not _is_better_detail(detail, record.title):
                detail = _extract_detail_text(page)
                if not _is_better_detail(detail, record.title):
                    resolved_link = _extract_external_article_link(page, base_url=link)
                    if resolved_link and resolved_link != link:
                        if enable_rendered_detail_fallback and resolved_link not in mock_pages:
                            detail = await _fetch_rendered_article_detail(resolved_link, title=record.title)
                        article_page, _ = await _fetch_page(
                            client,
                            resolved_link,
                            mock_pages=mock_pages,
                            symbol=None,
                            allow_browser_fallback=allow_browser_fallback,
                        )
                        if article_page and not _is_better_detail(detail, record.title):
                            detail = _extract_detail_text(article_page)
                if _is_better_detail(detail, record.title):
                    content = detail
        enriched.append(
            RawNewsRecord(
                source=record.source,
                title=record.title,
                summary=record.summary,
                content=content or None,
                symbols=record.symbols,
                sentiment=record.sentiment,
                published_at=record.published_at,
            )
        )
    return enriched


def _extract_detail_text(page: str) -> str:
    article_match = re.search(r"<article\b[^>]*>(.*?)</article>", page, re.IGNORECASE | re.DOTALL)
    if article_match is not None:
        article_text = _extract_detail_text_from_fragment(article_match.group(1))
        if article_text:
            return article_text
    main_match = re.search(r"<main\b[^>]*>(.*?)</main>", page, re.IGNORECASE | re.DOTALL)
    if main_match is not None:
        main_text = _extract_detail_text_from_fragment(main_match.group(1))
        if main_text:
            return main_text
    return _extract_detail_text_from_fragment(page)


def _extract_detail_text_from_fragment(fragment: str) -> str:
    paragraphs = [_clean_fragment(item) for item in _PARAGRAPH_PATTERN.findall(fragment)]
    candidates = [
        segment
        for segment in paragraphs
        if len(segment) >= 30 and not _looks_like_error_detail(segment)
    ]
    if candidates:
        return " ".join(candidates).strip()
    encoded = _clean_fragment(_extract_fragment(fragment, _CONTENT_ENCODED_PATTERN))
    return "" if _looks_like_error_detail(encoded) else encoded.strip()


async def _fetch_rendered_article_detail(url: str, *, title: str) -> str:
    return await asyncio.to_thread(_fetch_rendered_article_detail_sync, url, title)


def _fetch_rendered_article_detail_sync(url: str, title: str) -> str:
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/123.0.0.0 Safari/537.36"
                ),
                locale="en-US",
                timezone_id="America/New_York",
                viewport={"width": 1400, "height": 1000},
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            _wait_for_article_page(page)
            html_page = page.content()
            detail = _extract_detail_text(html_page)
            if not _is_better_detail(detail, title):
                detail = _extract_detail_from_dom(page)
            if _is_better_detail(detail, title):
                browser.close()
                return detail

            external_link = _extract_external_article_link(html_page, base_url=page.url)
            if external_link:
                page.goto(external_link, wait_until="domcontentloaded", timeout=30000)
                _wait_for_article_page(page)
                html_page = page.content()
                detail = _extract_detail_text(html_page)
                if not _is_better_detail(detail, title):
                    detail = _extract_detail_from_dom(page)
                if _is_better_detail(detail, title):
                    browser.close()
                    return detail

            hrefs = page.locator("a[href]").evaluate_all("(nodes) => nodes.map((node) => node.href)")
            for candidate in hrefs:
                token = str(candidate or "").strip()
                if not token:
                    continue
                parsed = urlparse(token)
                if parsed.scheme not in {"http", "https"}:
                    continue
                host = parsed.netloc.lower()
                if (
                    host.endswith("news.google.com")
                    or host.endswith("google.com")
                    or host.endswith("googleusercontent.com")
                ):
                    continue
                if parsed.path in {"", "/"}:
                    continue
                try:
                    page.goto(token, wait_until="domcontentloaded", timeout=30000)
                    _wait_for_article_page(page)
                except Exception:
                    continue
                html_page = page.content()
                detail = _extract_detail_text(html_page)
                if not _is_better_detail(detail, title):
                    detail = _extract_detail_from_dom(page)
                if _is_better_detail(detail, title):
                    browser.close()
                    return detail
            browser.close()
    except Exception:
        return ""
    return ""


async def _fetch_page_in_browser(url: str) -> str | None:
    return await asyncio.to_thread(_fetch_page_in_browser_sync, url)


def _fetch_page_in_browser_sync(url: str) -> str | None:
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/123.0.0.0 Safari/537.36"
                ),
                locale="en-US",
                timezone_id="America/New_York",
                viewport={"width": 1400, "height": 1000},
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            _wait_for_article_page(page)
            content = page.content()
            browser.close()
            return content
    except Exception:
        return None


def _page_requires_browser(page: str | None) -> bool:
    token = str(page or "")
    if not token:
        return True
    return any(marker in token for marker in _BLOCKED_PAGE_MARKERS)


def _page_is_blocked(page: str | None) -> bool:
    token = str(page or "")
    if not token:
        return False
    return any(marker in token for marker in _BLOCKED_PAGE_MARKERS)


def _extract_external_article_link(page: str, *, base_url: str) -> str | None:
    meta_refresh = re.search(
        r"<meta[^>]+http-equiv=['\"]refresh['\"][^>]+content=['\"][^;]+;\s*url=([^'\"]+)['\"]",
        page,
        re.IGNORECASE,
    )
    if meta_refresh is not None:
        candidate = html.unescape(meta_refresh.group(1).strip())
        if candidate:
            resolved = urljoin(base_url, candidate)
            parsed = urlparse(resolved)
            if parsed.scheme in {"http", "https"} and parsed.netloc and not parsed.netloc.lower().endswith(("google.com", "news.google.com", "googleusercontent.com")):
                return resolved
    canonical = re.search(r"<link[^>]+rel=['\"]canonical['\"][^>]+href=['\"]([^'\"]+)['\"]", page, re.IGNORECASE)
    if canonical is not None:
        candidate = html.unescape(canonical.group(1).strip())
        if candidate:
            parsed = urlparse(candidate)
            if parsed.scheme in {"http", "https"} and parsed.netloc and not parsed.netloc.lower().endswith(("google.com", "news.google.com", "googleusercontent.com")):
                return candidate
    for link in _extract_links(page, base_url=base_url):
        parsed = urlparse(link)
        if parsed.scheme not in {"http", "https"}:
            continue
        host = parsed.netloc.lower()
        if not host or host.endswith("news.google.com") or host.endswith("google.com") or host.endswith("googleusercontent.com"):
            continue
        if parsed.path in {"", "/"}:
            continue
        return link
    return None


def _is_better_detail(detail: str, title: str) -> bool:
    text = _clean_fragment(detail).strip()
    if len(text) < 60:
        return False
    if _looks_like_error_detail(text):
        return False
    normalized_text = " ".join(text.split()).lower()
    normalized_title = " ".join(title.split()).lower()
    return normalized_text != normalized_title


def _looks_like_error_detail(detail: str) -> bool:
    token = _clean_fragment(detail).strip().lower()
    if not token:
        return True
    return any(marker in token for marker in _DETAIL_ERROR_MARKERS)


def _extract_detail_from_dom(page) -> str:
    try:
        blocks = page.locator("article, main, [role='main']").evaluate_all(
            "(nodes) => nodes.map((node) => (node.innerText || node.textContent || '').trim()).filter(Boolean)"
        )
    except Exception:
        blocks = []
    if not blocks:
        try:
            blocks = page.locator("article p, main p, [role='main'] p").evaluate_all(
                "(nodes) => nodes.map((node) => (node.textContent || '').trim()).filter((text) => text.length >= 40)"
            )
        except Exception:
            blocks = []
    cleaned = [
        _clean_fragment(str(item))
        for item in blocks
        if _clean_fragment(str(item)) and not _looks_like_error_detail(str(item))
    ]
    if cleaned:
        return " ".join(cleaned).strip()
    return ""


def _wait_for_article_page(page) -> None:
    for _ in range(8):
        try:
            paragraph_count = page.locator("article p, main p, [role='main'] p").count()
        except Exception:
            paragraph_count = 0
        if paragraph_count > 0:
            return
        current_url = str(getattr(page, "url", "") or "")
        if current_url and "news.google.com" not in current_url.lower():
            page.wait_for_timeout(1000)
            try:
                paragraph_count = page.locator("article p, main p, [role='main'] p").count()
            except Exception:
                paragraph_count = 0
            if paragraph_count > 0:
                return
        page.wait_for_timeout(1000)


def _infer_symbols_from_list_url(url: str, allowed_symbols: Sequence[str]) -> list[str]:
    if not allowed_symbols:
        return []
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    raw_query = " ".join(query.get("q", []))
    tokenized = raw_query.upper()
    matched: list[str] = []
    for symbol in allowed_symbols:
        candidate = str(symbol).strip().upper()
        if not candidate:
            continue
        if candidate in tokenized:
            matched.append(candidate)
    return matched


def _extract_fragment(text: str, pattern: re.Pattern[str]) -> str:
    match = pattern.search(text)
    if match is None:
        return ""
    return match.group(1)


def _clean_fragment(value: str) -> str:
    if not value:
        return ""
    unwrapped = _CDATA_PATTERN.sub(r"\1", value)
    decoded = html.unescape(unwrapped)
    cleaned = _TAG_PATTERN.sub(" ", decoded)
    return " ".join(cleaned.split())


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


def _parse_rss_pubdate(value: str) -> Any:
    token = value.strip()
    if not token:
        return utc_now().replace(tzinfo=UTC)
    try:
        parsed = parsedate_to_datetime(token)
    except (TypeError, ValueError):
        return utc_now().replace(tzinfo=UTC)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _build_google_news_urls(symbols: Sequence[str]) -> list[str]:
    urls: list[str] = []
    for symbol in symbols:
        token = str(symbol).strip().upper()
        if not token:
            continue
        queries = _build_symbol_queries(token)
        for query_text in queries:
            query = quote_plus(query_text)
            urls.append(f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en")
    return urls


def _build_symbol_queries(symbol: str) -> list[str]:
    if symbol in {"NQ", "MNQ"}:
        return [f"{symbol} futures", "Nasdaq futures", "Nasdaq 100", "QQQ stock", "Invesco QQQ"]
    if symbol in {"ES", "MES"}:
        return [f"{symbol} futures", "S&P 500 futures", "SPY stock", "SPDR S&P 500 ETF"]
    if symbol in {"RTY", "M2K"}:
        return [f"{symbol} futures", "Russell 2000 futures", "IWM stock", "iShares Russell 2000 ETF"]
    return [f"{symbol} stock"]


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
