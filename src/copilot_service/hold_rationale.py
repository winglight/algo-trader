"""Explain a no-trade response using only frozen evidence and fixed wording."""
from datetime import timedelta

from ati_shared_sdk.common.copilot.facts import numeric
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds

from .conditional_advice import stamp

HOLD_LENSES = ('recent_closed_range', 'latest_closed_bar')


def _closed_tail(context):
    try:
        parts = [p for p in context['parts'] if p.get('kind') == 'market.bars'
                 and p.get('source') == 'market-data' and p.get('nativePath') == '/market/historical']
        if len(parts) != 1:
            return None, []
        part = parts[0]
        data, scope = part['data'], context['scope']
        interval = timedelta(seconds=require_fixed_bar_timeframe_seconds(scope['timeframe']))
        cutoff = stamp(data['windowEnd'])
        captured = stamp(context['capturedAt'])
        if (not scope.get('instrument') or data.get('symbol') != scope['instrument'].strip().upper()
                or data.get('timeframe') != scope['timeframe'] or interval <= timedelta(0)
                or not timedelta(0) <= captured - cutoff < interval):
            return None, []
        tail = []
        next_start = None
        for i in range(len(data['items']) - 1, max(-1, len(data['items']) - 5), -1):
            row = data['items'][i]
            try:
                start = stamp(row['timestamp'])
                end = stamp(row['end']) if row.get('is_closed') is True and row.get('end') else start + interval
                low, high, close = (numeric(row[name]) for name in ('low', 'high', 'close'))
            except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
                break
            if (row.get('is_closed') is False or end - start != interval or end > cutoff
                    or not 0 < low <= close <= high
                    or (next_start is None and not timedelta(0) <= cutoff - end < interval)
                    or (next_start is not None and next_start != end)):
                break
            tail.append((i, low, high, close))
            next_start = start
        return part, tail
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return None, []


def closed_bar_explanation(context, chinese, lens=None):
    """The optional model lens can select an observation, never assert a conclusion."""
    part, tail = _closed_tail(context)
    if not tail:
        return ('没有可核验的近期完结K线，无法判断多空哪一侧已有足够确认。'
                if chinese else 'Recent completed bars could not be verified, so neither direction can be assessed reliably.'), []
    latest, low, high, close = tail[0]

    def source(index, name):
        return dict(evidenceRef=part['id'], pointer=f'/items/{index}/{name}')

    def fact(id, index, name, comparison=None):
        return dict(id=id, label=id, operation='difference' if comparison else 'value',
                    sources=[source(index, name), *([source(*comparison)] if comparison else [])])

    # The optional reference is checked against the exact native part. Never
    # accept model-invented levels, words, directions or technical conclusions.
    latest_only = (isinstance(lens, dict) and set(lens) == {'kind', 'evidenceRef'}
                   and lens['kind'] == 'latest_closed_bar' and lens['evidenceRef'] == part['id'])
    if len(tail) >= 3 and not latest_only:
        lower = min(tail[1:], key=lambda row: row[1])
        upper = max(tail[1:], key=lambda row: row[2])
        if lower[1] <= close <= upper[2]:
            message = ('最新完结收盘 {{fact:close}} 仍在此前连续K线的观测区间内'
                       '（{{fact:lower}} 至 {{fact:upper}}）。这一根既没有收破区间下沿，也没有收上区间上沿；'
                       '先等区间外的完结收盘，再重新评估。'
                       if chinese else 'The latest completed close ({{fact:close}}) is still inside the preceding bars’ observed range '
                       '({{fact:lower}} to {{fact:upper}}). That close is not below the range for shorts '
                       'or above it for longs. A completed close outside that range would warrant reassessment.')
            return message, [fact('close', latest, 'close'), fact('lower', lower[0], 'low'), fact('upper', upper[0], 'high')]
        beyond_upper = close > upper[2]
        boundary = upper if beyond_upper else lower
        edge = ('上沿' if beyond_upper else '下沿') if chinese else ('upper' if beyond_upper else 'lower')
        message = (f'最新完结收盘 {{{{fact:close}}}} 越过了此前区间的{edge}（{{{{fact:boundary}}}}）。'
                   '这只说明这一根收在区间外，尚不能从这一根判断价格能否站稳；需要后续完结K线确认。'
                   if chinese else f'The latest completed close ({{{{fact:close}}}}) is outside the {edge} edge of the preceding range '
                   '({{fact:boundary}}). This shows where that bar closed, not whether price will hold outside the range. '
                   'A later completed bar would help confirm whether the move is sustained.')
        return message, [fact('close', latest, 'close'), fact('boundary', boundary[0], 'high' if beyond_upper else 'low')]

    if low < close < high:
        left, right = close - low, high - close
        if left == right:
            message = ('最新完结K线收在本根区间的中点；这一根没有给出足够的多空方向证据。'
                       if chinese else 'The latest completed bar closed at its midpoint, which does not establish a direction on its own.')
            return message, [fact('close', latest, 'close')]
        message = ('最新完结收盘 {{fact:close}} 仍在本根区间内，距低点 {{fact:fromLow}} 点，距高点 {{fact:fromHigh}} 点。'
                   '它更靠近' + ('低点' if left < right else '高点') +
                   '，但这一根不能单独确认向下跌破或向上收复；需结合更多完结K线再判断。'
                   if chinese else 'The completed bar closed at {{fact:close}}, {{fact:fromLow}} points above its low and '
                   '{{fact:fromHigh}} points below its high. The close is nearer the ' + ('low' if left < right else 'high') +
                   ', but one bar does not confirm a downside break or an upside recovery. Look for confirmation in later completed bars.')
        return message, [fact('close', latest, 'close'), fact('fromLow', latest, 'close', (latest, 'low')),
                         fact('fromHigh', latest, 'high', (latest, 'close'))]
    if low == high:
        return ('最新完结K线没有价格区间，单凭这一根不能判断突破或延续。'
                if chinese else 'The latest completed bar has no price range, so it cannot establish a breakout or follow-through on its own.'), []
    if chinese:
        edge = '高点' if close == high else '低点'
        return f'最新完结收盘位于本根K线的{edge}，但这不是收破此前区间的证据；需要结合其他完结K线再判断。', []
    edge = 'high' if close == high else 'low'
    return (f'The latest completed close is at that bar’s {edge}. That does not prove a break of the prior range; '
            'look for confirmation in other completed bars.'), []
