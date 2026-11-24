"""Describe recent price structure using the frozen native bar series."""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from ati_shared_sdk.common.copilot.facts import numeric
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds, workflow_timeframe_seconds

from .conditional_advice import COMPLETED_BAR_PATHS, stamp
from .market_research import higher_chart_timeframes

LOOKBACK = 24
MINIMUM_TREND_BARS = 8


@dataclass(frozen=True)
class Bar:
    index: int
    low: Decimal
    high: Decimal
    close: Decimal


def closed_bars(part, symbol, timeframe, captured, *, limit=LOOKBACK, continuous=False):
    """Read a bounded series in chronological order and identify gaps."""
    bars, gap = [], False
    try:
        data = part['data']
        interval = timedelta(seconds=require_fixed_bar_timeframe_seconds(timeframe))
        cutoff = stamp(data['windowEnd'])
        if (not symbol or data.get('symbol') != symbol or data.get('timeframe') != timeframe
                or not timedelta(0) <= captured - cutoff < interval):
            return bars, gap
        # Daily and weekly bars can end before a weekend or market holiday.
        max_age = interval if interval < timedelta(days=1) else max(interval * 2, timedelta(days=4))
        items = data['items']
        next_start = None
        for index in range(len(items) - 1, max(-1, len(items) - limit - 1), -1):
            row = items[index]
            start = stamp(row['timestamp'])
            end = stamp(row['end']) if row.get('is_closed') is True and row.get('end') else start + interval
            low, high, close = (numeric(row[name]) for name in ('low', 'high', 'close'))
            if (row.get('is_closed') is False or not start < end <= cutoff or not 0 < low <= close <= high
                    or (next_start is None and cutoff - end >= max_age)
                    or (next_start is not None and end > next_start)):
                break
            gap |= next_start is not None and end < next_start
            if gap and continuous:
                break
            bars.append(Bar(index, low, high, close))
            next_start = start
    except (ArithmeticError, AttributeError, IndexError, KeyError, TypeError, ValueError):
        pass
    return bars[::-1], gap


def _trend(bars, chinese):
    mid = len(bars) // 2
    earlier, later = bars[:mid], bars[mid:]
    prior_high, recent_high = (max(bar.high for bar in window) for window in (earlier, later))
    prior_low, recent_low = (min(bar.low for bar in window) for window in (earlier, later))
    if recent_high > prior_high and recent_low > prior_low:
        return '偏上行，后半段的高点和低点均抬高。' if chinese else 'Upward bias, with a higher high and a higher low in the later half.'
    if recent_high < prior_high and recent_low < prior_low:
        return '偏下行，后半段的高点和低点均下移。' if chinese else 'Downward bias, with a lower high and a lower low in the later half.'
    return '方向未一致，高点和低点未同步抬高或下移。' if chinese else 'Mixed structure. The highs and lows did not move in the same direction.'


def swing_points(bars):
    swing_lows, swing_highs = [], []
    for left, bar, right in zip(bars, bars[1:], bars[2:]):
        if bar.low < min(left.low, right.low):
            swing_lows.append(bar)
        if bar.high > max(left.high, right.high):
            swing_highs.append(bar)
    return swing_lows, swing_highs


def _levels(prior, close):
    """Use the closest confirmed swings, or the prior range edges on that side."""
    swing_lows, swing_highs = swing_points(prior)
    lower = min(prior, key=lambda bar: bar.low)
    upper = max(prior, key=lambda bar: bar.high)
    return (
        max((bar for bar in swing_lows if bar.low < close), key=lambda bar: bar.low, default=lower if lower.low < close else None),
        min((bar for bar in swing_highs if bar.high > close), key=lambda bar: bar.high, default=upper if upper.high > close else None),
    )


def _describe(part, bars, gap, chinese, *, prefix=''):
    facts = []

    def fact(name, field, bar=None):
        identity = prefix + name
        pointer = f'/items/{bar.index}/{field}' if bar else '/' + field
        facts.append(dict(id=identity, label=identity, operation='value',
                          sources=[dict(evidenceRef=part['id'], pointer=pointer)]))
        return '{{fact:' + identity + '}}'

    frame = fact('timeframe', 'timeframe')
    close = fact('close', 'close', bars[-1])
    message = [f'**{frame}** 最新完结收盘 {close}。' if chinese else f'**{frame}** Latest completed close {close}.']
    if len(bars) >= MINIMUM_TREND_BARS:
        message.append(_trend(bars, chinese))
        support, resistance = _levels(bars[:-1], bars[-1].close)
        for name, field, bar, zh in (('support', 'low', support, '支撑'),
                                     ('resistance', 'high', resistance, '阻力')):
            if bar is None:
                message.append(f'窗口内无可核验的{zh}位。' if chinese else
                               f'No {name} level was observed on that side in the window.')
            else:
                value = fact(name, field, bar)
                message.append(f'{zh}观察位 {value}。' if chinese else f'{name.capitalize()} to watch at {value}.')
    else:
        message.append('近期完结K线不足以判断趋势和支撑阻力。' if chinese else
                       'Too few recent completed bars to assess trend, support and resistance.')
    if len(bars) >= 3 and not prefix:
        prior = bars[:-1]
        lower = min(prior, key=lambda bar: bar.low)
        upper = max(prior, key=lambda bar: bar.high)
        closed_inside = lower.low <= bars[-1].close <= upper.high
        if closed_inside:
            bottom, top = fact('rangeLow', 'low', lower), fact('rangeHigh', 'high', upper)
            message.append(f'收盘仍在此前观测区间 {bottom} 至 {top} 内。' if chinese else
                           f'The close is still inside the preceding observed range ({bottom} to {top}).')
        else:
            above = bars[-1].close > upper.high
            edge = fact('rangeEdge', 'high' if above else 'low', upper if above else lower)
            message.append(
                f'收盘已越过此前区间{"上沿" if above else "下沿"} {edge}，需观察后续完结K线是否延续。'
                if chinese else
                f'The close is outside the {"upper" if above else "lower"} edge of the preceding range ({edge}). '
                'Watch later completed bars for follow-through.'
            )
    if prefix:
        start = fact('barStart', 'timestamp', bars[-1])
        message.append(f'最新完结K线始于 {start}。' if chinese else f'The latest completed bar began at {start}.')
    if gap:
        message.append('样本包含时间缺口。' if chinese else 'The sampled bars contain time gaps.')
    return ('' if chinese else ' ').join(message), facts


def closed_bar_explanation(context, chinese):
    """Give the chart read and corroborating higher timeframe when available."""
    unavailable = ('没有可核验的近期完结K线，趋势和支撑阻力暂无法评估。' if chinese else
                   'Recent completed bars could not be verified, so trend, support and resistance are unavailable.')
    try:
        scope = context['scope']
        symbol = scope['instrument'].strip().upper()
        timeframe = scope['timeframe']
        captured = stamp(context['capturedAt'])
        selected = require_fixed_bar_timeframe_seconds(timeframe)
        parts = [part for part in context['parts'] if part.get('source') == 'market-data'
                 and part.get('nativePath') in COMPLETED_BAR_PATHS]
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return unavailable, []

    primary = [part for part in parts if part.get('kind') == 'market.bars']
    message, facts = unavailable, []
    if len(primary) == 1:
        bars, gap = closed_bars(primary[0], symbol, timeframe, captured)
        if bars:
            message, facts = _describe(primary[0], bars, gap, chinese)

    higher_parts = []
    for part in parts:
        kind = part.get('kind', '')
        if kind.startswith('market.bars.'):
            frame = kind.removeprefix('market.bars.')
            seconds = workflow_timeframe_seconds(frame)
            if seconds is not None and seconds > selected:
                higher_parts.append((seconds, frame, part))
    for _, frame, part in sorted(higher_parts, key=lambda item: item[0]):
        bars, gap = closed_bars(part, symbol, frame, captured)
        if len(bars) >= MINIMUM_TREND_BARS:
            higher, references = _describe(part, bars, gap, chinese, prefix='higher_')
            return message + '\n\n' + higher, facts + references
    if higher_parts or higher_chart_timeframes(timeframe):
        message += ('\n\n更高周期缺少足够的近期完结K线。' if chinese else
                    '\n\nToo few recent completed bars to assess a higher timeframe.')
    return message, facts


def recent_price_move(context, chinese):
    """Find the largest adjacent close change in the recent verified chart bars."""
    try:
        scope = context['scope']
        captured = stamp(context['capturedAt'])
        part, = (part for part in context['parts'] if part.get('kind') == 'market.bars'
                 and part.get('source') == 'market-data' and part.get('nativePath') in COMPLETED_BAR_PATHS)
        bars, _ = closed_bars(part, scope['instrument'].strip().upper(), scope['timeframe'], captured,
                              limit=7, continuous=True)
    except (AttributeError, KeyError, TypeError, ValueError):
        return '', []
    if len(bars) < 2:
        return '', []
    before, after = max(zip(bars, bars[1:]), key=lambda pair: (abs(pair[1].close - pair[0].close), pair[1].index))

    def source(bar, key):
        return dict(evidenceRef=part['id'], pointer=f'/items/{bar.index}/{key}')

    earlier = source(before, 'close')
    later = source(after, 'close')
    facts = [dict(id=key, label=label, operation=operation, sources=sources) for key, label, operation, sources in (
        ('verified_bar_time', 'Bar start', 'value', [source(after, 'timestamp')]),
        ('verified_move_before', 'Previous close', 'value', [earlier]),
        ('verified_move_after', 'Observed close', 'value', [later]),
        ('verified_move_points', 'Change in points', 'difference', [later, earlier]),
    )]
    message = ('这路行情近期连续完结 K 线中，最大单根收盘变动出现在起始时间为 {{fact:verified_bar_time}} 的 K 线。'
               '收盘从 {{fact:verified_move_before}} 到 {{fact:verified_move_after}}，变动 {{fact:verified_move_points}} 点。'
               if chinese else 'In this feed, the largest recent bar-to-bar close change was on the bar that began at '
               '{{fact:verified_bar_time}}. Its close moved from {{fact:verified_move_before}} to '
               '{{fact:verified_move_after}}, a change of {{fact:verified_move_points}} points.')
    return message, facts
