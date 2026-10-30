import {withCurrentPlanVersion} from './plan-version';
import {savedPlanInputs} from './workspace-model';
import {paintConstraintSummary,signedReference} from './workspace-constraints';
import {optionLabel} from './contract-labels';
import {workspaceSpec} from './workspace-model';
import {request,ApiError} from './api';
import {bindAlgorithmPriceDialog} from './algorithm-price-dialog';
type Row=Record<string,any>;
class WorkspaceInputError extends Error {}
const row=(x:any):Row=>x && typeof x==='object'?x:{};
const number=(x:any)=>Number.isFinite(Number(x))?Number(x):0;
const decimal=(x:number)=>String(Number(x.toFixed(10)));
export function nyInput(value:any){if(!value || isNaN(Date.parse(value)))return '';const parts=new Intl.DateTimeFormat('sv-SE',{timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(new Date(value));return parts.replace(' ','T');}
export function nyUTC(value:string){
  if(!/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?$/.test(value))throw new Error('请填写纽约日期与时间。');
  const target=Date.parse(value+'Z');let guess=target;
  for(let i=0;i<3;i++)guess+=target-Date.parse(nyInput(new Date(guess).toISOString())+'Z');
  const result=new Date(guess).toISOString();
  if(nyInput(result).slice(0,value.length)!==value)throw new Error('纽约夏令时切换中该时刻不存在，请重新选择。');
  return result;
}
const trailingLabel=(mode:string)=>mode==='trailLeg'?'每腿 Bid / Ask 固定跟随价差 / USD':mode==='trailSpot'?'底层固定跟随价差 / USD':'组合净清算价固定跟随价差 / USD';
function field(name:string,label:string,value:any,esc:(x:any)=>string,type='number',extra=''){return `<label>${label}<input form="preferences" name="${name}" type="${type}" value="${esc(value??'')}" ${extra} ${type==='number'?'step="any"':''}></label>`;}
export function scheduleFields(spec:Row,esc:(x:any)=>string){const p=row(spec.entry_policy),s=row(p.schedule),e=row(spec.exit_policy),today=nyInput(new Date().toISOString()).slice(0,10),last=(spec.legs||[]).map((l:Row)=>l.contract.expiry).sort()[0]||today;
return `<fieldset class="v9-schedule"><legend>有效交易日与每天开仓窗口 · 纽约时间</legend><div class="form-grid">${field('schedule.valid_from','有效起始日',s.valid_from||p.trade_date||today,esc,'date',`max="${last}" required`)}${field('schedule.valid_to','有效结束日',s.valid_to||p.trade_date||today,esc,'date',`max="${last}" required`)}${field('schedule.entry_start','每天允许开仓',s.entry_start||nyInput(p.valid_from).slice(11,16)||'09:30',esc,'time','required')}${field('schedule.entry_end','每天开仓截止',s.entry_end||nyInput(p.entry_deadline).slice(11,16)||'10:30',esc,'time','required')}</div><p class="section-note">按真实交易日历取交集；开仓截止后持仓保护继续。自动首轮须在当天开窗前确认，否则从下一个符合条件的交易日开始。每天仅自动首轮，后续轮次需人工开始。</p><div class="form-grid">${field('schedule.day_stop_minutes','结束前停止新开仓 / 分钟',s.day_stop_minutes??5,esc)}${field('schedule.close_buffer_minutes','收盘退出缓冲 / 分钟',s.close_buffer_minutes??15,esc)}${field('schedule.overnight_review_minutes','隔夜复核提前量 / 分钟',s.overnight_review_minutes??30,esc)}${field('schedule.stress_spot_percent','隔夜标的压力 / %',s.stress_spot_percent??'2',esc)}${field('schedule.stress_iv_points','隔夜 IV 压力 / 百分点',s.stress_iv_points??'5',esc)}${field('schedule.stress_budget_cash','隔夜压力预算 / USD',s.stress_budget_cash??'400',esc)}</div></fieldset>`;}
export function entryTriggerControls(spec:Row,esc:(x:any)=>string){
 const tr=row(row(spec.entry_policy).underlying_trigger),bars=row(row(spec.entry_policy).closed_bar_trigger);
 return `<label>实际开仓触发<select form="preferences" name="spot-trigger"><option value="none">有效期权会话 + 报价 / 净限价</option><option value="AT_OR_BELOW" ${tr.direction==='AT_OR_BELOW'?'selected':''}>标的 ≤ 指定触发价</option><option value="AT_OR_ABOVE" ${tr.direction==='AT_OR_ABOVE'?'selected':''}>标的 ≥ 指定触发价</option></select></label><details><summary>T04 · 突破确认条件</summary><label><input form="preferences" type="checkbox" name="closed-breakout" ${bars.level?'checked':''}>使用已完成 K 线确认突破</label>${field('breakout-level','突破标的价格',bars.level??'',esc,'number','min="0.000001"')}<label>突破方向<select form="preferences" name="breakout-direction"><option value="AT_OR_ABOVE" ${bars.direction==='AT_OR_ABOVE'?'selected':''}>向上突破</option><option value="AT_OR_BELOW" ${bars.direction==='AT_OR_BELOW'?'selected':''}>向下突破</option></select></label><label>K 线周期<select form="preferences" name="breakout-timeframe">${['1Min','5Min','15Min','30Min'].map(v=>`<option value="${v}" ${bars.timeframe===v?'selected':''}>${v}</option>`).join('')}</select></label>${field('breakout-count','连续完成确认根数',bars.confirmation_bars??1,esc,'number','min="1" max="20"')}<p class="section-note">要求前一根收于阈值另一侧，随后每根确认线完成且当前标的仍满足方向。未完成和未来 K 线不参与判断。</p></details>`;
}
export function scenarioControls(spec:Row,esc:(x:any)=>string){
 const s=row(spec.valuation_scenario),p=row(spec.entry_policy),tr=row(p.underlying_trigger),on=!!s.opinion_enabled,base=s.entry_at?Date.parse(s.entry_at):Date.now(),target=s.target_at?Date.parse(s.target_at):base+8640000;
 return `<div class="opinion-toggle"><label class="checkrow"><input form="preferences" type="checkbox" id="enable-opinion" ${on?'checked':''}><b>加入用户价格判断（可选）</b></label><small data-opinion-note>${on?'仅此组合使用这份判断；不会修改模板或其他组合。':'未启用：不显示“预期价格路径”，也不绘制虚构的未来上涨曲线。'}</small></div><div id="opinion-fields" ${on?'':'hidden'}><div class="form-grid opinion-controls"><label>预期价格路径（用户可选）<select form="preferences" name="scenario.path">${[['none','不指定路径，仅指定终点'],['up','持续上涨'],['down','持续下跌'],['pullback','回调后上涨'],['range','区间往返']].map(([v,l])=>`<option value="${v}" ${s.path===v?'selected':''}>${l}</option>`).join('')}</select></label>${field('scenario.target_spot','目标标的价格',s.target_spot??'',esc)}${field('scenario.stop_spot','压力情景标的价格',s.stop_spot??'',esc)}${field('scenario.horizon_days','观点时长 / 天',Math.max(.0001,(target-base)/86400000),esc,'number','min="0.0001"')}${field('scenario.entry_minutes','预计入场 / 分钟后',0,esc,'number','min="0"')}<span data-opinion-entry-host>${field('scenario.entry_spot','估值用拟入场标的价',tr.level??s.entry_spot??'',esc)}</span>${field('scenario.iv_shift_points','IV 平移 / 百分点',s.iv_shift_points??'0',esc,'number','min="-15" max="20"')}<span data-target-profit-field ${s.algorithm==='target'?'':'hidden'}>${field('scenario.target_profit_cash','目标净利润 / USD',s.target_profit_cash??'120',esc,'number','min="0"')}</span></div><p class="section-note" id="opinion-clock" data-target-at="${esc(s.target_at??'')}" data-entry-at="${esc(s.entry_at??'')}"></p><div id="scenario-chart" aria-label="用户价格情景图"></div><p class="section-note">可拖动入场、压力和目标线，或编辑上方数字；固定目标时刻保存后不会跨日顺延。</p></div><div class="workspace-estimate-actions"><button type="button" id="estimate-workspace">更新逐腿 A / B 建议</button><span id="workspace-estimate-status" role="status"></span></div>`;
}
export function exitControls(spec:Row,esc:(x:any)=>string){const e=row(spec.exit_policy),r=row(e.rule),mode=r.mode||(e.trailing_enabled?'trailNet':'net');return `<div class="valuation-exit"><label>平仓规则<select form="preferences" id="exit-rule">${[['net','固定：组合净价 SL / TP'],['any','固定：任一腿 SL / TP，整组退出'],['trailNet','固定价差跟随：组合净清算价'],['trailLeg','固定价差跟随：各腿 Bid / Ask'],['trailSpot','固定价差跟随：底层价格']].map(([v,l])=>`<option value="${v}" ${mode===v?'selected':''}>${l}</option>`).join('')}</select></label><div id="trailing-fields" ${mode.startsWith('trail')?'':'hidden'}>${field('exit_policy.trailing_distance',trailingLabel(mode),e.trailing_distance??'0.3',esc,'number','min="0.000001"')}<label class="checkrow"><input form="preferences" name="keep-tp" type="checkbox" ${r.keep_take_profit?'checked':''}>同时保留固定组合 TP</label></div><div id="underlying-trailing" ${mode==='trailSpot'?'':'hidden'}><label>底层有利方向（显式选择）<select form="preferences" name="underlying-direction"><option value="UP" ${r.underlying_direction==='UP'?'selected':''}>上涨有利 · SL 只能上移</option><option value="DOWN" ${r.underlying_direction==='DOWN'?'selected':''}>下跌有利 · SL 只能下移</option></select></label>${field('underlying-stop','底层初始 SL / USD',r.underlying_stop??row(spec.valuation_scenario).stop_spot??'',esc,'number','min="0.000001"')}</div></div><p class="notice">逐腿跟随使用多头 Bid、空头 Ask；任一腿触发则整组退出。底层跟随需明确方向。跟随 SL 只收紧，逐腿和底层跟随仍保留初始组合风险底线。</p>`;}
export function priceCard(leg:Row,index:number,draft:Row,spec:Row,esc:(x:any)=>string,snapshot:Row={}){
 const l=row((draft.price_layers||[]).find((x:Row)=>x.leg_id===leg.leg_id)),s=row((draft.price_inputs||[]).find((x:Row)=>x.leg_id===leg.leg_id)),frozen=row((snapshot.legs||[]).find((x:Row)=>x.leg_id===leg.leg_id)),source=s.selected_source||l.selected_source||frozen.selected_source||'A';
 const retained=row(source==='B'?l.b_reference:l.reference),actual=row(row(spec.exit_policy).rule?.leg_prices?.find((x:Row)=>x.leg_id===leg.leg_id));
 const ref:Row={...retained,entry:l.effective_reference_price??s.manual_price??frozen.entry_reference_price??retained.entry,...actual},q=row(l.a),a=l.a_price??(leg.ratio>0?q.ask:q.bid),b=row(l.b).model_price,c=leg.contract;
 const state=source==='MANUAL'?'人工覆盖':source==='B'?'已采用 B':'默认 A';
 return `<article class="draft-price-card leg-price" data-leg="${esc(leg.leg_id)}" data-ratio="${leg.ratio}"><header><button type="button" class="contract-chart-link" data-open-contract="${esc(c.contract_id)}" title="${esc(c.expiry)} · × ${c.multiplier} · 查看合约 K 线">L${index+1} ${esc(optionLabel(c))}</button><span data-planned-quantity class="badge ${leg.ratio<0?'red':''}">${leg.ratio>0?'买':'卖'} ${Math.abs(leg.ratio)*(spec.groups||1)} 张</span></header><div class="draft-quote-grid">${['bid','ask','mid'].map(k=>`<div><label ${k==='mid'?'data-draft-mid-label':''}>${k==='mid'?'快照 Mid':k==='bid'?'Bid':'Ask'}</label><b data-draft-quote="${k}">${esc(k==='mid'?q.bid!=null&&q.ask!=null?decimal((number(q.bid)+number(q.ask))/2):'—':q[k]??'—')}</b></div>`).join('')}</div><p class="draft-quote-source" data-draft-live-leg="${esc(c.contract_id)}">${q.as_of?esc((q.feed||'已保存报价')+' · '+nyInput(q.as_of)+' ET'):'等待本地期权报价'}</p><div class="recommend-row a"><div><label>A · 当前期权数据建议</label><strong data-reference-a>${esc(a??'—')}</strong><small><span data-price-method-note>所选定价方法</span> · <span data-price-source-note>${state}</span></small></div><button type="button" data-pick-price="A">${source==='A'?'默认':'采用 A'}</button></div><div class="recommend-row b"><div><label>B · 根据当前底层价格重估</label><strong data-reference-b>${esc(b??'—')}</strong><small>模型估值 · 非期权 Bid / Ask</small></div><button type="button" data-pick-price="B">采用 B</button></div><select form="preferences" name="price-source" aria-label="采用来源" hidden>${['A','B','MANUAL'].map(v=>`<option value="${v}" ${source===v?'selected':''}>${v==='MANUAL'?'人工覆盖':v+' · 已采用参考'}</option>`).join('')}</select><div class="draft-quote-grid priceinputs">${[['entry','计划入场'],['stop','初始 SL 参考'],['take_profit','TP 参考']].map(([v,label])=>field('leg-'+v,label,ref[v]??(v==='entry'?l.effective_reference_price??s.manual_price??'':''),esc,'number','min="0.000001" required')).join('')}</div><input form="preferences" type="hidden" name="manual-price" value="${esc(s.manual_price??ref.entry??'')}"><label data-manual-field ${source==='MANUAL'?'':'hidden'}>手填依据<input form="preferences" name="override-reason" value="${esc(s.override_reason??'')}"></label></article>`;
}
export function editorValues(panel:Element,item:Row,output:Row){
 const get=(name:string)=>(panel.querySelector(`[name="${name}"]`) as HTMLInputElement|HTMLSelectElement)?.value??'';
 const checked=(name:string)=>(panel.querySelector(`[name="${name}"]`) as HTMLInputElement)?.checked??false;
 const clock=panel.querySelector<HTMLElement>('#opinion-clock'),opinion=panel.querySelector<HTMLInputElement>('#enable-opinion')?.checked??false;
 const algorithm=(panel.querySelector('#pricing-method') as HTMLSelectElement)?.value??row(row(savedPlanInputs(item)).spec).valuation_scenario?.algorithm??'quote';
 const scenario={algorithm,opinion_enabled:opinion,path:get('scenario.path')||'none',entry_spot:get('scenario.entry_spot')||'0',stop_spot:get('scenario.stop_spot')||'0',target_spot:get('scenario.target_spot')||'0',iv_shift_points:get('scenario.iv_shift_points')||'0',target_profit_cash:get('scenario.target_profit_cash')||'0',target_at:opinion?clock?.dataset.targetAt||null:null,entry_at:opinion?clock?.dataset.entryAt||null:null};
 const schedule:any={timezone:'America/New_York',valid_from:get('schedule.valid_from'),valid_to:get('schedule.valid_to'),entry_start:get('schedule.entry_start'),entry_end:get('schedule.entry_end'),monitor_minutes:Number((panel.querySelector('#monitor-minutes') as HTMLInputElement)?.value)||60};
 for(const key of ['day_stop_minutes','close_buffer_minutes','overnight_review_minutes'])schedule[key]=Number(get('schedule.'+key));
 for(const key of ['stress_spot_percent','stress_iv_points','stress_budget_cash'])schedule[key]=get('schedule.'+key);
 const mode=(panel.querySelector('#exit-rule') as HTMLSelectElement)?.value||'net',trigger=get('spot-trigger');
 const prices=Array.from(panel.querySelectorAll<HTMLElement>('[data-leg]')).map(el=>{const value=(n:string)=>(el.querySelector(`[name="${n}"]`) as HTMLInputElement).value;return {leg_id:el.dataset.leg,entry:value('leg-entry'),stop:value('leg-stop'),take_profit:value('leg-take_profit')};});
 output.valuation_scenario=scenario;
 Object.assign(output.entry_policy,{mode:checked('daily-manual')?'MANUAL_START':'DAILY_FIRST_APPROVED',schedule,trade_date:schedule.valid_from,valid_from:nyUTC(schedule.valid_from+'T'+schedule.entry_start),entry_deadline:nyUTC(schedule.valid_to+'T'+schedule.entry_end),trigger:'IMMEDIATE_WHEN_ELIGIBLE'});
 if(trigger && trigger!=='none')output.entry_policy.underlying_trigger={direction:trigger,level:scenario.entry_spot};
 if(checked('closed-breakout'))output.entry_policy.closed_bar_trigger={direction:get('breakout-direction'),level:get('breakout-level'),timeframe:get('breakout-timeframe'),confirmation_bars:Number(get('breakout-count'))};
 Object.assign(output.exit_policy,{trailing_enabled:mode.startsWith('trail'),trailing_activation_profit:mode.startsWith('trail')?'0':null,trailing_distance:mode.startsWith('trail')?get('exit_policy.trailing_distance'):null,rule:{mode,leg_prices:prices,underlying_direction:mode==='trailSpot'?get('underlying-direction'):null,underlying_stop:mode==='trailSpot'?get('underlying-stop'):null,keep_take_profit:mode.startsWith('trail')?checked('keep-tp'):true}});
 if(checked('profit-gate-enabled')){
  if(mode!=='net')throw new Error('T08 保本保护使用固定组合净价退出规则。');
  output.exit_policy.profit_gate=Object.fromEntries(['activation_profit_cash_per_group','retained_profit_cash_per_group','closing_fee_bound_cash_per_group','exit_slippage_bound_cash_per_group'].map(k=>[k,get('profit-gate-'+k)]));
  if(checked('profit-stage-enabled'))Object.assign(output.exit_policy.profit_gate,{stage_close_groups:Number(get('profit-gate-stage_close_groups')),stage_profit_cash_per_group:get('profit-gate-stage_profit_cash_per_group')});
  output.exit_policy.rule=null;
 }
 const composerMode=panel.querySelector<HTMLSelectElement>('[data-composer-exit]')?.value;
 if(composerMode==='legacyTrail'){
  const previous=row(workspaceSpec(item).exit_policy);
  Object.assign(output.exit_policy,{trailing_enabled:true,trailing_activation_profit:previous.trailing_activation_profit??'0',rule:null});
 }
 if(!mode.startsWith('trail'))output.exit_policy.take_profit_value=output.exit_policy.take_profit_value||null;
 const state=panel.querySelector<HTMLElement>('#workspace-estimate-status');
 output.workspace_estimate_id=state?.dataset.estimateId||row(savedPlanInputs(item)).workspace_estimate_id||null;
 output.workspace_estimate_hash=state?.dataset.estimateHash||row(savedPlanInputs(item)).workspace_estimate_hash||null;
 if(state?.dataset.priceAlgorithmAdoption)output.price_algorithm_adoption=JSON.parse(state.dataset.priceAlgorithmAdoption);
 return output;
}
export function profitGateControls(spec:Row,esc:(x:any)=>string){
 const gate=row(row(spec.exit_policy).profit_gate);
 return `<details><summary>T08 · 确认利润后保本与分段</summary><label><input form="preferences" type="checkbox" name="profit-gate-enabled" ${Object.keys(gate).length?'checked':''}>启用实际成交与费用后的利润门槛</label><div class="form-grid">${[['activation_profit_cash_per_group','净利润激活门槛 / 每组 USD'],['retained_profit_cash_per_group','拟保留净利润 / 每组 USD'],['closing_fee_bound_cash_per_group','未来平仓费用上界 / 每组 USD'],['exit_slippage_bound_cash_per_group','未来平仓滑点上界 / 每组 USD']].map(([k,label])=>field('profit-gate-'+k,label,gate[k],esc,'number','min="0"')).join('')}</div><label><input form="preferences" type="checkbox" name="profit-stage-enabled" ${gate.stage_close_groups?'checked':''}>达到独立利润门槛后分段减仓一次</label><div class="form-grid">${field('profit-gate-stage_close_groups','分段平仓组数（须保留至少 1 组）',gate.stage_close_groups,esc,'number','min="1" max="19" step="1"')}${field('profit-gate-stage_profit_cash_per_group','分段净利润门槛 / 每组 USD',gate.stage_profit_cash_per_group,esc,'number','min="0"')}</div><p class="section-note">只有整比例实际开仓和最终费用齐备才提升组合止损；以后只收紧。保本值是退出触发，不保证成交与最终净收益。分段成交以原生订单终态与实际归属数量为准；剩余组数继续保护，止损和截止退出优先。</p></details>`;
}
export function bindWorkspaceEditor(panel:HTMLElement,item:Row,signal:AbortSignal,run:(fn:()=>Promise<void>)=>Promise<void>,dirty:()=>void,onError:(x:unknown)=>void){
 const input=(name:string)=>panel.querySelector<HTMLInputElement|HTMLSelectElement>(`[name="${name}"]`)!;
 const status=panel.querySelector<HTMLElement>('#workspace-estimate-status');if(!status)return;
 const spec=workspaceSpec(item),clock=panel.querySelector<HTMLElement>('#opinion-clock')!,opinion=panel.querySelector<HTMLInputElement>('#enable-opinion')!;
 const eventOwner=panel.querySelector<HTMLElement>('#plan-actions')||panel;
 const algorithmRequest=()=>({expected_version:item.resource_version,purpose:'RESEARCH',
  scenario:{algorithm:(panel.querySelector('#pricing-method') as HTMLSelectElement).value,opinion_enabled:opinion.checked,
   path:input('scenario.path').value||'none',entry_spot:input('scenario.entry_spot').value||'0',stop_spot:input('scenario.stop_spot').value||'0',
   target_spot:input('scenario.target_spot').value||'0',iv_shift_points:input('scenario.iv_shift_points').value||'0',target_profit_cash:input('scenario.target_profit_cash').value||'0',
   target_at:opinion.checked?clock.dataset.targetAt||null:null,entry_at:opinion.checked?clock.dataset.entryAt||null:null},
  groups:Number(input('groups').value),adverse_buffer:input('adverse_buffer').value,total_fee_bound_cash:input('total_fee_bound_cash').value,
  risk_budget_cash:input('risk_policy.max_loss_cash').value,include_model:true});
 bindAlgorithmPriceDialog(eventOwner,item,signal,value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]!)),{
  read:algorithmRequest,runtime:()=>item.status==='RUNNING',apply:(result,groups)=>{
   const mode=panel.querySelector<HTMLSelectElement>('#exit-rule')?.value;
   if(!['net','any'].includes(mode||''))throw new Error('当前退出方式与 GEX 逐腿价格组不兼容；请选择现有组合净价或逐腿固定价退出方式后重新生成。');
   if(Date.parse(result.expires_at)<=Date.now())throw new Error('建议已过期，请重新生成。');
   const native=result.workspace_estimate;if(!native)throw new Error('缺少原生报价估值证据。');
   const legIds=Array.from(panel.querySelectorAll<HTMLElement>('[data-leg]')).map(card=>card.dataset.leg!);
   for(const identity of groups){const group=result.advice.field_groups.find((g:Row)=>g.group_id===identity&&g.available);
    if(!group||group.leg_prices.length!==legIds.length||!legIds.every(id=>group.leg_prices.some((price:Row)=>price.leg_id===id)))throw new Error('建议字段组不完整，未修改原输入。');
   }
   (panel.querySelector('#pricing-method') as HTMLSelectElement).value='quote';opinion.checked=false;updateOpinion();
   estimate=native;savedLayersCurrent=false;
   for(const card of panel.querySelectorAll<HTMLElement>('[data-leg]')){
    const id=card.dataset.leg!,source=card.querySelector<HTMLSelectElement>('[name=price-source]')!;
    const entrySelected=groups.includes('entry_prices'),quoteSource=result.request.quote_source;
    source.value=entrySelected&&quoteSource!=='MANUAL'?quoteSource:'MANUAL';
    for(const identity of groups){const group=result.advice.field_groups.find((g:Row)=>g.group_id===identity&&g.available),price=group?.leg_prices.find((p:Row)=>p.leg_id===id);
     if(!price)throw new Error('建议字段组不完整，未采用。');
     card.querySelector<HTMLInputElement>(`[name="leg-${({entry_prices:'entry',sl_prices:'stop',tp_prices:'take_profit'} as Record<string,string>)[identity]}"]`)!.value=price.price;
    }
    const manual=source.value==='MANUAL';card.querySelector<HTMLInputElement>('[name=manual-price]')!.value=manual?card.querySelector<HTMLInputElement>('[name=leg-entry]')!.value:'';
    card.querySelector<HTMLInputElement>('[name=override-reason]')!.value=manual?(entrySelected?'明确采纳 GEX 人工参考开仓价':'本次只采纳 GEX 退出组；明确保留原开仓参考'):'';
    card.querySelector('[data-price-source-note]')!.textContent=entrySelected?'GEX · '+quoteSource:'保留原开仓参考 · GEX 退出组';
    card.querySelectorAll<HTMLElement>('[data-manual-field]').forEach(element=>element.hidden=!manual);
    const layer=native.price_layers.find((p:Row)=>p.leg_id===id);if(layer){card.querySelector('[data-reference-a]')!.textContent=layer.a_price;card.querySelector('[data-reference-b]')!.textContent=layer.b.model_price??'不可用';}
   }
   status.dataset.estimateId=native.estimate_id;status.dataset.estimateHash=native.estimate_hash;
   syncNet();dirty();
   status.dataset.priceAlgorithmAdoption=JSON.stringify({result_id:result.result_id,snapshot_hash:result.snapshot_hash,selected_group_ids:groups,manual_conflicts_confirmed:true});
   feedback('已将勾选的 GEX 完整价格组采纳到草稿；未保存、未启动交易。');
   eventOwner.dispatchEvent(new CustomEvent('workspace-plan-values-updated',{bubbles:true}));
  }
 });
 let estimate:Row|null=null,savedLayersCurrent=true;
 const settings=panel.querySelector<HTMLDialogElement>('#trade-settings');
 let pending:{key:string;controller:AbortController;promise:Promise<Row>}|null=null,sourceUpdateQueued=false,initialPricesNeeded=false;
 const stopEstimate=()=>{pending?.controller.abort();};
 signal.addEventListener('abort',stopEstimate,{once:true});
 // All source selectors are updated synchronously by the composer. Read their
 // final state once, rather than estimating once per missing leg reference.
 const requestSelectedPrices=()=>{if(sourceUpdateQueued)return;sourceUpdateQueued=true;queueMicrotask(()=>{
  sourceUpdateQueued=false;if(!signal.aborted)void estimateCurrentWorkspace(true).catch(reportEstimateError);
 });};
 const reportEstimateError=(error:unknown)=>{if(!(error instanceof WorkspaceInputError)&&!(error&&typeof error==='object'&&'name' in error&&error.name==='AbortError'))onError(error);};
 const feedback=(message:string)=>{status.textContent=message;};
 function updateClock(reset=false){
  if(opinion.checked && (reset || !clock.dataset.targetAt)){
   const now=Date.now(),minutes=number(input('scenario.entry_minutes').value),days=number(input('scenario.horizon_days').value);
   clock.dataset.entryAt=new Date(now+minutes*60000).toISOString();clock.dataset.targetAt=new Date(now+days*86400000).toISOString();
  }
  clock.textContent=opinion.checked?'固定目标 '+nyInput(clock.dataset.targetAt)+' ET · 预计入场 '+nyInput(clock.dataset.entryAt)+' ET':'';
 }
 function draw(){
  const host=panel.querySelector<HTMLElement>('#scenario-chart')!;if(!opinion.checked){host.innerHTML='';return;}
  const keys=['entry_spot','stop_spot','target_spot'],values=keys.map(k=>number(input('scenario.'+k).value));
  if(values.some(v=>v<=0)){host.textContent='填写正数价格后显示用户情景；不会自动生成观点。';return;}
  const lower=Math.min(...values),upper=Math.max(...values),pad=Math.max((upper-lower)*.3,upper*.001),low=lower-pad,high=upper+pad;
  const Y=(v:number)=>190-(v-low)/(high-low)*170,colors=['#4568df','#ca7a89','#148c7d'],labels=['拟入场','压力','目标'];
  const path=input('scenario.path').value;let points='';
  if(path==='up'||path==='down')points=`35,${Y(values[0])} 740,${Y(values[2])}`;
  if(path==='pullback')points=`35,${Y(values[0])} 270,${Y(values[1])} 740,${Y(values[2])}`;
  if(path==='range')points=`35,${Y(values[0])} 210,${Y(values[1])} 380,${Y(values[2])} 560,${Y(values[1])} 740,${Y(values[2])}`;
  host.innerHTML=`<svg viewBox="0 0 850 225" role="img" aria-label="用户条件路径，可拖动价格线">${points?`<polyline points="${points}" fill="none" stroke="#6477ac" stroke-width="2" stroke-dasharray="6 4"/>`:''}${keys.map((key,i)=>`<g><line x1="35" x2="740" y1="${Y(values[i])}" y2="${Y(values[i])}" stroke="${colors[i]}" stroke-dasharray="4 3"/><line data-scenario-drag="${key}" x1="35" x2="740" y1="${Y(values[i])}" y2="${Y(values[i])}" stroke="transparent" stroke-width="18" style="cursor:ns-resize;touch-action:none"/><text x="745" y="${Y(values[i])+4}" fill="${colors[i]}" font-size="12">${labels[i]} ${values[i]}</text></g>`).join('')}<text x="35" y="216" font-size="11" fill="#7e8ca0">预计入场</text><text x="570" y="216" font-size="11" fill="#7e8ca0">固定目标 · 条件假设</text></svg>`;
  host.querySelectorAll<SVGLineElement>('[data-scenario-drag]').forEach(line=>line.addEventListener('pointerdown',event=>{
   event.preventDefault();const svg=host.querySelector('svg')!,rect=svg.getBoundingClientRect(),key=line.dataset.scenarioDrag!;
   const move=(e:PointerEvent)=>{const y=(e.clientY-rect.top)/rect.height*225;input('scenario.'+key).value=decimal(Math.max(.01,low+(190-y)/170*(high-low)));};
   const end=()=>{window.removeEventListener('pointermove',move);window.removeEventListener('pointerup',end);input('scenario.'+key).dispatchEvent(new Event('input',{bubbles:true}));};
   window.addEventListener('pointermove',move,{signal});window.addEventListener('pointerup',end,{once:true,signal});
  },{signal}));
 }
 function syncNet(preserveSaved=false){
  const cards=Array.from(panel.querySelectorAll<HTMLElement>('[data-leg]'));
  for(const [key,target] of [['entry','order_policy.entry_signed_limit'],['stop','exit_policy.initial_stop_value'],['take_profit','exit_policy.take_profit_value']]){
   const values=cards.map(c=>({price:(c.querySelector(`[name="leg-${key}"]`) as HTMLInputElement).value,ratio:Number(c.dataset.ratio)}));
   // Group-only protection (T08, model plans and older T07) has independent
   // saved net thresholds. Reference layers must not overwrite them on mount.
   if(preserveSaved&&!row(spec.exit_policy).rule&&input(target)?.value!=='')continue;
   if(input(target))input(target).value=signedReference(values);
  }
  paintConstraintSummary(panel,spec);
  eventOwner.dispatchEvent(new window.CustomEvent('workspace-reference-changed',{bubbles:true}));
 }
 function selected(card:HTMLElement,source:string){
  const id=card.dataset.leg!,layer=estimate?.price_layers.find((v:Row)=>v.leg_id===id)||(savedLayersCurrent?row(savedPlanInputs(item)).price_layers?.find((v:Row)=>v.leg_id===id):null);
  if(source!=='MANUAL'){
   const price=source==='A'?layer?.a_price??layer?.effective_reference_price:layer?.b?.model_price;
   if(price==null){(card.querySelector('[name="price-source"]') as HTMLSelectElement).value=source;requestSelectedPrices();return;}
   const old=number((card.querySelector('[name="leg-entry"]') as HTMLInputElement).value);
   (card.querySelector('[name="leg-entry"]') as HTMLInputElement).value=String(price);
   const reference=source==='B'?layer.b_reference:layer.reference;
   for(const key of ['stop','take_profit']){const control=card.querySelector<HTMLInputElement>(`[name="leg-${key}"]`)!;
    const value=number(control.value);control.value=reference?.[key]!=null?String(reference[key]):decimal(old>0&&value>0?value*Number(price)/old:Number(price)*(key==='stop'?(Number(card.dataset.ratio)>0?.73:1.32):(Number(card.dataset.ratio)>0?1.4:.67)));}
   (card.querySelector('[name="manual-price"]') as HTMLInputElement).value='';
  }
  (card.querySelector('[name="price-source"]') as HTMLSelectElement).value=source;
  card.querySelector('[data-price-source-note]')!.textContent=source==='MANUAL'?'人工覆盖':source==='B'?'已采用 B':'默认 A';
  card.querySelector('[data-pick-price="A"]')!.textContent=source==='A'?'默认':'采用 A';
  card.querySelectorAll<HTMLElement>('[data-manual-field]').forEach(el=>el.hidden=source!=='MANUAL');
  syncNet();dirty();
 }
 panel.querySelectorAll<HTMLElement>('[data-leg]').forEach(card=>{
  card.querySelectorAll<HTMLButtonElement>('[data-pick-price]').forEach(button=>button.addEventListener('click',()=>selected(card,button.dataset.pickPrice!),{signal}));
  card.querySelector<HTMLSelectElement>('[name="price-source"]')!.addEventListener('change',event=>selected(card,(event.target as HTMLSelectElement).value),{signal});
  card.querySelector<HTMLInputElement>('[name="leg-entry"]')!.addEventListener('input',event=>{
   (card.querySelector('[name="manual-price"]') as HTMLInputElement).value=(event.target as HTMLInputElement).value;selected(card,'MANUAL');
  },{signal});
  for(const key of ['stop','take_profit'])card.querySelector(`[name="leg-${key}"]`)!.addEventListener('input',()=>{(card.querySelector('[name="manual-price"]') as HTMLInputElement).value=(card.querySelector('[name="leg-entry"]') as HTMLInputElement).value;selected(card,'MANUAL');},{signal});
 });
 for(const name of ['order_policy.entry_signed_limit','exit_policy.initial_stop_value','exit_policy.take_profit_value']){const control=input(name) as HTMLInputElement;if(control){control.readOnly=true;control.title='由逐腿价格与签名比例汇总';}}
 const mode=panel.querySelector<HTMLSelectElement>('#exit-rule')!;
 // Hidden controls still participate in native form validation. Inactive exit
 // modes must neither validate nor serialize, while retaining edits for a switch back.
 const syncExitControls=()=>{
  for(const [id,enabled] of [['trailing-fields',mode.value.startsWith('trail')],['underlying-trailing',mode.value==='trailSpot']] as const){
   const group=panel.querySelector<HTMLElement>('#'+id)!;group.hidden=!enabled;
   group.querySelectorAll<HTMLInputElement|HTMLSelectElement>('input,select').forEach(control=>control.disabled=!enabled);
  }
  input('exit_policy.trailing_distance').closest('label')!.firstChild!.textContent=trailingLabel(mode.value);
 };
 syncExitControls();
 mode.addEventListener('change',()=>{syncExitControls();syncNet();dirty();},{signal});
 input('keep-tp').addEventListener('change',()=>syncNet(),{signal});
 input('groups').addEventListener('input',()=>{paintConstraintSummary(panel,spec);const groups=Number(input('groups').value);panel.querySelectorAll<HTMLElement>('[data-leg]').forEach(card=>{const ratio=Number(card.dataset.ratio);card.querySelector('[data-planned-quantity]')!.textContent=(ratio>0?'买 ':'卖 ')+(Number.isInteger(groups)&&groups>0?Math.abs(ratio)*groups+' 张':'待设置');});},{signal});
 const pricing=panel.querySelector<HTMLSelectElement>('#pricing-method')!;
 pricing.value=row(spec.valuation_scenario).algorithm||'quote';
 pricing.addEventListener('change',()=>{if(['trigger','target'].includes(pricing.value)){opinion.checked=true;updateOpinion();}syncConditionalFields();dirty();},{signal});
 function syncConditionalFields(){
  const trigger=input('spot-trigger').value!=='none',label=input('scenario.entry_spot').closest('label')!;
  label.firstChild!.textContent=trigger?'实际标的触发价':'估值用拟入场标的价';
  panel.querySelector(trigger?'[data-primary-entry-host]':'[data-opinion-entry-host]')!.append(label);
  label.hidden=!trigger && !opinion.checked;
  panel.querySelector<HTMLElement>('[data-target-profit-field]')!.hidden=pricing.value!=='target';
  const source=panel.querySelector<HTMLElement>('[data-opinion-source]');if(source)source.textContent=opinion.checked?'用户输入':'未添加';
  panel.querySelector<HTMLElement>('[data-opinion-note]')!.textContent=opinion.checked?'仅此组合使用这份判断；不会修改模板或其他组合。':'未启用：不显示“预期价格路径”，也不绘制虚构的未来上涨曲线。';
 }
 function updateOpinion(){panel.querySelector<HTMLElement>('#opinion-fields')!.hidden=!opinion.checked;if(!opinion.checked && ['trigger','target'].includes(pricing.value))pricing.value='quote';syncConditionalFields();updateClock();draw();dirty();}
 opinion.addEventListener('change',updateOpinion,{signal});
 panel.querySelectorAll<HTMLInputElement|HTMLSelectElement>('[name^="scenario."]').forEach(control=>control.addEventListener('input',()=>{updateClock(['scenario.horizon_days','scenario.entry_minutes'].includes(control.name));draw();dirty();},{signal}));
 input('spot-trigger').addEventListener('change',()=>{syncConditionalFields();dirty();},{signal});
 syncConditionalFields();
 const estimateBody=(automatic=false)=>{
  for(const [name,label,positive] of [['adverse_buffer','每腿价格缓冲',false],['total_fee_bound_cash','费用上界',false],['risk_policy.max_loss_cash','单组合最大损失预算',true]] as const){
   const value=input(name).value;
   if(!/^(?:0|[1-9]\d*)(?:\.\d{1,12})?$/.test(value)||!Number.isFinite(Number(value))||(positive&&Number(value)<=0)){
    const message='请先填写有效的'+label+'，再计算建议。';feedback(message);
    if(!automatic)setTimeout(()=>{if(signal.aborted)return;const control=input(name),tab=control.closest<HTMLElement>('[data-plan-tab-panel]');if(tab)panel.querySelector<HTMLButtonElement>(`[data-plan-tab="${tab.dataset.planTabPanel}"]`)?.click();let details=control.closest<HTMLDetailsElement>('details');while(details){details.open=true;details=details.parentElement?.closest<HTMLDetailsElement>('details')??null;}control.focus();},0);
    throw new WorkspaceInputError(message);
   }
  }
  updateClock();const out=editorValues(panel,item,{entry_policy:{},exit_policy:{}}),body={expected_version:item.resource_version,purpose:'RESEARCH',scenario:out.valuation_scenario,groups:Number(input('groups').value),adverse_buffer:input('adverse_buffer').value,total_fee_bound_cash:input('total_fee_bound_cash').value,risk_budget_cash:input('risk_policy.max_loss_cash').value,include_model:opinion.checked||pricing.value!=='quote'||Array.from(panel.querySelectorAll<HTMLSelectElement>('[name="price-source"]')).some(s=>s.value==='B')};
  return body;
 };
 const calculateWorkspace=async(body:Row,current:AbortSignal)=>{
  feedback('正在读取本地报价并计算建议…');
  const basketPath='/baskets/'+encodeURIComponent(item.basket_id);
  const result=await withCurrentPlanVersion<Row>(basketPath,item,current,version=>request<Row>(basketPath+'/workspace/estimate',current,{...body,expected_version:version},true)).catch(error=>{
   const messages:Record<string,string>={
    OPTION_CATALOG_BUSY:'本地券商正在读取账户或行情，请稍后重新计算。',
    MODEL_SOURCE_UNCONFIGURED:'模型参考来源未配置：需要真实的利率、分红和交易日历输入。',
    REFERENCE_SOURCE_UNCONFIGURED:'本地参考数据源未配置，请检查交易端数据连接。',
    REFERENCE_SOURCE_UNAVAILABLE:'本地参考数据源暂时无法读取，请稍后重试。',
    MODEL_INPUT_STALE:'模型计算期间报价已过期，请使用最新行情重新计算。',
    QUOTE_MISSING:'期权合约报价不完整，请在有效行情恢复后重新计算。',
    QUOTE_STALE:'券商返回的期权报价已过期，暂时无法更新价格。盘前、休市或合约不活跃时可能没有新报价，请在有效行情恢复后重试；已填写的价格已保留。',
    QUOTE_NOT_EXECUTABLE:'当前期权报价不可用于估值，请检查行情权限与数据连接，并在有效行情恢复后重试；已填写的价格已保留。',
    QUOTE_LEG_SKEW:'各期权腿的报价时间不同步，请等待同步行情后重试；已填写的价格已保留。',
    QUOTE_FUTURE:'期权报价时间晚于服务端时间，请检查行情源与本地时钟后重试。',
    MODEL_IV_MISSING:'盘前模型估值需要最近的原生期权 IV。当前快照缺少 IV，请更新期权快照或使用已核实的人工价格。',
    PRICE_REFERENCE_UNAVAILABLE:'当前买卖价及每腿缓冲后的组合净价没有可用的止损或止盈空间。这是价格参考条件问题，不是风险预算不足或服务中断；请更新报价、核对价格缓冲或调整入场参考。原输入已保留，未生成虚构退出价格。',
    PLAN_EDIT_CONFLICT:'其他操作已修改计划或合约，本页输入已保留；请核对最新计划后重新编辑，未覆盖其他修改。',
    VERSION_CONFLICT:'组合状态再次变化，本页输入已保留，请重试更新行情。',
    RESOURCE_VERSION_CONFLICT:'组合状态再次变化，本页输入已保留，请重试更新行情。',
   };
   if(!current.aborted)feedback(error instanceof ApiError
    ?(messages[error.code] || error.message || '估值未完成，请稍后重试。')+'（'+error.code+'）'
    :'估值未完成，请检查数据连接后重试。');
   if(error instanceof ApiError&&messages[error.code])throw new ApiError(error.code,messages[error.code],error.status);
   throw error;
  });
  current.throwIfAborted();signal.throwIfAborted();initialPricesNeeded=false;estimate=result;status.dataset.estimateId=result.estimate_id;status.dataset.estimateHash=result.estimate_hash;
  for(const card of panel.querySelectorAll<HTMLElement>('[data-leg]')){
   const layer=result.price_layers.find((v:Row)=>v.leg_id===card.dataset.leg);if(!layer)continue;
   card.querySelector('[data-reference-a]')!.textContent=layer.a_price;card.querySelector('[data-reference-b]')!.textContent=layer.b.model_price??'未请求模型';
   const quote=layer.a;
   if(quote){
    card.querySelector('[data-draft-mid-label]')!.textContent='本次快照 Mid';
    for(const [key,value] of Object.entries({bid:quote.bid,ask:quote.ask,mid:quote.bid!=null&&quote.ask!=null?decimal((Number(quote.bid)+Number(quote.ask))/2):null})){
     const field=card.querySelector<HTMLElement>(`[data-draft-quote="${key}"]`)!;field.textContent=value==null?'—':String(value);delete field.dataset.stale;
    }
    card.querySelector('[data-draft-live-leg]')!.textContent='本次估价快照 · '+(quote.feed||'')+' · '+nyInput(quote.as_of)+' ET';
   }
   const source=(card.querySelector('[name="price-source"]') as HTMLSelectElement).value;
   if(source!=='MANUAL'){
    const value=source==='B'?layer.b.model_price:layer.a_price;
    if(value!=null){for(const key of ['entry','stop','take_profit'])(card.querySelector(`[name="leg-${key}"]`) as HTMLInputElement).value=String(key==='entry'?value:source==='B'&&layer.b_reference?layer.b_reference[key]:decimal(Number(layer.reference[key])*Number(value)/Number(layer.reference.entry)));}
   }
  }
  eventOwner.dispatchEvent(new window.CustomEvent('workspace-model-estimate',{detail:result,bubbles:true}));
  const research=result.quote_basis==='LAST_KNOWN_RESEARCH_OBSERVATION';
  const quoteAt=research?result.market_evidence?.quotes?.map((q:Row)=>q.as_of).sort()[0]:null;
  syncNet();dirty();feedback((research?'研究参考已更新':'建议已更新')+' · '+nyInput(result.estimated_at)+' ET。'+
   (research?'A 保留最近期权快照'+(quoteAt?'（'+nyInput(quoteAt)+' ET）':'')+'；B 可使用标的 ETH 价格与最近期权 IV 计算模型参考，开仓前须复核实时行情。':'')+
   '人工覆盖已保留；保存后即可开始交易。'+(result.model_source?.reference_provenance?.calibrated_zero_curve===false?' 模型采用 SOFR 平坦研究曲线及当前已公布分红。':''));
  eventOwner.dispatchEvent(new window.CustomEvent('workspace-plan-values-updated',{bubbles:true}));
  return result;
 };
 const estimateCurrentWorkspace=async(automatic=false):Promise<Row>=>{
  const body=estimateBody(automatic),key=JSON.stringify(body);
  if(pending?.key===key&&!pending.controller.signal.aborted)return pending.promise;
  stopEstimate();const controller=new AbortController();
  const button=panel.querySelector<HTMLButtonElement>('#estimate-workspace')!;
  const entry={key,controller,promise:Promise.resolve({}) as Promise<Row>};pending=entry;
  button.disabled=true;button.setAttribute('aria-busy','true');
  entry.promise=calculateWorkspace(body,controller.signal).finally(()=>{
   if(pending!==entry)return;pending=null;
   button.disabled=false;button.removeAttribute('aria-busy');
  });
  return entry.promise;
 };
 panel.querySelector('#estimate-workspace')!.addEventListener('click',()=>void estimateCurrentWorkspace().catch(reportEstimateError),{signal});
 // Opening a dialog is the one-shot pricing boundary. Mounting a route does
 // not fetch prices, and tab visibility never reinitializes an open editor.
 let wasOpen=false;
 const syncDialog=()=>{
  const open=!!settings?.open;if(open===wasOpen)return;wasOpen=open;
  if(!open){stopEstimate();return;}
  initialPricesNeeded=Array.from(panel.querySelectorAll<HTMLElement>('[data-leg]')).some(card=>
   card.querySelector<HTMLSelectElement>('[name="price-source"]')!.value!=='MANUAL'&&
   ['entry','stop','take_profit'].some(key=>!card.querySelector<HTMLInputElement>(`[name="leg-${key}"]`)!.value));
  if(initialPricesNeeded)void estimateCurrentWorkspace(true).catch(reportEstimateError);
 };
 panel.addEventListener('workspace-plan-values-updated',()=>{
  if(initialPricesNeeded&&settings?.open)void estimateCurrentWorkspace(true).catch(reportEstimateError);
 },{signal});
 for(const type of ['input','change'])panel.addEventListener(type,event=>{
  const control=event.target as HTMLInputElement;
  if(control.closest('.algorithm-price-dialog'))return;
  if(control.name||control.id)delete status.dataset.priceAlgorithmAdoption;
  if(!['groups','adverse_buffer','total_fee_bound_cash','risk_policy.max_loss_cash'].includes(control.name)&&!control.name?.startsWith('scenario.')&&control.id!=='pricing-method'&&control.id!=='enable-opinion')return;
  stopEstimate();estimate=null;savedLayersCurrent=false;delete status.dataset.estimateId;delete status.dataset.estimateHash;
  feedback('价格计算输入已修改，请按当前模式更新价格。');
 },{signal});
 const dialogObserver=new MutationObserver(syncDialog);
 if(settings){dialogObserver.observe(settings,{attributes:true,attributeFilter:['open']});settings.addEventListener('close',syncDialog,{signal});}
 signal.addEventListener('abort',()=>dialogObserver.disconnect(),{once:true});
 syncNet(true);updateClock();draw();queueMicrotask(()=>{if(!signal.aborted)syncDialog();});
 return estimateCurrentWorkspace;
}

