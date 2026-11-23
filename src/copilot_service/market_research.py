"""Plan market research locally and retrieve a bounded public headline snapshot."""

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
import re
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx

from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile, exact_session_schedule
from ati_shared_sdk.common.workflow_timeframes import workflow_timeframe_seconds


NEWS_URL = 'https://news.google.com/rss/search'
EASTERN = ZoneInfo('America/New_York')
INDEX_TOPICS = {
    'MNQ': 'Nasdaq', 'NQ': 'Nasdaq', 'QQQ': 'Nasdaq',
    'MES': '"S&P 500"', 'ES': '"S&P 500"', 'SPY': '"S&P 500"',
    'MYM': '"Dow Jones"', 'YM': '"Dow Jones"', 'DIA': '"Dow Jones"',
    'M2K': '"Russell 2000"', 'RTY': '"Russell 2000"', 'IWM': '"Russell 2000"',
}
_SYMBOL = r'[A-Z][A-Z0-9]{0,11}(?:[./-][A-Z0-9]{1,8})?'
_INDEX = re.compile(r'(?<![A-Z0-9])(?:MNQ|MES|MYM|M2K|NQ|ES|YM|RTY)(?:1!|[FGHJKMNQUVXZ][0-9]{1,4})?(?![A-Z0-9])')
_DATE = re.compile(r'(?<!\d)(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})(?:日)?(?!\d)')
_PREVIOUS = re.compile(r'昨日|昨天|昨晚|上一(?:个)?交易日|上个交易日|\byesterday\b|\blast (?:trading )?(?:day|session)\b', re.I)
_WEEK = re.compile(r'上周|本周|这周|周线|周级|周[ＫK]|\b(?:weekly|(?:last|this) week|1w)\b', re.I)
_DAY = re.compile(r'今天|今日|当日|日线|日级|日度|日[ＫK]|日涨跌|(?:日内|单日)涨跌|收盘价|收盘涨跌|全天|交易日|\b(?:daily|today|1d|day[- ]level|session close|daily close|close[- ]to[- ]close)\b', re.I)
_FOUR_HOUR = re.compile(r'(?:四|4)小时|\b(?:4h|four[- ]hour)\b', re.I)
_MARKET = re.compile(r'涨|跌|跳水|反弹|回调|走势|复盘|行情|异动|盘前|盘后|催化|驱动|资讯|新闻|归因|\b(?:rally|rallied|rose|rise|risen|plunge\w*|fell|drop\w*|spik\w*|jump\w*|surge\w*|down|up|sell[- ]?off|crash\w*|mov(?:e\w*|ing)|outlook|catalyst\w*|news|headlines|market recap)\b', re.I)
_CAUSE = re.compile(r'为什么|为何|怎么会|什么(?:消息|催化)|原因|发生了什么|\b(?:why|what (?:happened|caused|drove|triggered)|explain (?:this|the|today.s) (?:move|rally|drop|jump|spike))\b', re.I)
_WHAT_HAPPENED = re.compile(r'(?:刚才|现在|刚刚)?\s*发生了什么|what (?:just )?happened(?: to (?:the )?(?:market|price|chart))?', re.I)
_TRADE_REQUEST = re.compile(
    r'(?:交易|条件|入场|做多|做空)\s*(?:计划|方案|建议)|(?:能不能|可以|应该|要不要|现在要)\s*(?:交易|做多|做空|追多|追空|追涨|追跌|入场|买|卖|开仓|平仓)|'
    r'\b(?:trade|trading|entry|conditional|breakout)\s+(?:plans?|recommendations?)\b|'
    r'\b(?:should|can|could) (?:I|we) (?:buy|sell|long|short|trade|enter|exit|take)\b', re.I)


@dataclass(frozen=True)
class MarketResearch:
    timeframes: tuple[str, ...]
    queries: tuple[str, ...]
    start: datetime
    end: datetime
    focus_date: date | None
    basis: str
    session_close: datetime | None = None

    def window(self):
        return dict(start_time=self.start.isoformat(), end_time=self.end.isoformat(),
                    date=self.focus_date.isoformat() if self.focus_date else None, basis=self.basis,
                    session_close_time=self.session_close.isoformat() if self.session_close else None,
                    requestedTimeframes=list(self.timeframes), newsRequested=bool(self.queries))


def mentioned_index(question):
    matches = {match.removesuffix('1!') for match in _INDEX.findall(question or '')}
    return next(iter(matches)) if len(matches) == 1 else None


def higher_chart_timeframes(timeframe):
    selected = workflow_timeframe_seconds(timeframe)
    if selected is None:
        return ()
    higher = tuple(frame for frame in ('1h', '4h', '1d', '1w') if workflow_timeframe_seconds(frame) > selected)
    # A recent daily close can still provide context if intraday aggregates lag.
    return (higher[0], '1d') if '1d' in higher[1:] else higher[:1]


def is_market_explanation(question, symbol):
    """Identify explicit requests for market attribution, including live moves."""
    question = (question or '').strip().rstrip('。？?！!').strip()
    if _TRADE_REQUEST.search(question):
        return False
    return bool((_CAUSE.search(question) and _MARKET.search(question))
                or (symbol and _WHAT_HAPPENED.fullmatch(question)))


def plan_market_research(question, symbol, now):
    if not question or not isinstance(symbol, str):
        return None
    ticker = symbol.strip().upper().rsplit(':', 1)[-1]
    root = re.sub(r'(?:1!|[FGHJKMNQUVXZ][0-9]{1,4})$', '', ticker)
    topic = INDEX_TOPICS.get(ticker) or INDEX_TOPICS.get(root)
    if not topic and not re.fullmatch(_SYMBOL, ticker):
        return None

    explicit = _DATE.search(question)
    previous = bool(_PREVIOUS.search(question))
    weekly = bool(_WEEK.search(question))
    daily = previous or bool(explicit or _DAY.search(question))
    timeframes = ('1d', '4h', '1w') if daily or weekly else ('4h',) if _FOUR_HOUR.search(question) else ()
    causal = is_market_explanation(question, symbol)
    intraday_cause = causal and not (daily or weekly)
    market_news = bool(_MARKET.search(question)) or causal
    if not (timeframes or market_news):
        return None

    local = now.astimezone(EASTERN)
    today = local.date()
    close = focus = None
    start, end = local - timedelta(hours=48), local
    basis = 'recent publication window (US Eastern time)'
    if intraday_cause:
        start = local - timedelta(hours=4)
        basis = 'intraday catalyst publication window (US Eastern time)'
    if explicit:
        try:
            focus = date(*map(int, explicit.groups()))
        except ValueError:
            pass
    elif previous:
        profile = exact_session_profile('US_EQUITIES', 'RTH', '', '1d')
        schedule = exact_session_schedule(profile, '', now - timedelta(days=10), now)
        completed = [row for row in schedule['sessions'] if row['sessionClose'] <= now]
        if completed:
            row = completed[-1]
            focus, close = date.fromisoformat(row['date']), row['sessionClose']
    elif re.search(r'今天|今日|\btoday\b', question, re.I):
        focus = today
    elif re.search(r'上周|本周|这周|\b(?:last|this) week\b', question, re.I):
        monday = today - timedelta(days=today.weekday())
        if re.search(r'上周|\blast week\b', question, re.I):
            monday -= timedelta(days=7)
        start = datetime.combine(monday, time.min, EASTERN)
        end = min(local, start + timedelta(days=7))
        basis = 'requested week (US Eastern time)'
    if focus:
        start = datetime.combine(focus - timedelta(days=1), time(16), EASTERN)
        end = min(local, datetime.combine(focus + timedelta(days=1), time.min, EASTERN))
        basis = 'latest completed US cash-equity session (news reference)' if close else 'requested date (US Eastern time)'

    queries = ()
    if intraday_cause:
        market = f'{topic} futures' if topic else f'"{ticker}" stock'
        company_events = ('(Nvidia OR semiconductor) (announces OR shares OR board OR CEO)' if topic == 'Nasdaq'
                          else f'{market} (announcement OR earnings OR leadership)')
        queries = (f'{market} (jump OR surge OR plunge OR selloff)', company_events,
                   f'{market} (Fed OR Treasury OR economic data)')
    elif market_news and start < end:
        queries = (f'{topic} futures market', f'{topic} earnings stocks', f'{topic} Fed Treasury yields') if topic else (
            f'"{ticker}" stock market', f'"{ticker}" earnings news', 'US stocks Fed Treasury yields',
        )
    return MarketResearch(timeframes, queries,
                          start.astimezone(timezone.utc), end.astimezone(timezone.utc), focus, basis, close)


def safe_news_url(url):
    if not url or len(url) > 1500 or re.search(r'[\s<>\\\x00-\x1f\x7f]', url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == 'https' and parsed.netloc == 'news.google.com' and parsed.path.startswith(('/rss/articles/', '/articles/'))


class ExternalNewsClient:
    def __init__(self, *, transport=None):
        self.transport = transport

    async def search(self, research):
        async with httpx.AsyncClient(transport=self.transport, timeout=5, trust_env=False) as client:
            results = await asyncio.gather(*(self._read(client, query, research) for query in research.queries),
                                           return_exceptions=True)
        items, seen = [], set()
        feeds = 0
        for articles in results:
            if isinstance(articles, BaseException):
                if not isinstance(articles, (TimeoutError, httpx.HTTPError, ValueError, ElementTree.ParseError)):
                    raise articles
                continue
            feeds += 1
            added = 0
            for article in articles:
                key = re.sub(r'\W+', ' ', article['title'].casefold()).strip()
                if key in seen or article['url'] in seen:
                    continue
                seen.update((key, article['url']))
                items.append(dict(article, citation='news_' + chr(ord('a') + len(items))))
                added += 1
                if added == 3:
                    break
        return dict(items=items, returnedFeeds=feeds, requestedFeeds=len(results))

    @staticmethod
    async def _read(client, query, research):
        start = research.start.astimezone(EASTERN).date() - timedelta(days=1)
        end = research.end.astimezone(EASTERN).date() + timedelta(days=1)
        params = dict(q=f'{query} after:{start} before:{end}', hl='en-US', gl='US', ceid='US:en')
        raw = bytearray()
        async with asyncio.timeout(6), client.stream('GET', NEWS_URL, params=params) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > 512 * 1024:
                    raise ValueError('Oversized RSS response')
        xml = raw.decode('utf-8-sig')
        if '<!DOCTYPE' in xml or '<!ENTITY' in xml or '\x00' in xml:
            raise ValueError('Unexpected RSS declaration')
        channel = ElementTree.fromstring(xml).find('channel')
        if channel is None:
            raise ValueError('Missing RSS channel')
        items = []
        for entry in channel.findall('item'):
            title = ' '.join(entry.findtext('title', '').split())[:320]
            publisher = ' '.join(entry.findtext('source', '').split())[:100]
            url = entry.findtext('link', '').strip()
            try:
                stamp = parsedate_to_datetime(entry.findtext('pubDate', ''))
            except (ValueError, TypeError, OverflowError):
                continue
            if title and publisher and safe_news_url(url) and stamp.utcoffset() is not None and research.start <= stamp <= research.end:
                items.append(dict(title=title.removesuffix(' - ' + publisher), publisher=publisher,
                                  url=url, published_time=stamp.astimezone(timezone.utc).isoformat()))
        return items
