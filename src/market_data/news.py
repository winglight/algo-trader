"""FinancialJuice ingestion owned by the Market Data service."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable, Mapping
from xml.etree import ElementTree

from cryptography.fernet import Fernet, InvalidToken
import httpx


LOGGER = logging.getLogger(__name__)
FINANCIALJUICE_RSS_URL = "https://www.financialjuice.com/feed.ashx?xy=rss"
FINANCIALJUICE_RSS_MIN_POLL_SECONDS = 300
FINANCIALJUICE_USER_AGENT = "Mozilla/5.0 (compatible; ATI-MarketData/1.0; +https://github.com/broyustudio/algo-trader-intelligence)"
_FUTURE_CONTRACT_SUFFIX = re.compile(r"[FGHJKMNQUVXZ]\d{1,2}$", re.I)
_CASHTAG = re.compile(r"\$([A-Z][A-Z0-9.]{0,9})\b", re.I)
_ALIASES: dict[str, tuple[str, ...]] = {
    "MNQ": ("MNQ", "NQ", "NASDAQ 100", "NASDAQ-100", "NAS 100"),
    "NQ": ("NQ", "NASDAQ 100", "NASDAQ-100", "NAS 100"),
    "MES": ("MES", "ES", "S&P 500", "SP 500"),
    "ES": ("ES", "S&P 500", "SP 500"),
    "MYM": ("MYM", "YM", "DOW 30", "DOW JONES"),
    "YM": ("YM", "DOW 30", "DOW JONES"),
    "M2K": ("M2K", "RTY", "RUSSELL 2000"),
    "RTY": ("RTY", "RUSSELL 2000"),
    "CL": ("CL", "WTI", "CRUDE OIL"),
    "GC": ("GC", "GOLD"),
}


def _utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 10_000_000_000:
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str) and value.strip():
        token = value.strip()
        try:
            parsed = datetime.fromisoformat(token.replace("Z", "+00:00"))
        except ValueError:
            try:
                from email.utils import parsedate_to_datetime

                parsed = parsedate_to_datetime(token)
            except (TypeError, ValueError):
                return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def canonical_root(symbol: str) -> str:
    token = str(symbol or "").strip().upper()
    return _FUTURE_CONTRACT_SUFFIX.sub("", token) or token


@dataclass(slots=True)
class MarketNewsItem:
    id: str
    source: str
    title: str
    summary: str | None
    publishedAt: str
    url: str
    labels: list[str]

    def payload(self, symbol: str | None = None) -> dict[str, Any]:
        result = asdict(self)
        if symbol:
            result["matchedSymbol"] = canonical_root(symbol)
            result["matchReason"] = "canonical_symbol_alias"
        return result


@dataclass(slots=True)
class FinancialJuiceSettings:
    enabled: bool = True
    mode: str = "auto"
    api_url: str = ""
    api_token: str = ""
    poll_interval_seconds: int = 30


class FinancialJuiceSettingsStore:
    """Persist the provider token encrypted and never expose it from read APIs."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._directory.mkdir(parents=True, exist_ok=True)
        self._path = directory / "financialjuice.settings.enc"
        self._key_path = directory / "financialjuice.key"

    def _fernet(self) -> Fernet:
        if not self._key_path.exists():
            self._key_path.write_bytes(Fernet.generate_key())
            self._key_path.chmod(0o600)
        return Fernet(self._key_path.read_bytes().strip())

    def load(self) -> FinancialJuiceSettings:
        if not self._path.exists():
            return FinancialJuiceSettings()
        try:
            decoded = self._fernet().decrypt(self._path.read_bytes())
            raw = json.loads(decoded.decode("utf-8"))
            return FinancialJuiceSettings(
                enabled=bool(raw.get("enabled", True)),
                mode=str(raw.get("mode") or "auto"),
                api_url=str(raw.get("api_url") or ""),
                api_token=str(raw.get("api_token") or ""),
                poll_interval_seconds=max(15, int(raw.get("poll_interval_seconds") or 30)),
            )
        except (InvalidToken, ValueError, TypeError, json.JSONDecodeError):
            LOGGER.warning("Unable to read FinancialJuice settings; using defaults")
            return FinancialJuiceSettings()

    def save(self, settings: FinancialJuiceSettings) -> None:
        payload = json.dumps(asdict(settings), separators=(",", ":")).encode("utf-8")
        self._path.write_bytes(self._fernet().encrypt(payload))
        self._path.chmod(0o600)


class MarketNewsRepository:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS market_news (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT,
                published_at TEXT NOT NULL,
                url TEXT NOT NULL,
                labels_json TEXT NOT NULL
            )
            """
        )
        self._connection.commit()

    def upsert(self, items: Iterable[MarketNewsItem]) -> None:
        rows = [
            (
                item.id,
                item.source,
                item.title,
                item.summary,
                item.publishedAt,
                item.url,
                json.dumps(item.labels),
            )
            for item in items
        ]
        if rows:
            self._connection.executemany(
                """
                INSERT INTO market_news(id, source, title, summary, published_at, url, labels_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title,
                    summary=excluded.summary,
                    published_at=excluded.published_at,
                    url=excluded.url,
                    labels_json=excluded.labels_json
                """,
                rows,
            )
        cutoff = (datetime.now(UTC) - timedelta(hours=72)).isoformat()
        self._connection.execute("DELETE FROM market_news WHERE published_at < ?", (cutoff,))
        self._connection.commit()

    def all_recent(self, *, hours: int = 24) -> list[MarketNewsItem]:
        cutoff = (datetime.now(UTC) - timedelta(hours=max(1, hours))).isoformat()
        rows = self._connection.execute(
            "SELECT * FROM market_news WHERE published_at >= ? ORDER BY published_at DESC",
            (cutoff,),
        ).fetchall()
        return [
            MarketNewsItem(
                id=row["id"],
                source=row["source"],
                title=row["title"],
                summary=row["summary"],
                publishedAt=row["published_at"],
                url=row["url"],
                labels=list(json.loads(row["labels_json"] or "[]")),
            )
            for row in rows
        ]

    def get(self, item_id: str) -> MarketNewsItem | None:
        row = self._connection.execute(
            "SELECT * FROM market_news WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            return None
        return MarketNewsItem(
            id=row["id"],
            source=row["source"],
            title=row["title"],
            summary=row["summary"],
            publishedAt=row["published_at"],
            url=row["url"],
            labels=list(json.loads(row["labels_json"] or "[]")),
        )

    def close(self) -> None:
        self._connection.close()


def _matches_symbol(item: MarketNewsItem, symbol: str) -> bool:
    root = canonical_root(symbol)
    searchable = " ".join([item.title, item.summary or "", *item.labels]).upper()
    cashtags = {match.upper() for match in _CASHTAG.findall(searchable)}
    if root in cashtags:
        return True
    aliases = _ALIASES.get(root, (root,))
    return any(re.search(rf"(?<![A-Z0-9]){re.escape(alias)}(?![A-Z0-9])", searchable) for alias in aliases)


def _rss_items(content: bytes) -> list[MarketNewsItem]:
    root = ElementTree.fromstring(content)
    items: list[MarketNewsItem] = []
    for element in root.findall("./channel/item"):
        title = str(element.findtext("title") or "").removeprefix("FinancialJuice:").strip()
        published = _utc(element.findtext("pubDate"))
        guid = str(element.findtext("guid") or "").strip()
        url = str(element.findtext("link") or "").strip()
        if not title or published is None or not url:
            continue
        if not guid:
            guid = f"{title}|{published.isoformat()}"
        stable_id = hashlib.sha256(guid.encode()).hexdigest()[:24]
        summary = str(element.findtext("description") or "").strip() or None
        items.append(
            MarketNewsItem(
                id=f"financialjuice:{stable_id}",
                source="financialjuice",
                title=title,
                summary=summary,
                publishedAt=published.isoformat(),
                url=url,
                labels=[],
            )
        )
    return items


def _json_items(payload: Any) -> list[MarketNewsItem]:
    if isinstance(payload, Mapping):
        candidates = payload.get("items") or payload.get("news") or payload.get("data") or []
    else:
        candidates = payload
    if not isinstance(candidates, list):
        return []
    items: list[MarketNewsItem] = []
    for raw in candidates:
        if not isinstance(raw, Mapping):
            continue
        title = str(raw.get("title") or raw.get("Title") or "").strip()
        published = _utc(
            raw.get("publishedAt")
            or raw.get("DatePublished")
            or raw.get("timestamp")
            or raw.get("date")
        )
        url = str(raw.get("url") or raw.get("URL") or raw.get("link") or "").strip()
        raw_id = raw.get("id") or raw.get("NewsID") or raw.get("guid")
        if not title or published is None or not url:
            continue
        item_key = str(raw_id or f"{title}|{published.isoformat()}")
        item_id = hashlib.sha256(item_key.encode()).hexdigest()[:24]
        raw_labels = raw.get("labels") or raw.get("Labels") or []
        labels = [str(label) for label in raw_labels] if isinstance(raw_labels, list) else [str(raw_labels)]
        summary = str(raw.get("summary") or raw.get("description") or "").strip() or None
        items.append(
            MarketNewsItem(
                id=f"financialjuice:{item_id}",
                source="financialjuice",
                title=title,
                summary=summary,
                publishedAt=published.isoformat(),
                url=url,
                labels=labels,
            )
        )
    return items


class MarketNewsService:
    def __init__(
        self,
        directory: Path,
        *,
        publisher: Any | None = None,
        channel_prefix: str = "",
    ) -> None:
        self.settings_store = FinancialJuiceSettingsStore(directory)
        self.repository = MarketNewsRepository(directory / "market-news.sqlite3")
        self._publisher = publisher
        self._channel_prefix = str(channel_prefix or "").strip()
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._refresh_lock = asyncio.Lock()
        self._watched_symbols: set[str] = set()
        self._revisions: dict[str, tuple[str, int]] = {}
        self.last_success_at: datetime | None = None
        self.last_error: str | None = None
        self.active_provider: str | None = None
        self._consecutive_failures = 0
        self._retry_after_seconds: float | None = None

    def public_settings(self) -> dict[str, Any]:
        settings = self.settings_store.load()
        return {
            "enabled": settings.enabled,
            "mode": settings.mode,
            "apiUrl": settings.api_url,
            "credentialConfigured": bool(settings.api_token),
            "credentialMask": "••••••••" if settings.api_token else None,
            "pollIntervalSeconds": settings.poll_interval_seconds,
            "activeProvider": self.active_provider,
            "lastSuccessAt": self.last_success_at.isoformat() if self.last_success_at else None,
            "lastError": self.last_error,
        }

    def update_settings(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        current = self.settings_store.load()
        token = payload.get("apiToken")
        settings = FinancialJuiceSettings(
            enabled=bool(payload.get("enabled", current.enabled)),
            mode=str(payload.get("mode") or current.mode).lower(),
            api_url=str(payload.get("apiUrl") if "apiUrl" in payload else current.api_url).strip(),
            api_token=(str(token).strip() if token is not None and str(token).strip() else current.api_token),
            poll_interval_seconds=max(
                15,
                int(payload.get("pollIntervalSeconds") or current.poll_interval_seconds),
            ),
        )
        if settings.mode not in {"auto", "api", "rss"}:
            raise ValueError("mode must be auto, api, or rss")
        self.settings_store.save(settings)
        self._wake.set()
        return self.public_settings()

    def delete_credential(self) -> dict[str, Any]:
        settings = self.settings_store.load()
        settings.api_token = ""
        self.settings_store.save(settings)
        self._wake.set()
        return self.public_settings()

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="financialjuice-news")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self.repository.close()

    async def _fetch(self) -> tuple[list[MarketNewsItem], str]:
        settings = self.settings_store.load()
        use_api = settings.mode == "api" or (
            settings.mode == "auto" and bool(settings.api_url and settings.api_token)
        )
        url = settings.api_url if use_api else FINANCIALJUICE_RSS_URL
        headers = {
            "Accept": "application/json" if use_api else "application/rss+xml",
            "User-Agent": FINANCIALJUICE_USER_AGENT,
        }
        if use_api:
            if not settings.api_url or not settings.api_token:
                raise ValueError("FinancialJuice API URL and credential are required")
            headers["Authorization"] = f"Bearer {settings.api_token}"
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return (
                _json_items(response.json()) if use_api else _rss_items(response.content),
                "api" if use_api else "rss",
            )

    async def refresh(self) -> int:
        async with self._refresh_lock:
            settings = self.settings_store.load()
            if not settings.enabled:
                return 0
            try:
                items, provider = await self._fetch()
                self.repository.upsert(items)
                self.last_success_at = datetime.now(UTC)
                self.last_error = None
                self.active_provider = provider
                self._consecutive_failures = 0
                self._retry_after_seconds = None
                await self._publish_watched()
                return len(items)
            except Exception as exc:
                self.last_error = str(exc)
                self._consecutive_failures += 1
                self._retry_after_seconds = None
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                    retry_after = exc.response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            self._retry_after_seconds = max(1.0, float(retry_after))
                        except ValueError:
                            self._retry_after_seconds = None
                LOGGER.warning("FinancialJuice refresh failed: %s", exc)
                raise

    def list_for_symbol(self, symbol: str, *, limit: int = 10) -> dict[str, Any]:
        normalized = str(symbol).strip().upper()
        self._watched_symbols.add(normalized)
        items = [
            item.payload(normalized)
            for item in self.repository.all_recent(hours=24)
            if _matches_symbol(item, normalized)
        ][: max(1, min(10, int(limit)))]
        signature = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()
        previous_signature, revision = self._revisions.get(normalized, ("", 0))
        if signature != previous_signature:
            revision += 1
            self._revisions[normalized] = (signature, revision)
        return {
            "schemaVersion": "market_news_list.v1",
            "symbol": normalized,
            "revision": revision,
            "asOf": datetime.now(UTC).isoformat(),
            "items": items,
            "activeProvider": self.active_provider,
            "lastError": self.last_error if not items else None,
        }

    async def _publish_watched(self) -> None:
        if self._publisher is None:
            return
        for symbol in tuple(self._watched_symbols):
            before = self._revisions.get(symbol, ("", 0))[1]
            payload = self.list_for_symbol(symbol)
            if payload["revision"] == before:
                continue
            await self._publisher.publish(
                f"{self._channel_prefix}market.news-{symbol}",
                payload,
            )

    def _next_poll_seconds(self, settings: FinancialJuiceSettings) -> float:
        uses_public_rss = settings.mode == "rss" or (
            settings.mode == "auto" and not (settings.api_url and settings.api_token)
        )
        poll_seconds = max(15, settings.poll_interval_seconds)
        if uses_public_rss:
            poll_seconds = max(poll_seconds, FINANCIALJUICE_RSS_MIN_POLL_SECONDS)
        if self._consecutive_failures:
            backoff = min(3600, 60 * (2 ** min(self._consecutive_failures - 1, 6)))
            poll_seconds = max(poll_seconds, self._retry_after_seconds or backoff)
        return float(poll_seconds)

    async def _run(self) -> None:
        while True:
            settings = self.settings_store.load()
            if settings.enabled:
                try:
                    await self.refresh()
                except Exception:
                    pass
            poll_seconds = self._next_poll_seconds(settings)
            try:
                await asyncio.wait_for(
                    self._wake.wait(),
                    timeout=poll_seconds,
                )
                self._wake.clear()
            except asyncio.TimeoutError:
                pass


__all__ = [
    "FINANCIALJUICE_RSS_URL",
    "FinancialJuiceSettings",
    "MarketNewsItem",
    "MarketNewsService",
    "canonical_root",
]
