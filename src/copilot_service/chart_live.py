"""Capture and describe the open chart bar and the most recent traded price."""

from datetime import timedelta

from ati_shared_sdk.common.copilot.facts import numeric, resolve_facts
from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_timeframe_token, require_fixed_bar_timeframe_seconds

from .conditional_advice import QUOTE_AGE, stamp

CURRENT_BAR_PATH = '/market/bar/latest'
HISTORICAL_BAR_PATH = '/market/historical'
PRICE_PATH = '/market/price/latest'
OHLC = ('open', 'high', 'low', 'close')


def project_current_bar(value, symbol, timeframe, at):
    """Accept a native bar only while its selected slot is in progress."""
    try:
        start = stamp(value['timestamp'])
        interval = timedelta(seconds=require_fixed_bar_timeframe_seconds(timeframe))
        end = stamp(value['end']) if value.get('end') else start + interval
        if (value.get('status') != 'ok' or value.get('symbol') != symbol.strip().upper()
                or value.get('is_closed') is True or not start <= at < end
                or not timedelta(0) < end - start <= interval
                or ('timeframe' in value and normalize_workflow_timeframe_token(value['timeframe'])
                    != normalize_workflow_timeframe_token(timeframe))):
            return None
        opened, high, low, close = (numeric(value[key]) for key in OHLC)
        if not 0 < low <= min(opened, close) <= max(opened, close) <= high:
            return None
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return None

    result = {key: value[key] for key in ('symbol', 'timestamp', *OHLC)}
    result.update(timeframe=timeframe, is_closed=False)
    try:
        if numeric(value.get('volume')) >= 0:
            result['volume'] = value['volume']
    except (ArithmeticError, ValueError):
        pass
    return result


def current_chart_bar(context):
    scope = (context or {}).get('scope', {})
    symbol = (scope.get('instrument') or '').strip().upper()
    return next((part for part in (context or {}).get('parts', [])
                 if part.get('kind') == 'market.current_bar' and part.get('source') == 'market-data'
                 and part.get('nativePath') in {CURRENT_BAR_PATH, HISTORICAL_BAR_PATH}
                 and part['data'].get('symbol') == symbol
                 and part['data'].get('timeframe') == scope.get('timeframe')), None)


def append_live_observations(result, context, user):
    scope = (context or {}).get('scope', {})
    if scope.get('domain') not in {'chart', 'trading'} or not scope.get('instrument') or not scope.get('timeframe'):
        return result
    chinese = any('\u4e00' <= char <= '\u9fff' for char in user)
    symbol = scope['instrument'].strip().upper()
    facts = []
    used = {fact['id'] for fact in result['facts']}

    def fact(part, field, key, label):
        identity = key
        suffix = 1
        while identity in used:
            identity = f'{key}_{suffix}'
            suffix += 1
        used.add(identity)
        facts.append(dict(id=identity, label=label, operation='value',
                          sources=[dict(evidenceRef=part['id'], pointer='/' + field)]))
        return '{{fact:' + identity + '}}'

    live = []
    current = current_chart_bar(context)
    if current:
        labels = ('开', '高', '低', '当前') if chinese else ('Open', 'High', 'Low', 'Last in bar')
        values = [f'{label} {fact(current, field, "live_" + field, label)}' for field, label in zip(OHLC, labels)]
        if 'volume' in current['data']:
            label = '累计量' if chinese else 'Volume so far'
            values.append(f'{label} {fact(current, "volume", "live_volume", label)}')
        else:
            values.append('累计量不可用' if chinese else 'Volume unavailable')
        move = numeric(current['data']['close']) - numeric(current['data']['open'])
        direction = ('较开盘走高。' if move > 0 else '较开盘走低。' if move < 0 else '目前持平于开盘价。') if chinese else (
            'Price is above the bar open.' if move > 0 else 'Price is below the bar open.' if move < 0 else 'Price is at the bar open.')
        live.append(('未完结 K 线 ' + '，'.join(values) + '。' if chinese else 'Forming bar ' + ', '.join(values) + '. ') + direction)
    elif any(key.startswith('MARKET_CURRENT_BAR_') for key in context.get('missingInputs', [])):
        live.append('当前未完结 K 线暂不可用。' if chinese else 'The forming bar is unavailable.')
    quote = next((part for part in context['parts'] if part.get('kind') == 'market.price'
                  and part.get('source') == 'market-data' and part.get('nativePath') == PRICE_PATH
                  and part['data'].get('symbol') == symbol), None)
    fresh = False
    if quote:
        data = quote['data']
        try:
            fresh = (data.get('price_source') == 'last' and numeric(data['price']) > 0
                     and timedelta(0) <= stamp(context['capturedAt']) - stamp(data['timestamp']) <= QUOTE_AGE)
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            fresh = False
        if fresh:
            price = fact(quote, 'price', 'live_trade', '最新成交价' if chinese else 'Latest trade')
            time = fact(quote, 'timestamp', 'live_trade_time', '成交时间' if chinese else 'Trade time')
            live.append(f'快照时最新成交 {price}（{time}）。' if chinese else f'Latest trade at capture {price} ({time}).')
    if not fresh:
        live.append('快照时无可核验的新鲜成交价。' if chinese else 'A fresh traded price was unavailable at capture.')
    grounded = resolve_facts(dict(answer=' '.join(live), facts=facts), context)
    return dict(result, answer=result['answer'] + '\n\n' + grounded['answer'],
                facts=result['facts'] + grounded['facts'],
                evidenceRefs=sorted(set(result['evidenceRefs'] + grounded['evidenceRefs'])))
