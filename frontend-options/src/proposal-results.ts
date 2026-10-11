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
};
const variantLabels:Record<string,string> = {
  T01:'T01 报价边界', CUSTOM:'自定义方案',
  T03:'T03 标的阈值', T05:'T05 目标利润上限',
};
function reasons(value:unknown):string {
  return Array.isArray(value)?value.map(code=>reasonLabels[String(code)] || String(code)).join('、'):'';
}
export function proposalResults(proposal:Row, esc:(value:unknown)=>string):string {
  return `<h3>当前方案</h3><p>估价时刻 ${esc(proposal.valuation_at)}${proposal.target_at?` · 固定目标时刻 ${esc(proposal.target_at)}`:''}</p>
    <div class="table-wrap"><table><thead><tr><th>腿 / 数量</th><th>Bid / Ask</th><th>时刻 / Feed</th><th>参考来源 / 价格</th><th>模型 B</th></tr></thead><tbody>${rows(proposal.price_layers).map(value=>`<tr><td>${esc(value.leg_id)} / ${esc(value.quantity)}</td><td>${esc(row(value.a).bid)} / ${esc(row(value.a).ask)}</td><td>${esc(row(value.a).as_of)} / ${esc(row(value.a).feed)}</td><td>${esc(value.selected_source)} / ${esc(value.effective_reference_price)}</td><td>${esc(row(value.b).model_price ?? '—')}<br>${esc(reasons(row(value.b).reason_codes))}</td></tr>`).join('')}</tbody></table></div>
    ${rows(proposal.variants).map(value=>`<div class="variant"><h4>${esc(variantLabels[String(value.variant_id)] || value.variant_id)}${value.research_only?' · 研究方案':''}</h4><p>有符号净价：${esc(value.entry_signed_limit ?? '—')} · 最大到期损失（含研究假设费用）：${esc(row(value.expiry_risk_cash).max_loss_cash ?? '—')}</p>${reasons(value.reason_codes)?`<p>${esc(reasons(value.reason_codes))}</p>`:''}<button data-adopt="${esc(value.variant_id)}" ${value.available && !value.research_only?'':'disabled'}>采用此方案</button></div>`).join('')}`;
}
