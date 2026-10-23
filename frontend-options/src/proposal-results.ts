import {optionLegIcons} from './option-leg-icons';
import {researchInputSummary} from './research-plan';

type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];

const reasonLabels:Record<string,string> = {
  MODEL_INPUT_MISSING:'模型输入尚未提供',
  UNDERLYING_QUOTE_MISSING:'缺少有效标的报价',
  IV_INPUT_UNAVAILABLE:'缺少有完整来源的逐腿 IV',
  RATE_CURVE_MISSING:'缺少利率曲线',
  DIVIDEND_COVERAGE_UNKNOWN:'分红覆盖未知',
  MODEL_CALENDAR_MISSING:'缺少模型日历与最后交易时刻',
  TARGET_AT_MISSING:'未设置目标时刻',
  TARGET_EXPIRED:'目标时刻已过期',
  TARGET_VIEW_MISSING:'缺少目标价格或区间观点',
  TARGET_IV_SCENARIO_MISSING:'缺少目标 IV 情景',
  UNDERLYING_TRIGGER_MISSING:'缺少标的触发位和方向',
  TRIGGER_VALIDITY_MISSING:'缺少标的触发有效期',
  TARGET_PROFIT_MISSING:'缺少最低目标净利润',
  ROUND_TRIP_FEE_BOUND_MISSING:'缺少往返费用上界',
  EXIT_SPREAD_BOUND_MISSING:'缺少未来退出价差上界',
  TARGET_PROFIT_INPUT_MISSING:'缺少目标利润参数',
  UNDERLYING_TRIGGER_INVALID:'标的阈值或有效期不合法',
  TRIGGER_EXPIRED:'标的触发有效期已结束',
  VIEW_TARGET_OUTSIDE_CONTRACT:'目标时刻超过合约最后交易时刻',
  TARGET_PRICE_INFEASIBLE:'目标利润对应的限价不符合组合收益边界',
};
const variantLabels:Record<string,string> = {
  T01:'T01 报价边界', CUSTOM:'手工价格对照（不可作为交易算法）',
  T03:'T03 标的阈值', T06:'T06 压力情景上限', T05:'T05 目标利润上限',
  T02:'T02 被动限价等待',T08:'T08 利润确认后保本保护',T04:'T04 突破确认',T07:'T07 固定价差跟随保护',T09:'T09 条件或截止退出',T10:'T10 盘前 A/B 与开盘复核',
};
const variantDescriptions:Record<string,string>={T08:'中点限价入场，实际整组成交及最终费用齐备、净利润达到门槛后提升组合保护值',T06:'在显式价格、时间和 IV 采样域内限制含费损失，并扣除流动性折价',T04:'已完成 K 线确认突破，以模型与报价较低上限入场，按标的固定距离保护',T02:'按同快照中点与已设缓冲确定被动限价，等待不超过入场截止',T07:'报价限价入场，按已设激活利润和固定距离收紧保护',T09:'保留价格保护，达到本版明确持仓截止时退出',T10:'保留 A/B 对照与固定限价，入场要求当前交易时段的新报价'};
function reasons(value:unknown):string {
  return Array.isArray(value)?value.map(code=>reasonLabels[String(code)] || String(code)).join('、'):'';
}
function researchDetails(value:Row,esc:(value:unknown)=>string){
  if(!value.research_only || !value.calculation_available)return '';
  const calculation=row(value.calculation);
  const facts=(value.variant_id==='T03' || value.variant_id==='T04')?[['标的触发条件',value.trigger_met?'当前满足':'当前未满足'],['模型组合净价',calculation.model_signed_debit],['不利半价差缓冲',calculation.adverse_half_spread]]:
    [['目标退出现金',calculation.target_liquidation_cash],['最大入场现金',calculation.maximum_entry_cash],['最大入场净价',calculation.maximum_entry_signed_debit],['交易组数',calculation.groups]];
  return `<dl class="plan-facts">${facts.map(([label,amount])=>`<div><dt>${label}</dt><dd>${esc(amount ?? '—')}</dd></div>`).join('')}</dl><details><summary>条件估价明细与模型来源</summary><p>${esc(row(value.model_evidence).algorithm_version)} · 输入 ${esc(row(value.model_evidence).inputs_hash)}</p><div class="table-wrap"><table><thead><tr><th>标的情景 / IV 移位</th><th>估价时刻</th><th>有符号限价</th><th>逐腿模型价格 / 收敛</th></tr></thead><tbody>${rows(value.scenarios).map(scenario=>`<tr><td>${esc(scenario.underlying_price)} / ${esc(scenario.iv_shift_decimal)}</td><td>${esc(scenario.target_at)}</td><td>${esc(row(scenario.calculation).entry_signed_limit)}</td><td>${rows(scenario.legs).map(leg=>`${esc(leg.leg_id)}: ${esc(leg.fair_price)} · ${esc(leg.convergence)}`).join('<br>')}</td></tr>`).join('')}</tbody></table></div></details>`;
}
export type ProposalSort={key:'entry'|'risk'|'target';direction:'asc'|'desc'};
export function proposalResults(proposal:Row,esc:(value:unknown)=>string,modelKind?:string,sort:ProposalSort={key:'entry',direction:'asc'},fixedLegs?:unknown):string {
  const available=(value:Row)=>value.variant_id!=='CUSTOM' && !!(value.available && !value.research_only || value.requires_model && value.calculation_available && (value.model_template_pin || modelKind===(value.model_kind || value.variant_id)));
  const metric=(value:Row,key:string)=>key==='entry'?value.entry_signed_limit:key==='risk'?row(value.expiry_risk_cash).max_loss_cash:value.target_pnl_usd ?? row(value.calculation).target_pnl_usd;
  const variants=rows(proposal.variants).sort((a,b)=>{
    if(available(a)!==available(b))return available(a)?-1:1;
    const x=metric(a,sort.key),y=metric(b,sort.key);
    if(x==null || y==null)return x==null?(y==null?0:1):-1;
    return (sort.direction==='asc'?1:-1)*(Number(x)-Number(y));
  });
  const heading=(key:ProposalSort['key'],label:string)=>`<th><button type="button" data-proposal-sort="${key}">${label} ${sort.key===key?(sort.direction==='asc'?'↑':'↓'):'↕'}</button></th>`;
  return `<section><button type="button" data-ai-algorithm>AI 推荐交易算法</button><div data-algorithm-advice></div></section><p>同一固定组合${optionLegIcons(fixedLegs)} · ${esc(proposal.groups)} 组 · 快照 ${esc(proposal.valuation_at)}</p><p class="section-note">同快照比较价格和风险。快照超过 60 秒或输入改变需要重新生成；选择方案不等于确认或开始交易。</p>
    <div class="table-wrap"><table aria-label="同一组合交易方案比较"><thead><tr><th>方案与逻辑</th>${heading('entry','建议净价')}${heading('risk','最大损失含费')}${heading('target','条件目标 PnL')}<th>动作</th></tr></thead><tbody>${variants.map(value=>`<tr data-variant="${esc(value.variant_id)}"><td><strong>${esc(variantLabels[String(value.variant_id)] || value.variant_id)}</strong>${optionLegIcons(fixedLegs,{compact:true})}<small>${variantDescriptions[String(value.variant_id)] || (value.variant_id==='T01'?'按买入 Ask / 卖出 Bid 与报价缓冲计算限价':value.variant_id==='CUSTOM'?'当前逐腿来源形成的自定义净价':value.variant_id==='T03'?'标的阈值触发后的模型估价':'按目标利润反推可接受净价')}</small>${reasons(value.reason_codes)?`<p class="section-note">${esc(reasons(value.reason_codes))}</p>`:''}${value.requires_model && value.calculation_available && !value.model_template_pin && modelKind!==(value.model_kind || value.variant_id)?'<p class="section-note">请先选择对应的已安装模型模板。</p>':''}</td><td>${esc(metric(value,'entry') ?? '—')}</td><td>${esc(metric(value,'risk') ?? '—')}</td><td>${esc(metric(value,'target') ?? '—')}</td><td><button class="primary" data-adopt="${esc(value.variant_id)}" ${available(value)?'':'disabled'}>使用此方案</button></td></tr>`).join('')}</tbody></table></div>
    <details><summary>逐腿报价与估价明细</summary><div class="table-wrap"><table aria-label="候选逐腿报价"><thead><tr><th>腿 / 数量</th><th>Bid / Ask</th><th>报价时刻</th><th>参考价</th><th>模型 B</th></tr></thead><tbody>${rows(proposal.price_layers).map(value=>`<tr><td>${esc(value.leg_id)} / ${esc(value.quantity)}</td><td>${esc(row(value.a).bid)} / ${esc(row(value.a).ask)}</td><td>${esc(row(value.a).as_of)}</td><td>${esc(value.effective_reference_price)}</td><td>${esc(row(value.b).model_price ?? '—')}</td></tr>`).join('')}</tbody></table></div>${variants.map(value=>researchDetails(value,esc)).join('')}</details>
    ${proposal.model_inputs?`<details><summary>本次模型输入来源</summary>${researchInputSummary(proposal.model_inputs,esc)}</details>`:''}`;
}
