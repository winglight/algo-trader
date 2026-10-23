import {request,sessionSubject} from './api';
import {optionLabel} from './contract-labels';

type Row=Record<string,any>;
const row=(value:any):Row=>value && typeof value==='object'?value:{};
const rows=(value:any):Row[]=>Array.isArray(value)?value:[];
export type PlanRecommendation={basketId:string;resourceVersion?:number;basket?:Row;proposal?:Row;advice?:Row;error?:string;estimatedAt?:string;draftSaved?:boolean};
// A refresh replaces the page's AbortSignal. Carry only a completed result to
// the freshly bound page; no command or automatic adoption is replayed.
const completed=new Map<string,PlanRecommendation>();
const key=(basketId:string)=>sessionSubject()+'\n'+basketId;
export function retainPlanRecommendation(value:PlanRecommendation){completed.set(key(value.basketId),value);}
export function takePlanRecommendation(basketId:string){const id=key(basketId),value=completed.get(id);completed.delete(id);return value;}

export async function recommendSavedPlan(path:string,signal:AbortSignal,result:PlanRecommendation,progress:(message:string)=>void){
  progress('草稿已保存，正在读取最新版本并生成整套候选…');
  const basket=await request<Row>(path,signal),draft=row(basket.draft),spec=row(draft.spec);
  result.basket=basket;result.resourceVersion=basket.resource_version;
  if(!spec.legs)throw new Error('草稿已保存，但尚未读取到完整计划。请刷新后重试推荐。');
  const job=await request<Row>(path+'/proposals',signal,{expected_version:basket.resource_version,groups:spec.groups,template_pins:spec.template_pins||[],target_at:null},true);
  const proposal=await request<Row>('/proposals/'+encodeURIComponent(String(job.resource_id)),signal);
  result.proposal=proposal;
  progress('候选已生成，正在请 AI 比较整套价格、入场与退出条件…');
  const packet=await request<Row>(path+'/algorithm-options?proposal_id='+encodeURIComponent(String(proposal.proposal_id)),signal);
  const advice=await request<Row>(path+'/algorithm-recommendation',signal,{expected_version:packet.resource_version,packet_hash:packet.packet_hash,proposal_id:proposal.proposal_id,candidate_id:null,rationale:null},true);
  if(advice.resource_version!==basket.resource_version || advice.proposal_id!==proposal.proposal_id || !rows(proposal.variants).some(v=>v.variant_id===advice.candidate_id))throw new Error('AI 建议对应的草稿版本已改变，请重新推荐。');
  result.advice=advice;
  return result;
}

const labels:Record<string,string>={T01:'报价限价',T02:'被动限价等待',T03:'标的阈值入场',T04:'突破确认入场',T05:'目标利润限价',T06:'压力情景限价',T07:'固定距离跟随保护',T08:'利润确认后保本与分段',T09:'固定价格与截止退出',T10:'盘前估价、开盘复核'};
const exitLabels:Record<string,string>={net:'组合净价 SL / TP',any:'任一腿触发，整组退出',trailNet:'组合净价跟随止损',trailLeg:'逐腿跟随，整组退出',trailSpot:'底层价格跟随，整组退出'};
const time=(value:any)=>value && !isNaN(Date.parse(value))?new Date(value).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+' ET':value??'—';
export function planRecommendationHtml(result:PlanRecommendation,esc:(value:unknown)=>string){
  const advice=row(result.advice),proposal=row(result.proposal),variant=rows(proposal.variants).find(v=>v.variant_id===advice.candidate_id),spec=row(variant?.spec),base=row(row(result.basket?.draft).spec);
  const unavailable=rows(proposal.variants).filter(v=>v.variant_id!=='CUSTOM' && !(v.available || v.requires_model && v.calculation_available && v.model_template_pin));
  const fact=(label:string,value:any)=>`<div><dt>${label}</dt><dd>${esc(value??'—')}</dd></div>`;
  const failure=result.error?`<p class="notice" role="alert">${result.draftSaved?'草稿已保存。':'保存草稿未完成，已重新读取服务器状态。'}${esc(result.error)} 未采用 AI 方案，也未确认或开始交易。</p>`:'';
  if(!variant)return failure+`<p>当前草稿与价格已保留，可继续手动编辑${result.proposal?'，或查看此次已生成的候选方案':''}。</p>${result.proposal?'<button type="button" data-compare-recommendation>查看所有候选</button>':''}`;
  // Quote alternatives carry their own exact spec and allocation layers. In
  // particular T02/T08 differ from proposal.price_layers after net-tick rounding.
  // Model calculations intentionally have spec:null; adoption builds the spec
  // only after independent Risk review, so keep their cap separate from the
  // current draft's prices instead of inventing a final model execution plan.
  const model=variant.requires_model===true,hasSpec=!!variant.spec&&!model,terms=hasSpec?spec:base;
  const entry=row(terms.entry_policy),exit=row(terms.exit_policy),risk=row(terms.risk_policy),rule=row(exit.rule),refs=rows(rule.leg_prices),gate=row(exit.profit_gate);
  const layers=Array.isArray(variant.price_layers)?rows(variant.price_layers):rows(proposal.price_layers);
  const prefix=hasSpec?'':'当前草稿';
  const trailing=exit.trailing_enabled===true,tpEnabled=!trailing||!exit.rule||rule.keep_take_profit===true;
  const exitName=Object.keys(gate).length?'组合保护，盈利后保本 / 分段退出':exitLabels[String(rule.mode)]||(trailing?'组合净价跟随止损':'组合净价与截止退出');
  const protectionFacts=fact(prefix+'组合 SL',exit.initial_stop_value)+fact(prefix+'组合 TP',tpEnabled?(exit.take_profit_value??'未设置'):'未启用固定 TP')+fact('退出执行',exitName+(model?'（当前条款，采用时复核）':''));
  const cap=variant.entry_signed_limit??row(variant.calculation).entry_signed_limit;
  const priceFacts=model?fact('模型建议入场上限（研究计算）',cap)+fact('当前保留组合开仓限价',base.order_policy?.entry_signed_limit):fact('组合开仓净限价',spec.order_policy?.entry_signed_limit??cap);
  const exitExtras=Object.keys(gate).length?fact('保本激活净利润 / 每组',gate.activation_profit_cash_per_group)+fact('拟保留净利润 / 每组',gate.retained_profit_cash_per_group)+(gate.stage_close_groups?fact('分段平仓组数',gate.stage_close_groups)+fact('分段利润门槛 / 每组',gate.stage_profit_cash_per_group):''):trailing?fact('追踪距离',exit.trailing_distance)+fact('追踪激活利润',exit.trailing_activation_profit):'';
  const legs=rows(spec.legs).length?rows(spec.legs):rows(base.legs);
  return `${failure}<section class="whole-plan-recommendation"><h3>AI 推荐整套计划 · ${esc(labels[String(variant.variant_id)]||variant.variant_id)}</h3><p>${esc(advice.rationale)}</p><p class="section-note">AI 选择方案；价格由服务端行情或模型计算。组数、交易时段和风险上限沿用刚保存的草稿。只有采用后才替换草稿，确认与开始仍需分别操作。</p>
    ${model?'<p class="notice">这是模型研究候选，尚无最终执行计划。模型入场上限与当前草稿限价分开显示；逐腿价格和退出条款为当前保留值，采用时由服务端独立风险复核后确定。</p>':''}
    <div class="table-wrap"><table aria-label="推荐整套计划逐腿价格"><caption>${model?'当前保留的逐腿参考；模型净价上限不等于逐腿成交价格':'所选候选的逐腿价格参考'}</caption><thead><tr><th>合约 / 方向 / 数量</th><th>开仓参考</th><th>SL 参考</th><th>TP 参考</th><th>价格来源</th></tr></thead><tbody>${legs.map(leg=>{const ref=refs.find(v=>v.leg_id===leg.leg_id),layer=layers.find(v=>v.leg_id===leg.leg_id);return `<tr><td>${esc(optionLabel(row(leg.contract)))}<small>${leg.ratio>0?'买入':'卖出'} ${esc(Math.abs(leg.ratio)*Number(spec.groups??proposal.groups??base.groups))} 张</small></td><td>${esc(ref?.entry??layer?.effective_reference_price??layer?.reference?.entry??'未提供')}</td><td>${esc(ref?.stop??'按组合值')}</td><td>${esc(ref?.take_profit??'按组合值')}</td><td>${esc(model?'当前草稿参考':layer?.pricing_basis==='PASSIVE_MIDPOINT_WITH_NET_TICK_ALLOCATION'?'同快照中点 / 净价取整':layer?.selected_source==='MANUAL'?'人工参考':layer?.selected_source==='B'?'模型计算':'行情计算')}</td></tr>`;}).join('')}</tbody></table></div>
    <dl class="plan-facts">${priceFacts}${protectionFacts}${exitExtras}${fact('含费用最大损失（计算）',row(variant.expiry_risk_cash).max_loss_cash)}${fact('组数（沿用）',spec.groups??proposal.groups??base.groups)}${fact('最大损失预算（沿用）',risk.max_loss_cash)}${fact('允许开仓',time(entry.valid_from))}${fact('开仓截止',time(entry.entry_deadline))}${fact('必须退出',time(exit.due_at))}${fact('启动方式（沿用）',entry.mode==='DAILY_FIRST_APPROVED'?'每日首轮自动':'每日人工开始')}${model?fact('模型固定目标时刻',time(variant.target_at??proposal.target_at)):''}</dl>
    <p class="section-note">逐腿价格是组合分配参考；组合按净限价委托。只有逐腿触发方式按腿检查，T08 使用组合净利润门槛；具体退出条件以上方退出执行为准，触发不保证成交价。</p>
    ${rows(row(result.basket?.draft).price_inputs).some(v=>v.selected_source==='MANUAL')?'<p class="notice">刚保存的人工价格仍保留在草稿中。采用下方候选会使用上表方案价格，请核对与人工价格的差异。</p>':''}
    ${unavailable.length?`<details><summary>未纳入推荐的方案及缺失条件（${unavailable.length}）</summary><ul>${unavailable.map(v=>`<li>${esc(labels[String(v.variant_id)]||v.variant_id)}：${esc((v.reason_codes||[]).join('、')||'模型输入或模板尚未齐备')}</li>`).join('')}</ul></details>`:''}
    <button class="primary" type="button" data-use-plan-recommendation>采用此整套建议</button> <button type="button" data-compare-recommendation>查看所有候选</button></section>`;
}
