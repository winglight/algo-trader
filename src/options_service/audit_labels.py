"""Human-readable audit observations; retained codes remain available in detail."""

from ati_shared_sdk.common.options.canonical import strict_json_loads
from .performance_groups import STRUCTURE_NAMES


SEVERITIES = {'INFO': 0, 'WARNING': 1, 'ERROR': 2, 'CRITICAL': 3}
SEVERITY_LABELS = {'INFO': '记录', 'WARNING': '需关注', 'ERROR': '异常', 'CRITICAL': '严重异常'}
CATEGORY_LABELS = {'trading': '交易轮次', 'orders': '订单与对账', 'calendar': '到期与动作', 'system': '运行监控'}
STATES = {
    'DRAFT': '草稿', 'READY': '已就绪', 'RUNNING': '运行中', 'ARCHIVED': '已归档',
    'PREPARING': '准备入场', 'OPEN_REQUESTED': '已申请开仓', 'OPEN': '持仓中',
    'OPEN_CANCEL_REQUESTED': '正在撤销开仓', 'CLOSE_REQUESTED': '已申请平仓',
    'CLOSING': '正在平仓', 'CLOSED': '已平仓', 'CANCELED': '已取消',
    'BLOCKED': '入场受阻', 'FAILED': '执行失败', 'ERROR': '执行异常',
    'MANUAL_REQUIRED': '需要人工处理', 'RECONCILING': '正在对账',
    'SUCCEEDED': '处理成功', 'ACCEPTED': '请求已受理', 'PENDING': '等待处理',
    'AVAILABLE': '允许入场', 'CONSUMED': '授权已使用', 'REVOKED': '授权已撤销',
    'EXPIRED': '已到期', 'SKIPPED': '已跳过', 'QUEUED': '等待发送',
    'DELIVERED': '已送达', 'ACKNOWLEDGED': '已确认接收', 'REJECTED': '已拒绝',
    'RECEIVED': '已接收', 'REVIEW_PENDING': '等待复核', 'CONFIRMED': '已确认',
    'RETIRED_UNSENT': '未成交轮次已结束', 'ARMED': '保护已启用', 'PROTECTING': '保护运行中',
    'PARTIALLY_FILLED': '部分成交', 'FILLED': '全部成交', 'DISPATCHING': '正在发送',
    'WAITING': '等待执行', 'COMPLETED': '已完成',
    'OPEN_ACCEPTED': '开仓请求已接受', 'OBSERVING': '正在跟踪执行',
    'REPLACEMENT_PREPARED': '替换订单已准备', 'REVIEWED': '已复核',
    'SENDING': '正在发送', 'ACKED': '已确认接收', 'SUPPRESSED': '后续入场已停止',
    'QUARANTINED': '异常记录已隔离', 'CONFLICT': '记录存在冲突',
}
EVENTS = {
    'round.state': '交易轮次状态更新', 'control.state': '交易操作进度更新',
    'grant.state': '入场授权更新', 'performance.updated': '成交与收益对账更新',
    'research.consent': '研究共享设置更新', 'research.queued': '交易研究记录待同步',
    'research.delivery': '交易研究记录同步', 'import.state': '方案接收状态更新',
    'template.installed': '策略模板安装', 'analysis.scope': '研究范围更新',
    'analysis.result': '交易分析完成', 'analysis.issue_retest': '异常复查完成',
    'runtime.error': '运行时异常',
}
COMMANDS = {
    'create': '创建交易组合', 'save_draft': '保存交易计划', 'confirm': '确认交易计划',
    'start': '开启交易', 'cancel_round': '撤销本轮入场', 'close': '申请平仓',
    'emergency_close': '紧急平仓', 'tighten': '收紧风险保护', 'carry': '确认隔夜持仓',
    'reprice': '调整订单价格', 'revise_prices': '修改交易价格', 'archive': '归档设置更新',
    'stop_entries': '停止后续入场', 'retire_unsent': '结束未成交轮次',
    'recover_connection': '恢复交易连接', 'receive': '接收交易方案', 'review': '复核交易方案',
    'accept': '采用交易方案', 'reject': '拒绝交易方案', 'delivery_close': '平仓交割股票',
    'allocate_lifecycle': '确认行权与指派归属', 'save_preferences': '保存交易偏好',
    'prepare': '准备交易计划', 'adopt': '采用交易计划',
}
REASONS = {
    'LOCAL_OPENING_UNAVAILABLE': '暂时无法读取或推进开仓状态',
    'LOCAL_CONTROL_UNAVAILABLE': '交易操作服务暂时不可用',
    'LOCAL_WORKER_UNAVAILABLE': '交易监控任务暂时不可用',
    'DAILY_ENTRY_UNAVAILABLE': '当日入场条件检查暂时不可用',
    'MARKET_DATA_UNAVAILABLE': '行情数据暂不可用', 'MARKET_DATA_STALE': '行情数据已过期',
    'MARKET_EVALUATION_REQUIRED': '等待行情重新评估',
    'ORDERS_EVIDENCE_UNAVAILABLE': '订单记录暂不可用', 'ORDERS_EVIDENCE_STALE': '订单记录需要更新',
    'ACCOUNT_EVIDENCE_UNAVAILABLE': '资金与持仓证据暂不可用',
    'ACCOUNT_RECONCILIATION_REQUIRED': '原生资金、持仓或订单证据存在未解决项',
    'UNOWNED_ORDERS': '原生期权挂单缺少 Orders 归属证据',
    'NATIVE_OPEN_ORDER_ASSET_UNRESOLVED': '原生挂单的资产或组合腿类型尚未确认',
    'ACCOUNT_BLOCKING_REASONS_OMITTED': '部分拒绝原因需查看服务诊断',
    'OWNERSHIP_REVIEW_REQUIRED': '成交归属需要复核', 'DELIVERY_REVIEW': '交割持仓需要复核',
    'RESIDUAL_RECONCILIATION_REQUIRED': '剩余持仓需要对账',
    'TERMINAL_RECONCILIATION_REQUIRED': '终态订单需要对账',
    'ENTRY_DEADLINE_EXPIRED': '已超过允许入场时间', 'ENTRY_WINDOW_CLOSED': '当前不在入场时间内',
    'ENTRY_WINDOW_NOT_OPEN': '尚未到允许入场时间', 'EXIT_DUE': '已到计划退出时间',
    'ENTRY_ALREADY_FILLED': '开仓订单已经成交', 'ORDER_ALREADY_TERMINAL': '订单已结束',
    'PRICE_POLICY_EXCEEDED': '订单价格超出确认范围', 'VERSION_CONFLICT': '状态已变化，需要刷新',
    'PROTECTION_CLOSED': '风险保护已经结束', 'STOP_LOOSENING_FORBIDDEN': '风险保护不允许放宽',
    'GLOBAL_HALT': '全局交易已暂停', 'ACCOUNT_PERMISSION_DENIED': '当前交易权限不足',
    'BROKER_TERMINAL_CONFLICT': '券商订单终态不一致', 'ORDER_OVERFILLED': '订单成交数量超过预期',
    'NO_MATCHED_EXPOSURE': '没有匹配到需保护的持仓', 'ENTRY_PREMIUM_UNKNOWN': '开仓成本尚未确认',
    'EXIT_EXECUTION_REQUIRED': '等待退出订单执行', 'USER': '用户发起操作',
}


def reason_label(code):
    if not isinstance(code, str):
        return '记录了待检查的异常'
    if code in REASONS:
        return REASONS[code]
    # Unknown machine codes must not become the primary user-facing text.
    domains = [('MARKET', '行情'), ('QUOTE', '报价'), ('ORDER', '订单'), ('ACCOUNT', '资金与持仓'),
        ('RISK', '风控'), ('PROTECTION', '风险保护'), ('ENTRY', '入场'), ('EXIT', '退出'),
        ('BROKER', '券商连接'), ('RESEARCH', '研究同步'), ('EXCHANGE', '方案交换'),
        ('LIFECYCLE', '到期与交割'), ('DELIVERY', '交割'), ('MODEL', '模型'), ('LOCAL', '本地运行')]
    domain = next((label for prefix, label in domains if code.startswith(prefix)), '运行')
    if any(word in code for word in ('UNAVAILABLE', 'MISSING', 'UNKNOWN')):
        return domain + '数据或服务暂不可用'
    if any(word in code for word in ('EXPIRED', 'STALE')):
        return domain + '信息已过期，需要更新'
    if any(word in code for word in ('REQUIRED', 'PENDING', 'WAITING')):
        return domain + '等待进一步处理'
    if any(word in code for word in ('DENIED', 'BLOCKED', 'FORBIDDEN')):
        return domain + '条件未满足，操作受阻'
    if any(word in code for word in ('INVALID', 'CONFLICT', 'CHANGED')):
        return domain + '信息不一致，需要复核'
    return domain + '存在需检查的问题'


def json_value(value, fallback):
    if value is None or value == 'null':
        return fallback
    return strict_json_loads(value) if isinstance(value, (str, bytes)) else value


def audit_summary(record):
    item = dict(record)
    for key in ('event_valid', 'reason_codes', 'health_reasons', 'last_error', 'exception_code',
                'structure', 'expiry', 'strikes', 'rights', 'has_exception', 'sort_time'):
        item.pop(key, None)
    pins = json_value(record.get('template_pins'), [])
    item['template_pins'] = pins
    structure = record.get('structure') or 'UNKNOWN'
    strategy = STRUCTURE_NAMES.get(structure, '未识别策略结构')
    item.update(strategy_template_id=structure, strategy_template_name=strategy)
    strikes, rights = json_value(record.get('strikes'), []), json_value(record.get('rights'), [])
    contracts = '/'.join(f"{strike}{'C' if right == 'CALL' else 'P' if right == 'PUT' else ''}"
                         for strike, right in zip(strikes, rights))
    item['basket_name'] = ' · '.join(str(part) for part in
        (record.get('underlying'), strategy if record.get('basket_id') else None, record.get('expiry'), contracts) if part
    ) or ('交易组合' if record.get('basket_id') else '系统运行')
    severity = next((name for name, rank in SEVERITIES.items() if rank == record.get('severity_rank')), 'INFO')
    item.update(severity=severity, severity_label=SEVERITY_LABELS[severity],
        category_label=CATEGORY_LABELS.get(record.get('category'), '运行监控'))
    event_type = record.get('event_type') or ''
    event_label = EVENTS.get(event_type)
    if event_type.startswith(('command.', 'import.command.')):
        event_label = COMMANDS.get(event_type.rsplit('.', 1)[-1], '交易操作已记录')
    item['event_label'] = event_label or '运行记录更新'
    status = record.get('status')
    item['status_label'] = STATES.get(status, '状态已更新' if status else '已记录')
    codes = json_value(record.get('reason_codes'), []) + json_value(record.get('health_reasons'), [])
    codes += [record[key] for key in ('last_error', 'exception_code') if record.get(key)]
    labels = list(dict.fromkeys(reason_label(code) for code in codes))
    item['summary'] = '；'.join(labels[:3]) if labels else item['event_label'] + ' · ' + item['status_label']
    return item


def diagnostic_details(*sources):
    """Only selected-event reads traverse diagnostic payloads, never list reads."""
    stacks, codes, seen_stacks = [], [], set()
    stack_keys = {'stack_trace', 'stacktrace', 'traceback', 'stack', 'error_stack', 'last_error_stack'}

    def visit(value, label, depth=0):
        if depth > 20:
            return
        if isinstance(value, dict):
            for key, nested in value.items():
                if key in stack_keys and isinstance(nested, (str, list)):
                    stack = '\n'.join(str(line) for line in nested) if isinstance(nested, list) else nested
                    if stack.strip() and stack not in seen_stacks:
                        seen_stacks.add(stack)
                        stacks.append(dict(label=label, stack=stack))
                elif key in {'reasons', 'health_reasons', 'quality_reasons', 'reason_codes'} and isinstance(nested, list):
                    codes.extend(code for code in nested if isinstance(code, str))
                elif key in {'last_error', 'error_code', 'code'} and isinstance(nested, str) and nested:
                    codes.append(nested)
                elif isinstance(nested, (dict, list)):
                    visit(nested, label, depth + 1)
        elif isinstance(value, list):
            for nested in value:
                visit(nested, label, depth + 1)

    for label, value in sources:
        visit(value, label)
    return dict(reasons=[dict(code=code, label=reason_label(code)) for code in dict.fromkeys(codes)],
        stack_traces=stacks, stack_available=bool(stacks))
