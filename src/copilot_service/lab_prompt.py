"""Validate a Strategy Lab prompt before handing it to the native Copilot."""
import json
import re

from .conditional_advice import conditional_chart

OPEN = '<ATI_TRADING_PROMPT>'
CLOSE = '</ATI_TRADING_PROMPT>'
SCOPES = {
    'opening_range': ({'MNQ', 'MES', 'SPY', 'QQQ', 'AAPL'}, {'1m', '5m', '15m'}),
    'vwap_reversion': ({'MNQ', 'MES', 'SPY', 'QQQ', 'AAPL'}, {'1m', '5m', '15m'}),
    'trend_pullback': ({'MNQ', 'MES', 'SPY', 'QQQ', 'AAPL'}, {'1m', '5m', '15m', '1h'}),
    'swing_pullback': ({'SPY', 'QQQ', 'AAPL', 'MNQ', 'MES'}, {'1h', '1d'}),
    'swing_breakout': ({'SPY', 'QQQ', 'AAPL'}, {'1h', '1d'}),
}


def parse_lab_prompt(text):
    if OPEN not in text and CLOSE not in text:
        return None
    if text.count(OPEN) != 1 or text.count(CLOSE) != 1:
        raise ValueError('INVALID_TRADING_PROMPT')
    _, _, body = text.partition(OPEN)
    raw, _, trailing = body.partition(CLOSE)
    if trailing.strip() or len(raw) > 12000:
        raise ValueError('INVALID_TRADING_PROMPT')
    try:
        packet = json.loads(raw)
        if (packet['schema'] != 'ati.trading-prompt/v1' or packet['target'] != 'trader'
                or packet['task'] not in {'signal', 'trade_plan'}
                or packet['execution'] != {'mode': 'analysis_only'}
                or packet['dataPolicy'] != {'source': 'target_native', 'scope': 'current_request'}):
            raise ValueError('UNSUPPORTED_TRADING_PROMPT')
        context = packet['context']
        symbol, timeframe = context['symbol'], context['timeframe']
        strategy = packet['strategy']
        template = strategy['template']
        if template not in SCOPES or symbol not in SCOPES[template][0] or timeframe not in SCOPES[template][1]:
            raise ValueError('UNSUPPORTED_TRADING_SCOPE')
        if packet['task'] == 'trade_plan' and (template != 'opening_range'
                or not conditional_chart(symbol, timeframe) or strategy['entry'] not in {'direct', 'pullback'}):
            raise ValueError('UNSUPPORTED_TRADING_TASK')
        fields = ('entry', 'confirmation', 'exit', 'invalidation')
        clauses = [strategy[field] for field in fields]
        filters = strategy.get('filters', [])
        if (not isinstance(filters, list) or len(filters) > 15 or
                not all(isinstance(value, str) and re.fullmatch(r'[a-z0-9_-]{1,64}', value) for value in clauses + filters)):
            raise ValueError('INVALID_TRADING_CONDITIONS')
    except (KeyError, TypeError, json.JSONDecodeError):
        raise ValueError('INVALID_TRADING_PROMPT') from None
    return {
        'task': packet['task'],
        'context': {'instrument': symbol, 'timeframe': timeframe},
        'strategy': {key: strategy[key] for key in ('template', *fields)} | {'filters': filters},
    }
