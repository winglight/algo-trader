"""Human-readable observations and an evidence-derived PAPER retest ledger.

Historical statistics stay immutable. Repair implementation and new trading
verification are separate overlays; regression tests can never grant a pass.
"""
from typing import Literal
from pydantic import Field
from ati_shared_sdk.common.options.account_evidence import EvidenceModel,Identifier
from ati_shared_sdk.common.options.canonical import digest,utc_datetime
from ati_shared_sdk.common.options.errors import require
from .repository import row,checked

REVISION='2026-10-23-r1'
RETEST_FROM='2026-10-23T00:00:00Z'
TERMINAL={'CLOSED','CANCELED','BLOCKED'}
# title, kind, repair family. The kind describes the observation, never causality.
REASONS={
 'PROTECTION_INPUTS_REQUIRED':('等待保护条件所需的数据','WAIT','entry-inputs'),
 'ACCOUNT_EVIDENCE_UNAVAILABLE':('资金或持仓信息暂未齐备','WAIT','entry-inputs'),
 'MARKET_EVALUATION_REQUIRED':('等待市场条件评估','WAIT','entry-inputs'),
 'ACCOUNT_REFRESH_REQUIRED_BEFORE_DISPATCH':('发送前等待资金与持仓状态更新','WAIT','entry-inputs'),
 'OWNERSHIP_REVIEW_REQUIRED':('等待持仓归属核对','WAIT','state-recovery'),
 'EXIT_EXECUTION_REQUIRED':('进入退出处理阶段','CLEANUP','state-recovery'),
 'NO_MATCHED_EXPOSURE':('当前没有匹配的持仓；未成交或已平仓时可以正常出现','CLEANUP','state-recovery'),
 'EXIT_RECONCILIATION_REQUIRED':('等待平仓对账','CLEANUP','state-recovery'),
 'TERMINAL_RECONCILIATION_REQUIRED':('等待订单结束后的最终对账','CLEANUP','state-recovery'),
 'PROTECTION_CLOSED':('保护会话已结束','CLEANUP','state-recovery'),
 'OWNERSHIP_CHECKPOINT_CHANGED':('持仓归属检查点已变化，等待重新核对','WAIT','state-recovery'),
 'MARKET_DATA_UNAVAILABLE':('当前市场数据暂不可用','FAULT','entry-inputs'),
 'RECOVERY_RECONCILIATION_REQUIRED':('重连后等待资金、持仓与订单对账','WAIT','state-recovery'),
 'BROKER_OPTIONS_TRANSPORT_UNAVAILABLE':('券商期权通道暂时不可用','FAULT','connection-recovery'),
 'OWNERSHIP_INCOMPLETE':('持仓归属尚未完整核对','WAIT','state-recovery'),
 'QUOTE_LEG_SKEW':('组合各腿报价时刻差超过计划允许范围','FAULT','entry-inputs'),
 'UNRESOLVED_ORDERS':('仍有订单结果未明，需先核清原单','FAULT','unsent-cancel'),
 'MARKET_DATA_CONNECTION_LIMIT':('行情连接达到服务容量上限，等待释放订阅','WAIT','entry-inputs'),
 'OPTION_STREAM_OWNER_INVALID':('期权订阅归属未确认，旧版本也可能在租约结束时出现','FAULT','entry-inputs'),
 'OPTION_STREAM_LEASE_LOST':('行情订阅租约已结束，等待恢复原范围的订阅','WAIT','entry-inputs'),
 'PROTECTION_TRANSPORT_UNAVAILABLE':('保护服务通道暂不可用，需恢复保护观察与退出','FAULT','state-recovery'),
 'OPTION_MARKET_TRANSPORT_UNAVAILABLE':('期权行情服务通道暂不可用','FAULT','entry-inputs'),
 'QUOTE_EXPIRED':('报价超过计划允许的有效期','FAULT','entry-inputs'),
 'QUOTE_STALE':('报价已经过期','FAULT','entry-inputs'),
 'ENTRY_QUOTE_INVALID':('入场报价无效或暂不可成交','FAULT','entry-inputs'),
 'ACCOUNT_SNAPSHOT_STALE':('资金与持仓快照未及时更新','FAULT','entry-inputs'),
 'EXPIRED_BEFORE_NATIVE_ATTEMPT':('请求在券商发送前已到期','FAULT','entry-inputs'),
 'EXIT_BLOCKED_PRICE':('缺少可用平仓价格，退出尚未完成','FAULT','entry-inputs'),
 'ORDER_STATE_UNRESOLVED':('先前订单状态尚未核清','FAULT','unsent-cancel'),
 'CANCEL_NATIVE_ORDER_UNRESOLVED':('撤单结果尚未确认，需先读取原订单','FAULT','unsent-cancel'),
 'ORDERS_CONTROL_TRANSPORT_UNAVAILABLE':('订单撤单或改单通道暂时不可用','FAULT','unsent-cancel'),
 'ORDER_CONTROL_TRANSPORT_UNAVAILABLE':('订单撤单或改单通道暂时不可用','FAULT','unsent-cancel'),
 'BROKER_CONNECTION_UNAVAILABLE':('券商连接暂时不可用','FAULT','connection-recovery'),
 'EXECUTION_TARGET_CHANGED':('重连后原执行连接发生变化','FAULT','connection-recovery'),
 'OPTION_CONTEXT_REQUIRED':('尚未取得当前执行连接','FAULT','connection-recovery'),
 'OPTION_CATALOG_BUSY':('期权合约解析服务忙碌','FAULT','contract-resolution'),
 'BROKER_OPTIONS_CONTRACT_INVALID':('券商未接受当前合约定义','FAULT','contract-resolution'),
 'broker_contract_error':('券商返回合约解析错误','FAULT','contract-resolution'),
 'GREEKS_MISSING':('缺少计划所需的真实风险敏感度数据','FAULT','greeks'),
 'GREEKS_STALE':('风险敏感度数据过期或不同腿时刻不一致','FAULT','greeks'),
 'VERSION_CONFLICT':('状态更新发生版本冲突，需重新读取后处理','FAULT','state-recovery'),
 'RESOURCE_VERSION_CONFLICT':('组合版本已变化，需读取最新版本','FAULT','state-recovery'),
 'TERMINAL_EVIDENCE_CHANGED':('结束核对期间订单事实发生变化，需重新核对','WAIT','state-recovery'),
 'ACCOUNT_RECONCILIATION_REQUIRED':('原生资金、持仓或订单证据存在未解决项，需查看具体原因','WAIT','state-recovery'),
 'UNOWNED_ORDERS':('原生期权挂单缺少 Orders 归属证据','FAULT','state-recovery'),
 'NATIVE_OPEN_ORDER_ASSET_UNRESOLVED':('原生挂单的资产或组合腿类型尚未确认','FAULT','state-recovery'),
 'ACCOUNT_BLOCKING_REASONS_OMITTED':('部分原生拒绝原因未能完整显示，需查看服务诊断','FAULT','state-recovery'),
 'CROSS_BASKET_OPPOSITE_EXPOSURE':('同账户其他组合持有相反方向，应按合约方向分批','DECISION','direction-scheduling'),
 'ENTRY_WINDOW_CLOSED':('已超过计划的开仓时段，需回溯准备与发送耗时','DECISION','direction-scheduling'),
 'ENTRY_DAILY_WINDOW_CLOSED':('当日开仓窗口已结束','DECISION','direction-scheduling'),
 'ENTRY_CANCELED_BEFORE_PREPARATION':('准备完成前已请求取消开仓','DECISION','direction-scheduling'),
 'ENTRY_NOT_TRADING_DAY':('该日不是合约可交易日','DECISION','direction-scheduling'),
 'ENTRY_ROUND_LIMIT_REACHED':('已达到计划允许的开仓轮数','DECISION','direction-scheduling'),
}
FAMILIES={
 'entry-inputs':dict(title='报价、资金时效与发送耗时',implementation='IMPLEMENTED',fix='并行采集、发送前更新资金、慢对账后重取报价、使用已保存的报价时效；订阅租约结束按租约丢失恢复，不再误判归属无效。',revision='56f19d97f / a9fa21f37 / f55f8e533'),
 'connection-recovery':dict(title='重连后的读取、撤单与平仓恢复',implementation='IMPLEMENTED',fix='保留原计划金融范围，恢复同账户当前连接的只读、撤单及减仓；不重放旧开仓。',revision='677325e4c / c2396e668'),
 'unsent-cancel':dict(title='过期未发送请求与撤单恢复',implementation='IMPLEMENTED',fix='先读取原生发送结果，确认未发送或已有回执后收尾；不将读取重试变成订单重发。',revision='388825b8e / 88b5b23ce'),
 'contract-resolution':dict(title='合约解析与原生读取',implementation='PARTIAL',fix='已优化读取节流与解析缓存，并阻止非 IB 解析错误触发无关重连；具体合约拒绝仍需逐项复验。',revision='5e707378f / 7d1735ec4 / c2396e668'),
 'greeks':dict(title='真实 Greeks 数据与缺失后的恢复',implementation='IMPLEMENTED',fix='预检明确缺失项；在原开仓窗口内等待新行情，数据补齐后重新评估。没有真实输入时仍不得虚构数值。',revision=REVISION),
 'state-recovery':dict(title='版本、持仓归属与终止对账',implementation='PARTIAL',fix='已有按轮次锁、归属批量读取和终止释放修复；并发变化后的恢复仍需实际场景验证。',revision='ccffa0afb / b07ac9580 / 315c9b4a1'),
 'direction-scheduling':dict(title='窗口、取消与同账户方向调度',implementation='NOT_APPLICABLE',fix='按原生日历提前准备，同一账户按合约方向分批；取消和错过窗口是执行结果，需结合之前的耗时分析。',revision=None),
 'unclassified':dict(title='尚未分类的执行观察',implementation='OPEN',fix='尚无可靠原因说明，需要读取此轮的原始错误与时间线后归类。',revision=None),
}


def describe(code):
    title,kind,family=REASONS.get(code,('尚未识别的执行原因，需查看此轮记录','UNKNOWN','unclassified'))
    return dict(code=code,title=title,kind=kind,issue_id=family)


def observations(page):
    groups={}
    for item in page['items']:
        for r in item['rounds']:
            for code in set(r['reason_codes']):
                entry=groups.setdefault(code,dict(**describe(code),selections=set(),unfilled=set(),rounds=set(),active_rounds=set(),last_observed_at=None))
                entry['selections'].add(item['selection_id']);entry['rounds'].add(r['round_id'])
                if item['enabled'] and not item['opened']:entry['unfilled'].add(item['selection_id'])
                if r['state'] not in TERMINAL:entry['active_rounds'].add(r['round_id'])
                ats=[h['at'] for h in r.get('reason_history',[]) if code in h['reason_codes']]
                entry['last_observed_at']=max([x for x in [entry['last_observed_at'],*ats] if x],default=None)
    result=[]
    for entry in groups.values():
        result.append({**{k:v for k,v in entry.items() if k not in {'selections','unfilled','rounds','active_rounds'}},
            'combinations':len(entry['selections']),'unfilled_combinations':len(entry['unfilled']),
            'round_count':len(entry['rounds']),'active_round_count':len(entry['active_rounds']),
            'history_status':'ACTIVE_OBSERVATION' if entry['active_rounds'] else 'HISTORICAL',
            'root_cause_proven':False})
    return sorted(result,key=lambda x:(x['kind'], -x['combinations'], x['code']))


async def issue_review(repository,subject,page):
    obs=observations(page)
    async with repository.sessions() as session:
        rows=(await session.execute("""SELECT payload,payload_hash FROM option_local_event
            WHERE subject=:subject AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.event_type'))='analysis.issue_retest'
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.payload.environment'))=:environment ORDER BY sequence""",
            dict(subject=subject,environment=page['environment']))).mappings().all()
    retests=[checked(x['payload'],x['payload_hash']) for x in rows]
    families=[]
    for identity,definition in FAMILIES.items():
        related=[x for x in obs if x['issue_id']==identity]
        if identity=='unclassified' and not related:continue
        records=[dict(e['payload'],recorded_at=e['event_time']) for e in retests if e['payload']['issue_id']==identity]
        eligible=[r for r in records if r['verification_status']!='HISTORICAL_EVIDENCE_ONLY' and r.get('revision')==REVISION]
        latest=eligible[-1] if eligible else records[-1] if records else None
        families.append(dict(issue_id=identity,**definition,observations=related,
            regression_status='SEPARATE_FROM_TRADING',verification_status=latest['verification_status'] if latest else 'AWAITING_MARKET_RETEST',
            retests=records,latest_retest=latest))
    return dict(schema='option.execution-issue-review/v1',revision=REVISION,observations=obs,issues=families,
        note='历史观察保留；等待、收尾和调度结果不直接认定为故障。实现修复与真实交易复验分别记录，回归通过不能代替成交。',execution_authority=False)


class RecordIssueRetest(EvidenceModel):
    issue_id: Identifier
    round_id: Identifier
    scenario: Literal['BASELINE','FAULT_RECOVERY']='BASELINE'
    note: str=Field(min_length=1,max_length=2000)


async def record_retest(service,subject,request,key):
    from .round_views import round_detail
    from .funnel import latest_event
    require(request.issue_id in FAMILIES,'EXECUTION_ISSUE_UNKNOWN','Select an existing execution issue.')
    current=await round_detail(service,request.round_id,subject)
    target=current['entry_request']['context']
    require(target['environment']=='PAPER','PAPER_RETEST_REQUIRED','This retest ledger is limited to PAPER evidence.')
    financial=current.get('performance') or {}
    roundtrip=bool(current['state']=='CLOSED' and financial.get('opened_at') and financial.get('fill_count',0)>0
        and financial.get('realized') and financial.get('reconciliation_complete') and financial.get('closed_at')
        and not financial.get('quality_reasons') and financial.get('delivery_flat') is not False)
    async with service.repository.sessions() as session:
        events=(await session.execute("""SELECT payload,payload_hash FROM option_local_event WHERE subject=:subject
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.aggregate_id'))=:round
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.event_type'))='round.state' ORDER BY sequence""",
            dict(subject=subject,round=request.round_id))).mappings().all()
    codes=set()
    for saved in events:
        event=checked(saved['payload'],saved['payload_hash'])
        if financial.get('closed_at') and utc_datetime(event['event_time'])>utc_datetime(financial['closed_at']):continue
        if request.issue_id in {'entry-inputs','greeks','contract-resolution'} and financial.get('opened_at') and utc_datetime(event['event_time'])>utc_datetime(financial['opened_at']):continue
        payload=event['payload']
        codes.update(payload.get('reasons') or [])
        error=(payload.get('local_observation') or {}).get('last_error')
        if error:codes.add(error)
    exercised=any(describe(c)['issue_id']==request.issue_id and describe(c)['kind']=='FAULT' for c in codes)
    # Success means the specific fault was seen and a native roundtrip followed;
    # a routine successful trade alone verifies the baseline, not recovery.
    fresh=bool(financial.get('opened_at') and utc_datetime(financial['opened_at'])>=utc_datetime(RETEST_FROM))
    cancel_confirmed=bool(request.issue_id=='unsent-cancel' and request.scenario=='FAULT_RECOVERY' and exercised
        and current['state'] in {'CLOSED','CANCELED'} and financial.get('outcome')=='NO_TRADE'
        and financial.get('fill_count')==0 and financial.get('reconciliation_complete')
        and not financial.get('quality_reasons') and current.get('cancel_requested'))
    if cancel_confirmed:fresh=str(current['grant']['trade_date'])>=RETEST_FROM[:10]
    historical=str(current['grant']['trade_date'])<RETEST_FROM[:10]
    pending=bool(current.get('preparation') and not financial)
    status=('HISTORICAL_EVIDENCE_ONLY' if historical or cancel_confirmed and not fresh else
        'PAPER_CANCEL_CONFIRMED' if cancel_confirmed else
        'HISTORICAL_EVIDENCE_ONLY' if roundtrip and not fresh else
        'PAPER_RECOVERY_PASSED' if roundtrip and exercised and request.scenario=='FAULT_RECOVERY' else
        'PAPER_BASELINE_PASSED' if roundtrip else 'EVIDENCE_PENDING' if pending else 'FAILED' if current['state'] in TERMINAL else 'IN_PROGRESS')
    payload=dict(issue_id=request.issue_id,round_id=request.round_id,basket_id=current['basket_id'],environment='PAPER',
        trade_date=current['grant']['trade_date'],scenario=request.scenario,note=request.note,revision=REVISION,
        verification_status=status,execution_roundtrip_confirmed=roundtrip,cancel_confirmed=cancel_confirmed,fault_observed=exercised,
        native_fill_count=financial.get('fill_count',0),financial_projection_version=financial.get('round_version'),
        financial_evidence_hash=digest(financial) if financial else None,
        source_round_version=current['resource_version'],fees_status=financial.get('fees_status'),
        net_pnl=financial.get('net_pnl'),closed_at=financial.get('closed_at'),execution_authority=False)
    identity=digest([target,request.issue_id])
    async with service.repository.sessions() as session:
        await session.execute('INSERT INTO option_local_event_cursor(subject,sequence) VALUES(:subject,0) ON DUPLICATE KEY UPDATE subject=subject',dict(subject=subject))
        await row(session,'SELECT sequence FROM option_local_event_cursor WHERE subject=:subject FOR UPDATE',dict(subject=subject))
        prior=await row(session,"""SELECT payload,payload_hash FROM option_local_event WHERE subject=:subject
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.event_type'))='analysis.issue_retest'
            AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.causation_command_id'))=:key LIMIT 1""",dict(subject=subject,key=key))
        if prior:
            event=checked(prior['payload'],prior['payload_hash'])
            require(event['payload']['request_hash']==digest(request.model_dump(mode='json')),'IDEMPOTENCY_CONFLICT','Retest command changed.')
            return event
        previous=await latest_event(service.repository,subject,'analysis.issue_retest',identity,session)
        payload['request_hash']=digest(request.model_dump(mode='json'))
        return await service.repository.events.append(session,subject=subject,aggregate_type='OptionsIssueRetest',aggregate_id=identity,
            aggregate_version=previous['aggregate_version']+1 if previous else 1,target=target,event_type='analysis.issue_retest',command_id=key,payload=payload)
