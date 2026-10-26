import {archiveRoundStatus} from './workspace-archive';
import {optionLegIcons} from './option-leg-icons';
import {optionLabel} from './contract-labels';
import {tradeSummary} from './trade-summary';
type Row=Record<string,any>;
type Escape=(value:unknown)=>string;
const time=(value:unknown)=>value?new Date(String(value)).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+' ET':'—';
const signed=(value:number)=>value>0?'+'+value:String(value);
const value=(input:unknown)=>input===null || input===undefined?'—':String(input);
export function positionMarkup(head:(id:string,title:string,extra?:string)=>string,fixedLegs?:unknown){
  return `<section id="workspace-position" class="card workspace-pane" hidden>${head('workspace-position','实际持仓与损益',optionLegIcons(fixedLegs))}<div class="workspace-pane-body pad" data-position-content>正在读取本轮实际持仓</div></section><section id="workspace-protection" class="card workspace-pane" hidden>${head('workspace-protection','有效保护与隔夜',optionLegIcons(fixedLegs))}<div class="workspace-pane-body pad" data-protection-content>正在读取 Guardian 状态</div></section><section id="workspace-legs" class="card workspace-pane" hidden>${head('workspace-legs','全部期权合约图',optionLegIcons(fixedLegs))}<div class="workspace-pane-body pad"><div class="workspace-charts" data-position-leg-charts></div></div></section>`;
}

export function bindWorkspaceFacts(workspace:HTMLElement,item:Row,signal:AbortSignal,esc:Escape){
  let latest:Row|null=null;
  const spec=item.plan.spec,legs:Row[]=spec.legs;
  const text=(selector:string,input:unknown)=>{workspace.querySelector<HTMLElement>(selector)!.textContent=value(input);};
  const statusNames:Record<string,string>={PREPARED:'尚未激活',ARMED:'保护监控中',EXIT_REQUESTED:'退出已请求',EXIT_WORKING:'退出待成交',RECOVERING:'恢复核对中',RESIDUAL_EXPOSURE:'残余敞口需核对',FLAT_PENDING_RECONCILE:'待平仓对账',CLOSED:'本轮保护已结束'};
  function paint(snapshot:Row,paused:string|null=null){
    const position=snapshot.position,protection=snapshot.protection,active=!!protection?.active && !paused;
    const exposed=position?.positions.some((leg:Row)=>leg.signed_contracts!==0) ?? false;
    const archived=snapshot.stage==='archive';
    const noTrade=archived && snapshot.archive?.no_trade;
    const noTradeLabel=snapshot.archive?.outcome_label || '未成交，已结束';
    workspace.querySelector<HTMLElement>('[data-underlying-metric]')?.toggleAttribute('hidden',archived);
    workspace.querySelector<HTMLElement>('[data-archived-trades]')?.toggleAttribute('hidden',!archived);
    const count=workspace.querySelector<HTMLElement>('[data-archived-trade-count]');if(count)count.textContent=`${position?.fill_count??0} 笔`;
    const quoteTime=workspace.querySelector<HTMLElement>('[data-underlying-summary-time]');
    quoteTime?.toggleAttribute('hidden',archived);quoteTime?.previousElementSibling?.toggleAttribute('hidden',archived);
    if(!paused)workspace.dispatchEvent(new CustomEvent('workspace-stage',{detail:{stage:snapshot.stage || 'waiting'}}));
    text('[data-workspace-quantity]',position?position.positions.map((leg:Row)=>signed(leg.signed_contracts)).join(' / '):null);
    text('[data-workspace-quantity-note]',position?`${position.ownership_complete?'本轮归属':'待对账'} · ${time(position.ownership_as_of)}${paused?' · 未实时观察':''}`:snapshot.source_state==='NOT_STARTED'?'尚无本轮交易':'尚无完整 Orders 归属证据');
    text('[data-workspace-net]',noTrade?'未成交':paused && !archived?null:position?.round_net_cash);
    const netLabel=workspace.querySelector('[data-workspace-net]')?.parentElement?.querySelector('label');
    if(netLabel)netLabel.textContent=archived?'本轮已实现净收益':'净浮盈 · 当前清算参考';
    text('[data-workspace-net-note]',archived?(position?.fees_cash===null?'本轮已平仓 · 费用未齐，净收益未知':'本轮实际现金流 · '+(position?.fees_final?'费用已确认':'含暂计费用')):paused?(position?.fees_cash===null?'估值未实时观察 · 费用未齐':'估值未实时观察'):position?.fill_count===0?'尚无成交，不计算持仓损益':position?.fees_cash===null?'费用未齐，净损益未知':position?`${position.fees_final?'已发生费用已确认':'含暂计费用'} · 未计未来平仓费`:'实际现金流与持仓清算参考');
    text('[data-workspace-stop]',noTrade?'未激活':archived?'已结束':active?protection.effective_stop_value:paused?null:!exposed && (!position || position.ownership_complete)?'未激活':'待核对');
    text('[data-workspace-stop-note]',archived?'本轮终态回执已留存':paused?'Guardian 状态未实时观察':protection?`${statusNames[protection.status] || protection.status}${protection.quantities_agree?'':' · 数量待同步'}`:'计划止损不代表已激活保护');
    text('[data-workspace-next]',snapshot.next_action_at?time(snapshot.next_action_at):snapshot.next_action_reason);
    text('[data-workspace-next-note]',snapshot.previous_round?`上一轮 ${snapshot.previous_round.round_no} 已完成 · 当前新确认版本尚未开始`:snapshot.round_id?`本轮 ${snapshot.round_no} · ${snapshot.next_action_reason}`:snapshot.next_action_reason);
    text('[data-workspace-health]',noTrade?`第 ${snapshot.round_no} 轮${noTradeLabel} · 成交 0 笔 · 无持仓`:archived?`本轮 ${snapshot.round_no} 已平仓 · 终态对账 ${time(snapshot.archive?.checked_at)} · 归属读取 ${time(position?.ownership_as_of)}`:paused || `${snapshot.round_id?'本轮 '+snapshot.round_no:'尚无交易轮次'} · ${position?.ownership_complete?'归属已核对':position?'归属待核对':'等待本轮事实'}${protection?' · '+(statusNames[protection.status] || protection.status):''}`);
    const metric=(label:string,input:unknown)=>`<div><label>${label}</label><strong>${esc(value(input))}</strong></div>`;
    const link=snapshot.round_id?`/options/rounds/${encodeURIComponent(snapshot.round_id)}`:null;
    const detailsOpen=workspace.querySelector<HTMLDetailsElement>('.workspace-owned-legs')?.open;
    workspace.querySelector('[data-position-content]')!.innerHTML=position?`<div class="workspace-position-metrics">${metric('持仓浮盈 · 未扣费',paused?null:position.unrealized_gross_cash)}${metric('实际匹配组数',position.matched_groups)}${metric('本轮已实现 · 未扣费',position.realized_gross_cash)}${metric('本轮净清算损益',paused?null:position.round_net_cash)}</div><details class="workspace-owned-legs" ${detailsOpen?'open':''}><summary>逐腿实际数量、成交和报价</summary><div class="table-wrap"><table><thead><tr><th>合约</th><th>实际数量</th><th>已预留平仓</th><th>剩余持仓入场均价</th><th>Bid</th><th>Ask</th></tr></thead><tbody>${position.positions.map((owned:Row)=>{const leg=legs.find(leg=>leg.leg_id===owned.leg_id)!;return `<tr><td>${esc(optionLabel(leg.contract))}<small>${esc(leg.contract.expiry)}</small></td><td>${esc(signed(owned.signed_contracts))}</td><td>${esc(owned.reserved_close_contracts)}</td><td>${esc(value(owned.entry_average))}</td><td>${esc(value(paused?null:owned.bid))}</td><td>${esc(value(paused?null:owned.ask))}</td></tr>`;}).join('')}</tbody></table></div></details><p class="section-note">归属读取 ${esc(time(position.ownership_as_of))} · 报价 ${esc(time(paused?null:position.quote_as_of))}。本轮净清算损益包含已实现现金流和已发生费用，未估算未来平仓费用。</p>${Object.keys(position.residual).length?'<p class="notice">含残余腿；组数不代表全部敞口，以下实际数量继续保留。</p>':''}${position.quality_reasons.length?`<p class="notice">估值待核对：${position.quality_reasons.map(esc).join(' / ')}</p>`:''}${link?`<a class="button" data-nav href="${link}">查看本轮成交与操作${optionLegIcons(legs,{compact:true,focusable:false})} →</a>`:''}`:'<p class="section-note">尚无本轮归属证据。</p>';
    const fact=(label:string,input:unknown)=>`<div><dt>${label}</dt><dd>${esc(value(input))}</dd></div>`;
    workspace.querySelector('[data-protection-content]')!.innerHTML=`<h3>${esc(protection?(paused?'上次状态 · ':'')+(statusNames[protection.status] || protection.status):'尚无保护会话')}</h3><dl class="plan-facts">${fact('当前有效 SL',active?protection.effective_stop_value:null)}${fact('保留的 SL',protection?.retained_stop_value)}${fact('固定 TP',spec.exit_policy.take_profit_value)}${fact('追踪高水位',protection?.highwater_value)}${fact('保护租约有效至',time(protection?.lease_expires_at))}${fact('保护版本',protection?.resource_version)}${fact('隔夜政策',spec.exit_policy.overnight==='DENY'?'禁止隔夜':'每日复核')}${fact('必须退出',time(protection?.effective_due_at||spec.exit_policy.due_at))}${fact('退出规则',({net:'组合 SL / TP',any:'任一腿 SL / TP',trailNet:'组合净值跟随',trailLeg:'逐腿报价跟随',trailSpot:'底层价格跟随'} as Row)[protection?.exit_policy?.rule?.mode]??'组合净值')}${fact('底层跟随 SL',active?protection?.underlying_stop:null)}${Object.entries(protection?.leg_stops||{}).map(([id,stop])=>fact('逐腿 SL · '+id,active?stop:null)).join('')}${fact('隔夜复核时刻',time(protection?.overnight_review_at))}</dl>${protection?.overnight_review_due?'<p class="notice">已到收市前复核时刻；本次隔夜须审核批准，否则按当前截止退出。</p>':''}${protection?.overnight_approval?`<p>本次隔夜：${esc(protection.overnight_approval.from_day)} → ${esc(protection.overnight_approval.next_day)} · ${protection.overnight_approval.revoked?'已失效，恢复日终退出':'已批准，仅限当前持仓与退出规则'}</p>`:''}${paused?`<p class="notice">${esc(paused)}；保留值不代表当前保护已激活。</p>`:!active && exposed?'<p class="notice">当前激活状态待核对；保留 SL 不作为有效保护显示。</p>':''}${link?`<a class="button" data-nav href="${link}">收紧保护 / 平仓 / 核对回执${optionLegIcons(legs,{compact:true,focusable:false})} →</a>`:''}<p class="section-note">修改保护与平仓沿本轮既有操作提交。关闭页面不停止后台保护。</p>`;
    if(position?.trade_legs?.length)workspace.querySelector('[data-position-content]')!.insertAdjacentHTML('beforeend',tradeSummary(position.trade_legs,esc));
    workspace.querySelector('[data-archive-status]')!.textContent=noTrade?`第 ${snapshot.round_no} 轮${noTradeLabel}，0 笔成交，没有产生持仓或交易损益。`:archived?`第 ${snapshot.round_no} 轮 · 计划 v${snapshot.archive?.plan_version} 已平仓${snapshot.archive?.close_reason?' · '+snapshot.archive.close_reason:''}。`:snapshot.source_state==='NOT_STARTED'?'当前计划尚未开始交易。':snapshot.round_id?`第 ${snapshot.round_no} 轮交易尚未结束；请在行情交易台查看当前状态。`:archiveRoundStatus(item);
    workspace.querySelector('#archive-revalue')!.toggleAttribute('disabled',item.status!=='READY');
    const startHost=workspace.querySelector('[data-archive-start]')!;
    if(archived && !workspace.querySelector('#start-plan') && !startHost.childElementCount)startHost.innerHTML=`<a class="button" data-nav href="/options/baskets/${encodeURIComponent(item.basket_id)}">刷新下一轮准备 →</a>`;
    workspace.querySelectorAll<HTMLElement>('#start-plan,#daily-plan').forEach(button=>button.hidden=exposed || !!snapshot.round_id && !['CLOSED','CANCELED','BLOCKED'].includes(snapshot.round_state));
  }
  workspace.addEventListener('workspace-observation',event=>{
    const detail=(event as CustomEvent<Row>).detail;
    if(detail.workspace){latest=detail.workspace;paint(latest!);}
    else if(latest)paint(latest,detail.error || detail.workspace_error?.message || '本轮状态未实时观察');
    else{text('[data-archive-status]','本轮状态暂时无法读取，请核对交易记录。');text('[data-workspace-health]',detail.error || detail.workspace_error?.message || '本轮状态暂时无法读取');text('[data-workspace-stop]',null);text('[data-workspace-net]',null);}
  },{signal});
}
