"""Read the public FinancialJuice headline feed for the chart panel."""

import asyncio
import hashlib
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from time import monotonic
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx


FINANCIALJUICE_RSS_URL = "https://www.financialjuice.com/feed.ashx?xy=rss"
_FEED_CACHE_SECONDS = 60.0
_FUTURES_SUFFIX = re.compile(r"[FGHJKMNQUVXZ]\d{1,2}$")
_FUTURES_ALIASES = {
    "MNQ": ("NQ", "QQQ", "NASDAQ 100", "NASDAQ-100", "NAS 100"),
    "NQ": ("MNQ", "QQQ", "NASDAQ 100", "NASDAQ-100", "NAS 100"),
    "MES": ("ES", "SPY", "S&P 500", "SP 500"),
    "ES": ("MES", "SPY", "S&P 500", "SP 500"),
    "MYM": ("YM", "DIA", "DOW 30", "DOW JONES"),
    "YM": ("MYM", "DIA", "DOW 30", "DOW JONES"),
    "M2K": ("RTY", "IWM", "RUSSELL 2000"),
    "RTY": ("M2K", "IWM", "RUSSELL 2000"),
    "CL": ("WTI", "CRUDE OIL"),
    "GC": ("GOLD",),
}
_EQUITY_MARKET = re.compile(
    r"\b(?:equities|equity (?:prices|futures|markets?)|stock markets?|stock (?:futures|indexes|indices)|"
    r"(?:us|u\.s\.|global|european|asian|japan(?:ese)?|china|chinese|taiwan) stocks|"
    r"wall st(?:reet)?|s&p\s*500|nasdaq|dow(?: jones)?|russell\s*2000|"
    r"stoxx\s*600|nikkei|hang seng|ftse\s*100|market wrap)\b", re.I,
)
_EQUITY_SECTOR = re.compile(
    r"\b(?:sectors?|semiconductors?|chipmakers?|(?:ai|advanced) chips|chip stocks|big tech|"
    r"(?:tech(?:nology)?|bank(?:ing)?|financial|energy|healthcare|pharma|"
    r"retail|industrial|utility|consumer|defen[sc]e) (?:stocks?|shares|companies|earnings))\b",
    re.I,
)


class FinancialJuiceError(RuntimeError):
    pass


class FinancialJuiceFeed:
    def __init__(self) -> None:
        self._refresh_lock = asyncio.Lock()
        self._channel: ElementTree.Element | None = None
        self._expires_at = 0.0

    async def recent_headlines(self, symbol: str, *, limit: int, include_context: bool = False) -> dict[str, object]:
        channel = await self._read_channel()
        return _select_headlines(channel, symbol=symbol, limit=limit, now=datetime.now(UTC),
                                 include_context=include_context)

    async def article(self, article_id: str) -> dict[str, str] | None:
        channel = await self._read_channel()
        for published_at, item_id, title, entry in _recent_entries(channel, now=datetime.now(UTC)):
            if item_id != article_id:
                continue
            body = entry.findtext('{http://purl.org/rss/1.0/modules/content/}encoded') or entry.findtext('description', '')
            parser = _ArticleText()
            parser.feed(body)
            parser.close()
            source_url = entry.findtext('link', '').strip()
            try:
                parsed_url = urlsplit(source_url)
                if parsed_url.scheme not in {'http', 'https'} or not parsed_url.hostname:
                    source_url = ''
            except ValueError:
                source_url = ''
            return {
                'article_id': item_id, 'title': title, 'source': 'FinancialJuice',
                'published_at': published_at.isoformat(), 'source_url': source_url,
                'content': '\n'.join(line.strip() for line in ''.join(parser.parts).splitlines() if line.strip()),
            }
        return None

    async def _read_channel(self) -> ElementTree.Element:
        # All chart symbols share one upstream feed. Refresh only on demand.
        async with self._refresh_lock:
            if self._channel is None or monotonic() >= self._expires_at:
                self._channel = await _fetch_channel()
                self._expires_at = monotonic() + _FEED_CACHE_SECONDS
            return self._channel


class _ArticleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.hidden = True
        elif tag in {'p', 'br', 'div', 'li'}:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in {'script', 'style'}:
            self.hidden = False
        elif tag in {'p', 'div', 'li'}:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


async def _fetch_channel() -> ElementTree.Element:
    try:
        async with asyncio.timeout(8.0), httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(FINANCIALJUICE_RSS_URL)
            response.raise_for_status()
        channel = ElementTree.fromstring(response.content).find("channel")
        if channel is None:
            raise ValueError("Expected a FinancialJuice RSS channel")
        return channel
    except (TimeoutError, httpx.HTTPError, ElementTree.ParseError, ValueError) as exc:
        raise FinancialJuiceError("FinancialJuice news is temporarily unavailable") from exc


def _recent_entries(channel: ElementTree.Element, *, now: datetime):
    cutoff = now - timedelta(hours=24)
    for entry in channel.findall("item"):
        title = entry.findtext("title", "").removeprefix("FinancialJuice:").strip()
        try:
            published_at = parsedate_to_datetime(entry.findtext("pubDate", ""))
            if published_at.tzinfo is None:
                published_at = published_at.replace(tzinfo=UTC)
            published_at = published_at.astimezone(UTC)
        except (ValueError, TypeError, OverflowError):
            continue
        if not title or not cutoff <= published_at <= now:
            continue
        key = entry.findtext("guid", "").strip() or f"{title}|{published_at.isoformat()}"
        article_id = hashlib.sha256(key.encode()).hexdigest()[:24]
        yield published_at, article_id, title, entry


def _select_headlines(
    channel: ElementTree.Element, *, symbol: str, limit: int, now: datetime,
    include_context: bool = False,
) -> dict[str, object]:
    root = _FUTURES_SUFFIX.sub("", symbol)
    if root not in _FUTURES_ALIASES:
        root = symbol
    aliases = _FUTURES_ALIASES.get(root, ())
    terms = "|".join(map(re.escape, (root, *aliases)))
    symbol_pattern = re.compile(rf"(?<![\w.])(?:{terms})(?![\w.])", re.I if aliases else 0)
    articles: dict[str, tuple[datetime, str | None, dict[str, str]]] = {}
    for published_at, article_id, title, entry in _recent_entries(channel, now=now):
        matches = bool(symbol_pattern.search(f"{title} {entry.findtext('description', '')}"))
        topic = "symbol" if matches else None
        if include_context and topic is None:
            context = " ".join([title, *(category.text or "" for category in entry.findall("category"))])
            if _EQUITY_SECTOR.search(context):
                topic = "sector"
            elif _EQUITY_MARKET.search(context):
                topic = "market"
        articles.setdefault(article_id, (published_at, topic, {
            "article_id": article_id,
            "title": title,
            "published_at": published_at.isoformat(),
            "source": "FinancialJuice",
        }))

    recent = sorted(articles.values(), key=lambda article: article[0], reverse=True)
    if include_context:
        eligible = [dict(item, topic=topic) for _, topic, item in recent if topic is not None]
        # Leave a place for each available topic before filling remaining
        # space by recency, so a burst of ticker headlines can't hide context.
        selected = set()
        for topic in ("symbol", "market", "sector"):
            if len(selected) == limit:
                break
            if (item := next((story for story in eligible if story["topic"] == topic), None)) is not None:
                selected.add(item["article_id"])
        for item in eligible:
            if len(selected) == limit:
                break
            selected.add(item["article_id"])
        items = [item for item in eligible if item["article_id"] in selected]
        topics = {item["topic"] for item in items}
        scope = "mixed" if "symbol" in topics and len(topics) > 1 else "symbol" if "symbol" in topics else "market"
        return {"scope": scope, "items": items}
    matching = [item for _, topic, item in recent if topic == "symbol"]
    return {
        "scope": "symbol" if matching else "market",
        "items": (matching or [item for _, _, item in recent])[:limit],
    }
