"""Read-only report identities from immutable import and round evidence."""
from typing import get_args

from ati_shared_sdk.common.options.errors import require
from ati_shared_sdk.common.options.canonical import strict_json_loads
from ati_shared_sdk.common.options.models import OptionSelection

from .repository import checked


STRUCTURE_CODES = frozenset(get_args(OptionSelection.model_fields['structure'].annotation))


STRUCTURE_NAMES = {
    'LONG_CALL': '买入看涨', 'LONG_PUT': '买入看跌',
    'CASH_SECURED_PUT': '现金担保卖 Put',
    'CALL_DEBIT_VERTICAL': '牛市看涨价差', 'PUT_DEBIT_VERTICAL': '熊市看跌价差',
    'CALL_CREDIT_VERTICAL': '熊市看涨信用价差', 'PUT_CREDIT_VERTICAL': '牛市看跌信用价差',
    'IRON_CONDOR': '铁鹰式', 'IRON_BUTTERFLY': '铁蝶式', 'CALL_BUTTERFLY': '看涨蝶式',
    'LONG_STRADDLE': '买入跨式', 'LONG_STRANGLE': '买入宽跨式',
    'UNKNOWN': '未知策略结构',
}
ALGORITHM_NAMES = {
    'T01': '报价边界定价', 'T02': '被动限价等待', 'T03': '标的阈值模型入场',
    'T04': '突破且确认后入场', 'T05': '目标利润反推入场', 'T06': '压力情景优先',
    'T07': '先入场后固定价差保护', 'T08': '确认利润后保本与分段',
    'T09': '条件失效或时间退出', 'T10': '盘前 A/B 对照，开盘复核',
}


def report_round(record):
    if 'round_valid' not in record:
        return checked(record['round_payload'], record['round_hash'])
    # SQL verifies the full retained bytes before projecting only the immutable
    # identity/spec. Large preparation and broker observations stay server-side.
    require(bool(record['round_valid']), 'LOCAL_STATE_CONFLICT', 'Retained Local evidence changed.')
    return strict_json_loads(record['round_payload'])


def report_identity(record, subject, environment, frozen=None):
    frozen = frozen or report_round(record)
    entry, spec = frozen['entry_request'], frozen['entry_request']['spec']
    basket_id = record.get('basket_id') or frozen.get('basket_id') or spec.get('basket_id')
    require(frozen['round_id'] == record['round_id']
            and (environment is None or entry['context']['environment'] == environment)
            and spec.get('basket_id', basket_id) == basket_id,
            'PERFORMANCE_SCOPE_INVALID', 'Report identity differs from the retained round scope.')
    structure = 'UNKNOWN'
    require((record.get('origin_payload') is None) == (record.get('origin_hash') is None),
            'PERFORMANCE_ORIGIN_CHANGED', 'Retained strategy origin is incomplete.')
    if record.get('origin_payload') is not None:
        origin = checked(record['origin_payload'], record['origin_hash'])
        selection = origin['selection']
        require(origin['subject'] == subject and spec.get('selection_hash') == selection['content_hash']
                and spec['legs'] == selection['legs'],
                'PERFORMANCE_ORIGIN_CHANGED', 'Report origin differs from the frozen execution selection.')
        structure = selection['structure']
        require(structure in STRUCTURE_CODES,
                'PERFORMANCE_ORIGIN_CHANGED', 'Retained strategy structure is not supported.')
    name = STRUCTURE_NAMES.get(structure, structure)
    # These are descriptive labels, not inferred strategy classification. No
    # current draft/plan or live quote may rename a historical execution.
    legs = spec.get('legs', [])
    underlying = legs[0]['contract']['underlying'] if legs else '未知标的'
    expiries = '/'.join(sorted({leg['contract']['expiry'] for leg in legs}))
    contracts = '/'.join(f"{leg['contract']['strike']}{leg['contract']['right'][0]}" for leg in legs)
    basket_name = ' · '.join(part for part in (underlying, name, expiries, contracts) if part)
    return dict(strategy_template_id=structure, strategy_template_name=name,
        basket_id=basket_id, basket_name=basket_name)


def report_options(records, subject, environment):
    structures, algorithms = {}, {}
    for record in records:
        frozen = report_round(record)
        identity = report_identity(record, subject, environment, frozen)
        structures[identity['strategy_template_id']] = identity['strategy_template_name']
        pins = frozen['entry_request']['spec']['template_pins']
        for pin in pins:
            key = pin['template_id']
            code = key.removeprefix('local-release:')
            algorithms[key] = f'{code} · {ALGORITHM_NAMES[code]}' if code in ALGORITHM_NAMES else key
        if not pins:
            algorithms['CUSTOM'] = '未指定交易算法'
    return dict(strategy_templates=[dict(id=key, name=name) for key, name in sorted(structures.items())],
        trading_algorithms=[dict(id=key, name=name) for key, name in sorted(algorithms.items())])

