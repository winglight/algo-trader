import {researchInputSummary} from './research-plan';

type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];

const reasonLabels:Record<string,string> = {
  MODEL_NOT_CERTIFIED_FOR_ENTRY:'模型尚未通过交易准入',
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
  T01:'T01 报价边界', CUSTOM:'自定义方案',
  T03:'T03 标的阈值', T05:'T05 目标利润上限',
};
function reasons(value:unknown):string {
  return Array.isArray(value)?value.map(code=>reasonLabels[String(code)] || String(code)).join('、'):'';
}
function researchDetails(value:Row,esc:(value:unknown)=>string){
  if(!value.research_only || !value.calculation_available)return '';
  const calculation=row(value.calculation);
  const facts=value.variant_id==='T03'?[['标的触发条件',value.trigger_met?'当前满足':'当前未满足'],['模型组合净价',calculation.model_signed_debit],['不利半价差缓冲',calculation.adverse_half_spread]]:
    [['目标退出现金',calculation.target_liquidation_cash],['最大入场现金',calculation.maximum_entry_cash],['最大入场净价',calculation.maximum_entry_signed_debit],['交易组数',calculation.groups]];
  return `<dl class="plan-facts">${facts.map(([label,amount])=>`<div><dt>${label}</dt><dd>${esc(amount ?? '—')}</dd></div>`).join('')}</dl><details><summary>条件估价明细与模型来源</summary><p>${esc(row(value.model_evidence).algorithm_version)} · 输入 ${esc(row(value.model_evidence).inputs_hash)}</p><div class="table-wrap"><table><thead><tr><th>标的情景 / IV 移位</th><th>估价时刻</th><th>有符号限价</th><th>逐腿模型价格 / 收敛</th></tr></thead><tbody>${rows(value.scenarios).map(scenario=>`<tr><td>${esc(scenario.underlying_price)} / ${esc(scenario.iv_shift_decimal)}</td><td>${esc(scenario.target_at)}</td><td>${esc(row(scenario.calculation).entry_signed_limit)}</td><td>${rows(scenario.legs).map(leg=>`${esc(leg.leg_id)}: ${esc(leg.fair_price)} · ${esc(leg.convergence)}`).join('<br>')}</td></tr>`).join('')}</tbody></table></div></details>`;
}
export function proposalResults(proposal:Row, esc:(value:unknown)=>string,modelKind?:string):string {
  return `<h3>当前方案</h3><p>估价时刻 ${esc(proposal.valuation_at)}${proposal.target_at?` · 固定目标时刻 ${esc(proposal.target_at)}`:''}</p>
    ${proposal.model_inputs?`<details><summary>本次模型输入来源</summary>${researchInputSummary(proposal.model_inputs,esc)}</details>`:''}
    <div class="table-wrap"><table><thead><tr><th>腿 / 数量</th><th>Bid / Ask</th><th>时刻 / Feed</th><th>参考来源 / 价格</th><th>模型 B</th></tr></thead><tbody>${rows(proposal.price_layers).map(value=>`<tr><td>${esc(value.leg_id)} / ${esc(value.quantity)}</td><td>${esc(row(value.a).bid)} / ${esc(row(value.a).ask)}</td><td>${esc(row(value.a).as_of)} / ${esc(row(value.a).feed)}</td><td>${esc(value.selected_source)} / ${esc(value.effective_reference_price)}</td><td>${esc(row(value.b).model_price ?? '—')}<br>${esc(reasons(row(value.b).reason_codes))}</td></tr>`).join('')}</tbody></table></div>
    ${rows(proposal.variants).map(value=>`<div class="variant" data-variant="${esc(value.variant_id)}"><h4>${esc(variantLabels[String(value.variant_id)] || value.variant_id)}${value.research_only?' · 研究方案':''}</h4><p>有符号净价：${esc(value.entry_signed_limit ?? '—')} · 最大到期损失（含研究假设费用）：${esc(row(value.expiry_risk_cash).max_loss_cash ?? '—')}</p>${researchDetails(value,esc)}${reasons(value.reason_codes)?`<p>${esc(reasons(value.reason_codes))}</p>`:''}<button data-adopt="${esc(value.variant_id)}" ${value.available && !value.research_only || value.requires_model && value.calculation_available && modelKind===value.variant_id?'':'disabled'}>${value.requires_model?'采用模型方案并预检':'采用此方案'}</button>${value.requires_model && value.calculation_available && modelKind!==value.variant_id?'<p class="section-note">请先选择对应的已安装模型模板。</p>':''}</div>`).join('')}`;
}
