import {saveExecutablePlan} from './saved-plan';
import {bindAlgorithmAdvice} from './algorithm-advice';
import {recommendSavedPlan,retainPlanRecommendation,takePlanRecommendation,planRecommendationHtml,type PlanRecommendation} from './plan-recommendation';
import {optionLegIcons,templateLegIcons} from './option-leg-icons';
import {templateHelpDialog,bindTemplateHelp} from './template-help';
import {constraintSummary} from './workspace-constraints';
import {optionLabel} from './contract-labels';
import {scheduleFields,profitGateControls,entryTriggerControls,scenarioControls,exitControls,priceCard,editorValues,bindWorkspaceEditor,nyInput,nyUTC} from './workspace-editor';
import {workspaceSpec,savedPlanInputs,workspaceAccountLabel} from './workspace-model';
import {request,ApiError} from './api';
import {proposalResults,type ProposalSort} from './proposal-results';
import {researchPlan,bindResearchPlan} from './research-plan';
import {panelHead,workspaceSummary,workspaceFooter,workspaceOrigin} from './workspace-frame';
const planCheckReasons:Record<string,string>={QUOTE_STALE:'期权报价已过期，请更新行情后重新检查',QUOTE_MISSING:'缺少期权报价，请等待行情恢复',QUOTE_LEG_SKEW:'各腿报价时间不同步，请等待同步行情',MARKET_SESSION_CLOSED:'当前不在期权交易时段',ACCOUNT_SNAPSHOT_STALE:'资金或持仓快照已过期，请等待账户数据更新',EXECUTION_TARGET_CHANGED:'当前交易连接已变化，请刷新当前执行状态后重试',RISK_BUDGET_EXCEEDED:'计划风险超过预算，请减少组数或调整预算',MODEL_INPUT_MISSING:'缺少所选模型需要的输入，可补齐或改用不依赖此模型的算法',GREEKS_MISSING:'缺少风险敏感度数据，请等待实际数据恢复',PLAN_REVIEW_EXPIRED:'检查结果已过期，请重新检查当前计划'};
const planCheckReason=(code:unknown)=>planCheckReasons[String(code)]||'服务端未通过此项检查（'+String(code)+'）；请保留输入并核对具体服务状态';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
const at=(value:Row,path:string)=>path.split('.').reduce<unknown>((node,key)=>row(node)[key],value);
const optionLabels:Record<string,string>={MANUAL_START:'每日人工开始',DAILY_FIRST_APPROVED:'每日首轮自动',
  IMMEDIATE_WHEN_ELIGIBLE:'满足准入后立即入场',NET_DEBIT_AT_OR_BELOW:'净借记不高于限价',
  NET_CREDIT_AT_OR_ABOVE:'净贷记不低于限价',DENY:'禁止隔夜',REVIEW_DAILY:'每日复核隔夜'};
type Field=[string,string,string,unknown?];
const groups:Record<string,Field[]>={
  '入场与轮次':[['groups','组数（不改变每单位报价）','integer',1],['entry_policy.mode','入场许可','MANUAL_START|DAILY_FIRST_APPROVED','MANUAL_START'],['entry_policy.trigger','入场条件','IMMEDIATE_WHEN_ELIGIBLE|NET_DEBIT_AT_OR_BELOW|NET_CREDIT_AT_OR_ABOVE','IMMEDIATE_WHEN_ELIGIBLE'],['entry_policy.trade_date','交易日（纽约）','date'],['entry_policy.valid_from','允许入场时刻','datetime-local'],['entry_policy.entry_deadline','入场截止','datetime-local'],['entry_policy.daily_round_limit','每日轮数上限','integer',1],['entry_policy.total_round_limit','总轮数上限','integer',1],['entry_policy.max_quote_age_ms','报价最大年龄（毫秒）','integer',3000],['entry_policy.max_leg_skew_ms','逐腿最大时差（毫秒）','integer',1000]],
  '委托与估价':[['order_policy.entry_signed_limit','参考组合净价（正借记、负贷记）','decimal'],['order_policy.max_adverse_slippage','入场允许不利滑点','decimal'],['order_policy.max_attempts','委托尝试上限','integer',3],['order_policy.cancel_timeout_ms','撤单等待（毫秒）','integer',10000],['adverse_buffer','每腿价格缓冲 / USD','decimal'],['total_fee_bound_cash','研究假设总费用（USD）','decimal']],
  '本组合风险限额（账户总限额另行生效）':[['risk_policy.max_loss_cash','单组合预算 / USD（最大损失限额）','decimal'],['risk_policy.max_bp_claim','购买力占用上限（USD）','decimal'],['risk_policy.assignment_cash_bound','交割资金上限（USD）','decimal'],['risk_policy.max_abs_net_delta_shares','净 Delta 股数绝对上限','decimal'],['risk_policy.max_abs_gamma_shares_per_dollar','Gamma 股数/美元绝对上限','decimal'],['risk_policy.max_abs_vega_cash_per_vol_point','Vega USD/波动点绝对上限','decimal'],['risk_policy.max_contracts','最大合约张数','integer'],['risk_policy.account_snapshot_max_age_ms','账户快照最大年龄（毫秒）','integer',3000]],
  '退出与保护':[['exit_policy.initial_stop_value','组合有符号止损值','decimal'],['exit_policy.take_profit_value','组合有符号止盈值（可空）','optional'],['exit_policy.trailing_enabled','启用追踪保护','boolean',false],['exit_policy.trailing_activation_profit','追踪激活收益（可空）','optional'],['exit_policy.trailing_distance','追踪距离（可空）','optional'],['exit_policy.due_at','必须退出时刻','datetime-local'],['exit_policy.overnight','隔夜政策','DENY|REVIEW_DAILY','DENY'],['exit_policy.max_exit_slippage','退出允许不利滑点','decimal']]
};
const localTime=nyInput;
function nyClock(value:unknown){return typeof value==='string' && !isNaN(Date.parse(value))?new Date(value).toLocaleTimeString('en-GB',{timeZone:'America/New_York',hour:'2-digit',minute:'2-digit',hour12:false}):'—';}
export function planActions(item:Row,esc:(value:unknown)=>string){
  const draft=row(savedPlanInputs(item)),plan=row(item.plan),spec=workspaceSpec(item),source={...spec,adverse_buffer:draft.adverse_buffer,total_fee_bound_cash:draft.total_fee_bound_cash};
  const unconfirmed=!plan.spec || !!item.draft && row(draft.spec).plan_version!==plan.version;
  const savedDraft=!!draft.spec;
  const input=(field:Field)=>{const[path,label,type,fallback]=field,value=at(source,path) ?? fallback ?? '',id='pref-'+path.replaceAll('.','-');
    const control=path==='entry_policy.mode'?`<input form="preferences" name="daily-manual" id="${id}" type="checkbox" ${value!=='DAILY_FIRST_APPROVED'?'checked':''}>每日人工开始`:type.includes('|')?`<select form="preferences" name="${path}" id="${id}">${type.split('|').map(option=>`<option value="${option}" ${value===option?'selected':''}>${optionLabels[option] || option}</option>`).join('')}</select>`:type==='boolean'?`<input form="preferences" name="${path}" id="${id}" type="checkbox" ${value===true?'checked':''}>`:`<input form="preferences" name="${path}" id="${id}" type="${type==='integer'||type==='decimal'||type==='optional'?'number':type==='date'||type==='datetime-local'?type:'text'}" ${type==='integer'?'min="0" step="1"':type==='datetime-local'?'step="1"':type==='decimal'||type==='optional'?'step="any"':''} value="${esc(type==='datetime-local'?localTime(value):value)}" ${type==='optional'?'':'required'} ${type==='decimal'||type==='optional'?'inputmode="decimal"':''}>`;
    return `<label for="${id}">${label}${control}</label>`;};
  const economic=rows(row(item.origin).selection ? row(row(item.origin).selection).legs:spec.legs);
  const income=row(row(row(item.origin).selection).premium_income_policy);
  const priceInputs=rows(draft.price_inputs),priceLayers=rows(draft.price_layers);
  const confirmed=row(plan.spec),summary=plan.spec&&!unconfirmed?confirmed:spec;
  const time=(value:unknown)=>typeof value==='string' && !isNaN(Date.parse(value))?new Date(value).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+' ET':value;
  const facts=(values:[string,unknown][])=>`<dl class="plan-facts">${values.map(([label,value])=>`<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl>`;
  const priceTable=`  <div class="table-wrap"><table class="plan-legs"><thead><tr><th>合约 / 比例</th><th>A 报价参考</th><th>B 模型重估</th><th>采用来源 / 手填</th></tr></thead><tbody>${economic.map(leg=>{const contract=row(leg.contract),layer=priceLayers.find(value=>value.leg_id===leg.leg_id),price=layer ?? priceInputs.find(value=>value.leg_id===leg.leg_id),quote=row(layer?.a),reference=Number(leg.ratio)>0?quote.ask:quote.bid;return `<tr><td><b>${esc(optionLabel(contract))}</b><small>${Number(leg.ratio)>0?'+':''}${esc(leg.ratio)} · 乘数 ${esc(contract.multiplier)}<br>${esc(contract.expiry)}</small></td><td>${esc(reference ?? '—')}<small>${quote.as_of?esc(time(quote.as_of)):'尚无已保存报价'}</small></td><td>${esc(row(layer?.b).model_price ?? '—')}<small>${row(layer?.b).model_price == null ? '尚无模型输入' : '模型参考'}</small></td><td><span class="price-source">${price?esc(price.selected_source==='MANUAL'?'手填':price.selected_source==='B'?'B 模型':'A 建议'):'待设定'}</span><span class="saved-price">${esc(price?.selected_source==='MANUAL'?price.manual_price:layer?.effective_reference_price ?? '—')}</span></td></tr>`;}).join('')}</tbody></table></div>
`;
  const priceCards=economic.map((leg,index)=>priceCard(leg,index,draft,spec,esc,row(item.plan_reference_snapshot))).join('');
  const primary=new Set(['entry_policy.trade_date','entry_policy.valid_from','entry_policy.entry_deadline','exit_policy.trailing_activation_profit','groups','entry_policy.trigger','adverse_buffer','order_policy.entry_signed_limit','exit_policy.initial_stop_value','exit_policy.take_profit_value','exit_policy.trailing_enabled','exit_policy.trailing_distance','risk_policy.max_loss_cash']);
  const priceFields=new Set(['order_policy.entry_signed_limit','exit_policy.initial_stop_value','exit_policy.take_profit_value','risk_policy.max_loss_cash']);
  const waiting=!!plan.spec && !unconfirmed;
  const model=row(unconfirmed?draft.model_policy:row(item.plan_reference_snapshot).model_policy),threshold=row(model.threshold),profit=row(model.profit_cap);
  const adoptedKind=unconfirmed ? draft.adopted_variant_id : undefined;
  const algorithmPins=rows(spec.template_pins).filter(pin=>['PRICING','TIMING','EXIT'].includes(String(pin.kind)));
  const planKind=algorithmPins.length?(adoptedKind ?? model.kind ?? (algorithmPins.some(pin=>pin.template_id==='T01')?'T01':spec.plan_profile??'已采用算法')):'UNSELECTED';
  const modelFacts:[string,unknown][]=[['方案',model.kind],['模板版本',row(model.template_pin).version],['固定目标时刻',model.target_at]];
  if(model.kind==='T03')modelFacts.push(['标的阈值',threshold.level],['方向',threshold.direction==='AT_OR_ABOVE'?'达到或高于':'达到或低于'],['触发开始',threshold.valid_from],['触发截止',threshold.valid_until]);
  if(model.kind==='T05')modelFacts.push(['目标价格',Array.isArray(profit.target_prices)?profit.target_prices.join(' / '):'—'],['IV 移位',profit.iv_shift_decimal],['最低净利润（全部组数）',profit.minimum_profit_cash],['往返费用上界（全部组数）',profit.round_trip_fee_bound_cash],['退出价差上界（全部组数）',profit.exit_spread_bound_cash]);
  const modelTerms=model.kind?'<section><h4>冻结的模型入场条款</h4>'+facts(modelFacts)+'</section>':'';
  const references=rows(row(item.plan_reference_snapshot).legs);
  const startActions=`<div class="plan-start-actions">${item.plan && item.status==='READY' && !unconfirmed?'<button class="primary" id="start-plan">开始本次交易</button>'+(row(confirmed.entry_policy).schedule?'':'<button id="daily-plan">批准每日首轮</button>'):''}${item.plan?'<button id="stop-plan">停止计划交易日新开仓</button>':''}</div>`;
  const policy=row(summary.entry_policy),exit=row(summary.exit_policy),occupancy=row(item.round_occupancy);
  const shortDate=(value:unknown)=>typeof value==='string' && /^\d{4}-\d{2}-\d{2}$/.test(value)?value.slice(5):value??'待设置';
  const used=occupancy.used,reserved=occupancy.reserved,dailyUsed=occupancy.daily_used,dailyReserved=occupancy.daily_reserved;
  const quotaKnown=[used,reserved,dailyUsed,dailyReserved].every(value=>Number.isInteger(value) && Number(value)>=0);
  const quota=quotaKnown?esc(used)+' 已用 + '+esc(reserved)+' 预占 / '+esc(policy.total_round_limit??'—'):'待核对 / '+esc(policy.total_round_limit??'—');
  const dailyQuota=quotaKnown?'今日 '+(Number(dailyUsed)+Number(dailyReserved))+' / '+esc(policy.daily_round_limit??'—'):'今日待核对';
  const checks:[string,string][]=[['确认计划',`已冻结 v${plan.version}`],['本次开始许可',item.status==='RUNNING'?'已进入执行流程':'尚未开始'],['交易日与开仓窗口','开始时校验'],['券商能力与期权会话','开始时校验'],['有效同步报价与净限价','开始时校验'],['账户资金与风险限额','开始时校验']];
  const waitingHeader=`<section class="plan-statusbar"><div><div class="plan-status-tags"><span class="badge">${waiting?'已保存计划 v'+esc(plan.version):'价格待确认'}</span><span class="context">${esc(workspaceAccountLabel(item))}</span><span class="badge neutral">${esc(optionLabels[String(policy.mode)] ?? '每日人工开始')}</span></div><h2>${item.status==='RUNNING'?'本次已开始':waiting?'计划已确认 · 等待开始':'今日未开始'}</h2><p>${waiting?'报价变化不改确认价；每次开始由服务端重新检查入场条件。':'先设定有效交易日和启动方式，再确认逐腿价格。保存、确认、开始是不同动作。'}</p></div>${waiting?startActions:'<button type="button" class="primary" data-check-prices>检查并确认价格</button>'+(item.plan?startActions:'')}</section>
    <section class="plan-schedule" aria-label="交易时段与启动设置"><div><label>有效交易日</label><strong>${esc(shortDate(row(policy.schedule).valid_from??policy.trade_date))} — ${esc(shortDate(row(policy.schedule).valid_to??policy.trade_date))}</strong><small>纽约时间 · 计划交易日</small></div><div><label>每天开仓窗口</label><strong title="${esc(time(policy.valid_from))} — ${esc(time(policy.entry_deadline))}">${esc(row(policy.schedule).entry_start??nyClock(policy.valid_from))}–${esc(row(policy.schedule).entry_end??nyClock(policy.entry_deadline))}</strong><small>只约束开仓，不停止退出</small></div><div><label>本组合启动</label><strong>${esc(optionLabels[String(policy.mode)] ?? '每日人工开始')}</strong><small>每次仅一轮 · 不连续开仓</small></div><div><label>轮次额度</label><strong title="${esc(occupancy.as_of?'读取于 '+time(occupancy.as_of):'占用尚未读取')}">${quota}</strong><small>${dailyQuota} · 隔夜 ${exit.overnight==='DENY'?'禁止':exit.overnight==='REVIEW_DAILY'?'每日复核':'待设置'}</small></div><button id="workspace-settings" type="button" ${item.status==='RUNNING'?'disabled':''}>交易设置 ⚙</button></section>`;
  const entryPanel=`<section id="workspace-entry" class="card plan-entry-panel workspace-pane">${panelHead('workspace-entry','入场监控与订单')}<div class="workspace-pane-body pad"><div class="entry-check-heading"><h3>入场许可与订单检查</h3><span class="badge neutral">${esc(optionLabels[String(policy.mode)] ?? '每日人工开始')}</span></div><p class="section-note">确认时的预检不代表当前行情、账户或风险已经通过。</p><div class="entry-checks">${checks.map(([label,value],index)=>`<div><span class="${index===0?'check-done':''}" aria-hidden="true">${index===0?'✓':'○'}</span><span>${label}</span><b>${esc(value)}</b></div>`).join('')}</div><p class="section-note entry-footnote">开始操作获受理后仍须等待实际委托和成交；停止新开仓不停止已有持仓保护。</p></div></section>`;
  return `<section id="plan-actions" class="${waiting?'confirmed-workspace':spec.legs?'analysis-workspace':''}">${waiting?`<section class="workspace-stage-notice"><div><small>阶段二 / 价格已确认</small><strong>${item.status==='RUNNING'?'本次已开始，等待执行结果':'价格已冻结，等待开始'}</strong><p>检查版本和交易设置；开始操作仅授权本次一轮。</p></div><div class="stage-tools"><a href="#workspace-entry">定位入场监控 ↓</a><button type="button" data-open-guide>操作前 / 中 / 后 ↗</button><button type="button" data-stage-collapse aria-label="收起阶段说明" aria-expanded="true">−</button></div></section>`+workspaceSummary(item,esc)+waitingHeader+'<div class="workspace-toolbar"><small>确认计划 · 等待条件 · 当前检查在开始时进行</small><div><button id="workspace-layout" type="button" aria-pressed="false">调整布局</button><button id="workspace-reset" type="button">恢复布局</button><button id="workspace-fullscreen" type="button" aria-pressed="false">工作区全屏 ⛶</button></div></div>':spec.legs?`<section class="workspace-stage-notice"><div><small>阶段二 / 估价未保存设置</small><strong>逐腿核对价格来源，再确认整组计划</strong><p>没有用户观点就不显示预测路径；A 为所选定价方法建议，B 为模型重估参考。</p></div><div class="stage-tools"><a href="#workspace-plan">定位逐腿价格</a><button type="button" data-open-guide>操作前 / 中 / 后 ↗</button><button type="button" data-stage-collapse aria-label="收起阶段说明" aria-expanded="true">−</button></div></section>${workspaceSummary(item,esc)}${waitingHeader}<div class="workspace-toolbar"><small>准备与估价 · 行情更新不改变已保存价格</small><div><button id="workspace-layout" type="button" aria-pressed="false">调整布局</button><button id="workspace-reset" type="button">恢复布局</button><button id="workspace-fullscreen" type="button" aria-pressed="false">工作区全屏 ⛶</button></div></div>`:''}<div class="workspace-grid">${waiting?entryPanel:''}<${waiting?'details':'section'} ${waiting?'':'id="workspace-analysis"'} class="card pad plan-editor ${waiting?'':'workspace-pane'}">${waiting?'':panelHead('workspace-analysis','估价与可选观点')+ '<div class="workspace-pane-body">'}${waiting?'<summary>原估价与交易参数 · 查看或编辑下一版</summary>':''}${waiting?`<div class="card-title"><h3>固定腿与逐腿 A / B / 手填来源</h3><span class="badge">${economic.length} 腿</span></div>${priceTable}`:`<section class="workspace-variant"><div><b>交易方案 · ${esc(planKind)} · ${planKind!=='UNSELECTED'?'已选算法':'未选择算法'}${optionLegIcons(spec.legs)}</b><p>同一组合比较入场逻辑、价格和风险；选择不等于确认或开始。</p></div><div><button type="button" class="primary" id="generate-plan" ${savedDraft?'':'disabled'}>生成并比较方案</button><button type="button" id="custom-plan">编辑交易参数</button></div></section><div class="valuation-heading"><div><h3>估价设置 · 价格来源与用户判断分开</h3><p class="section-note">结构模板只定义合约关系，不自动提供预期路径。用户判断：<span data-opinion-source>${row(spec.valuation_scenario).opinion_enabled?'用户输入':'未添加'}</span>。</p></div><span class="badge">估价未保存设置</span></div>`}
  ${modelTerms}
  ${waiting?`<div class="editor-toolbar"><button id="edit-plan" ${item.status==='RUNNING'?'disabled':''}>${plan.spec?'编辑下一版交易计划':'交易设置 ⚙'}</button><span class="section-note">修改参数后需重新保存、预检和确认。</span></div>`:''}
  <form id="preferences" ${waiting?'hidden':''}><label>退出算法（可盘前确定）<select form="preferences" name="exit_profile" required><option value="" disabled ${!['T07','T09'].includes(String(spec.plan_profile))?'selected':''}>请选择退出算法；其他算法请采用生成方案</option><option value="T09" ${spec.plan_profile==='T09'?'selected':''}>T09 · 条件失效或时间退出</option><option value="T07" ${spec.plan_profile==='T07'?'selected':''}>T07 · 固定距离追踪保护</option></select></label><input type="hidden" name="algorithm_recommendation_id" value=""><label>选择此算法的考虑（可选）<textarea name="algorithm_selection_reason" maxlength="2000" placeholder="例如：允许限价等待，且希望在收盘前按明确截止退出。"></textarea></label><section data-exit-algorithm><button type="button" data-ai-algorithm>AI 推荐退出算法</button><div data-algorithm-advice></div></section><p class="section-note">T07 需明确追踪距离和激活利润；定价参考和实时入场检查仍独立。其他定价／模型算法通过生成方案选择，不会由此补贴算法标签。</p>${income.collateral_mode?`<label><input form="preferences" type="checkbox" name="apply_premium_income">采用来源收入策略退出：${esc(Number(income.take_profit_fraction)*100)}% 毛权利金止盈，亏损 ${esc(income.stop_loss_credit_multiple)} 倍权利金止损，剩余 ${esc(income.exit_dte)} 天前退出</label><p class="section-note">保存后按本次净限价计算固定退出值，并使用每日复核隔夜政策；每次隔夜仍须单独批准。费用计入实际净收益。止损不保证成交。</p>`:''}${waiting?'':`<div class="form-grid valuation-controls"><label>原有定价方法 / 建议 A<select id="pricing-method"><option value="quote">当前期权报价 + 缓冲</option><option value="current">报价时点模型值 + 缓冲</option><option value="trigger">用户入场条件估值</option><option value="target">用户目标利润反推</option></select></label>${input(groups['委托与估价'].find(field=>field[0]==='adverse_buffer')!)}${entryTriggerControls(spec,esc)}${profitGateControls(spec,esc)}${input(groups['入场与轮次'][0])}<span data-primary-entry-host></span><label>监控有效期 / 分钟<input id="monitor-minutes" type="number" min="1" value="${row(policy.schedule).monitor_minutes??60}"></label></div>`}<dialog id="trade-settings" class="trade-settings-dialog"><header><h2>交易设置</h2><button type="button" data-close-settings aria-label="关闭交易设置">×</button></header><p class="section-note">有效交易日、开仓窗口和启动方式仅作用于本组合。所有日期和时间均使用纽约时区。</p>${scheduleFields(spec,esc)}${Object.entries(groups).map(([label,fields])=>`<fieldset><legend>${label}</legend><div class="form-grid">${fields.filter(field=>!primary.has(field[0])).map(input).join('')}</div></fieldset>`).join('')}<footer><button type="button" data-close-settings>返回估价</button><button class="primary">保存交易参数</button></footer></dialog>
  ${waiting?`<label>原有定价方法 / 建议 A<select id="pricing-method"><option value="quote">当前期权报价 + 缓冲</option><option value="current">报价时点模型值 + 缓冲</option><option value="trigger">用户入场条件估值</option><option value="target">用户目标利润反推</option></select></label>${entryTriggerControls(spec,esc)}${profitGateControls(spec,esc)}<span data-primary-entry-host></span><div class="form-grid">${['adverse_buffer','groups',...priceFields].map(path=>input(Object.values(groups).flat().find(field=>field[0]===path)!)).join('')}<label>监控有效期 / 分钟<input id="monitor-minutes" type="number" min="1" value="${row(policy.schedule).monitor_minutes??60}"></label></div><fieldset><legend>逐腿参考价</legend>${priceCards}</fieldset><button class="primary">保存交易参数</button>`:''}</form>
${scenarioControls(spec,esc)}${exitControls(spec,esc)}<details class="advanced-model-research"><summary>模型模板与输入证据</summary>${researchPlan(item,esc)}</details>${waiting?'':'<button class="primary" form="preferences">保存交易参数</button>'}
  ${unconfirmed?`<button type="button" id="show-installed-templates">选择已安装模板</button><div id="draft-template-list"></div>${templateHelpDialog()}`:''}<dialog id="proposal-dialog" class="proposal-dialog" aria-labelledby="proposal-title"><header><h2 id="proposal-title">同一组合 · 交易方案比较${optionLegIcons(spec.legs)}</h2><button type="button" data-close-proposal aria-label="关闭方案比较">×</button></header><div id="proposal-results"></div><footer><button type="button" data-close-proposal>返回，不采用</button><button type="button" id="regenerate-proposal">重新生成当前快照</button></footer></dialog>
${waiting?'':'</div>'}</${waiting?'details':'section'}>
  <aside id="workspace-plan" class="card pad plan-summary workspace-pane">${panelHead('workspace-plan',waiting?'已保存计划 · 只读':'逐合约价格计划',optionLegIcons(waiting?confirmed.legs:spec.legs))}<div class="workspace-pane-body">${waiting?'':`<button type="button" class="primary full" data-check-prices>检查并确认计划价格 →</button><section class="price-plan-card"><div class="price-plan-heading"><h3>逐合约价格计划</h3><span class="badge">${economic.length} 个合约</span></div>${priceCards}<p class="section-note">逐腿价格是组合分配参考；执行仍按组合净限价，不能承诺每腿分别按参考价成交。</p></section><section class="workspace-constraints card pad"><h3>组合约束与退出</h3>${constraintSummary(esc)}<div class="constraint-inputs" hidden>${Object.values(groups).flat().filter(field=>priceFields.has(field[0])&&field[0]!=='risk_policy.max_loss_cash').map(input).join('')}</div>${input(groups['本组合风险限额（账户总限额另行生效）'][0])}<p class="section-note">止损是退出触发，不保证成交价。跟随模式默认不追着移动 TP，是否保留由用户选择。</p></section>`}${waiting && row(item.plan_reference_snapshot).confirmation_basis==='CONDITIONAL_PLAN_PREPARATION'?'<p class="section-note" role="status">盘前条件式确认：已冻结计划参数；可执行行情、Greeks、入场条件、资金及保护检查待启动时重新核验。尚未授权下单。</p>':''}${waiting?`<div class="frozen-plan-tags"><span class="badge">确认版本 v${esc(plan.version)}</span>${rows(confirmed.template_pins).map(pin=>`<span class="badge neutral">${esc(pin.kind)} v${esc(pin.version)}${optionLegIcons(confirmed.legs,{compact:true})}</span>`).join('')}</div>`:''}
    ${waiting?`<div class="table-wrap"><table class="frozen-plan-legs"><thead><tr><th>合约 / 比例</th><th>入场参考</th><th>初始 SL</th><th>TP</th></tr></thead><tbody>${rows(confirmed.legs).map(leg=>{const contract=row(leg.contract),reference=references.find(value=>value.leg_id===leg.leg_id);return `<tr><td><b>${Number(leg.ratio)>0?'+':''}${esc(leg.ratio)} ${esc(optionLabel(contract))}</b><small>${esc(contract.expiry)}</small></td><td class="entry-reference" title="${esc(reference?.quote_as_of?time(reference.quote_as_of):'确认时保存的参考')}">${esc(reference?.entry_reference_price)}${reference?.entry_reference_price!=null?`<small>${reference.selected_source==='MANUAL'?'手填':reference.selected_source==='B'?'模型 B':'建议 A'}</small>`:''}</td><td>${esc(rows(row(confirmed.exit_policy).rule && row(row(confirmed.exit_policy).rule).leg_prices).find(v=>v.leg_id===leg.leg_id)?.stop??'—')}</td><td>${esc(rows(row(row(confirmed.exit_policy).rule).leg_prices).find(v=>v.leg_id===leg.leg_id)?.take_profit??'—')}</td></tr>`;}).join('')}</tbody></table></div><p class="section-note">${references.some(value=>value.entry_reference_price!=null)?'逐腿入场为冻结参考，不保证分别成交；退出按本版确认的规则执行，触发后整组退出。':'本版未保存逐腿参考价；按下方组合净限价与 SL / TP 执行。'}</p>`:''}
    ${waiting?facts([['组合入场净限价 / 每组',at(summary,'order_policy.entry_signed_limit')],['初始组合 SL',at(summary,'exit_policy.initial_stop_value')],['组合 TP',at(summary,'exit_policy.take_profit_value')]]):''}
    ${waiting?`<p class="frozen-plan-context">${esc(summary.groups)} 组 · 净价以 USD / 单位计；负净价表示收入。</p>`:''}


    <details class="technical-details"><summary>来源、合约身份与计划信息</summary>${facts([['组合 ID',item.basket_id],['资源版本',item.resource_version],['计划 hash',plan.content_hash],['确认人',at(confirmed,'confirmation.confirmed_by')]])}<ul>${economic.map(leg=>`<li>${esc(row(leg.contract).contract_id)}</li>`).join('')}</ul></details>
  </div></aside></div>${spec.legs?workspaceFooter(item,esc):''}<dialog id="price-review-dialog" class="proposal-dialog"><header><h2>检查并确认计划价格</h2><button type="button" data-close-review aria-label="关闭设置价格">×</button></header><p class="section-note">确认后冻结本版价格，开始交易需要单独操作。</p><button type="button" class="primary" id="preview-plan" ${savedDraft?'':'disabled'}>预检当前未保存设置</button><div id="plan-review"></div></dialog>${workspaceOrigin(item,esc)}<div id="plan-result" role="status"></div></section>`;
}
function preferences(form:HTMLFormElement,item:Row){const data=new FormData(form),output:Row={expected_version:item.resource_version,exit_profile:String(data.get('exit_profile')||'')||null,algorithm_recommendation_id:String(data.get('algorithm_recommendation_id')||'')||null,algorithm_selection_reason:String(data.get('algorithm_selection_reason')||'')||null,...(data.has("apply_premium_income")?{apply_premium_income:true}:{})};
  for(const fields of Object.values(groups))for(const[path,,type]of fields){const raw=data.get(path),value=type==='boolean'?data.has(path):type==='integer'?Number(raw):type==='datetime-local'?raw?nyUTC(String(raw)):null:type==='optional' && !raw?null:String(raw ?? '');const parts=path.split('.');if(parts.length===1)output[path]=value;else{output[parts[0]]??={};row(output[parts[0]])[parts[1]]=value;}}
  Object.assign(row(output.order_policy),{order_type:'LMT',time_in_force:'DAY',replace_policy:'CANCEL_RECONCILE_THEN_NEW_REMAINING',normal_leg_fallback:false});
  Object.assign(row(output.risk_policy),{allow_naked_short:false});Object.assign(row(output.exit_policy),{emergency_policy:'CANCEL_RECONCILE_LIMITED_REDUCE'});
  output.price_inputs=Array.from((form.closest('#plan-actions') || form).querySelectorAll<HTMLElement>('[data-leg]')).map(element=>{const source=element.querySelector<HTMLSelectElement>('[name="price-source"]')!.value;return {leg_id:element.dataset.leg,selected_source:source,manual_price:source==='MANUAL'?element.querySelector<HTMLInputElement>('[name="manual-price"]')!.value:null,override_reason:source==='MANUAL'?element.querySelector<HTMLInputElement>('[name="override-reason"]')!.value:null};});return editorValues(form.closest('#plan-actions')!,item,output);
}
export function bindPlanActions(item:Row,signal:AbortSignal,esc:(value:unknown)=>string,refresh:()=>Promise<void>,onError:(error:unknown)=>void,onDirty:()=>void,navigate:(path:string)=>void){
  const path='/baskets/'+encodeURIComponent(String(item.basket_id));let busy=false,preferencesDirty=false,review:Row|null=null,saveAndReview=false;
  let lockedControls:ReadonlyArray<readonly [HTMLInputElement|HTMLButtonElement|HTMLSelectElement|HTMLTextAreaElement,boolean]>=[];
  const panel=document.querySelector<HTMLElement>('#detail')!,active=()=>!signal.aborted && !panel.hidden && panel.dataset.object===item.basket_id && panel.isConnected;
  const result=(message:string)=>{if(active())document.querySelector('#plan-result')!.textContent=message;};
  const run=async(action:()=>Promise<void>)=>{if(busy)return;busy=true;const buttons=Array.from(panel.querySelectorAll<HTMLInputElement|HTMLButtonElement|HTMLSelectElement|HTMLTextAreaElement>('#plan-actions button,#plan-actions input,#plan-actions select,#plan-actions textarea')).map(button=>[button,button.disabled] as const);buttons.forEach(([button])=>button.disabled=true);
    lockedControls=buttons;
    try{await action();}catch(error){if(active()){onError(error);const status=panel.querySelector('#trade-settings [data-plan-save-status]');if(status)status.textContent=error instanceof Error?error.message:'操作未完成，已保留输入';const inline=panel.querySelector('#price-review-inline #plan-review');if(inline)inline.textContent=error instanceof Error?error.message:'检查未完成，请重试；已保留计划';}}finally{busy=false;if(active())buttons.forEach(([button,disabled])=>button.disabled=disabled || button.hasAttribute('data-start-uncertain') || preferencesDirty && ['generate-plan','generate-research','preview-plan','start-plan','daily-plan'].includes(button.id));lockedControls=[];}};
  // FormData omits disabled inputs. During the multi-step recommendation only,
  // read the original enabled controls synchronously, then restore the lock.
  const readLockedForm=<T>(read:()=>T)=>{const controls=lockedControls.filter(([,disabled])=>!disabled).map(([control])=>control);controls.forEach(control=>control.disabled=false);try{return read();}finally{controls.forEach(control=>control.disabled=true);}};
  const after=async(message:string)=>{if(active()){await refresh();result(message);}};
  panel.addEventListener('workspace-refresh-state',()=>void run(async()=>{
    if(preferencesDirty){
      const latest=await request<Row>(path,signal);if(!active())return;
      result('当前状态：'+String(latest.status??'待核对')+'；未保存输入已保留，保存后将载入最新可用操作。');
      return;
    }
    await refresh();
  }),{signal});
  bindTemplateHelp(panel,signal,esc);
  const savedModel=row(row(item.draft).model_policy);
  let selectedModelPin:Row|null=savedModel.template_pin?row(savedModel.template_pin):null,selectedModelKind=typeof savedModel.kind==='string'?savedModel.kind:undefined,latestProposal:Row|null=null,proposalSort:ProposalSort={key:"entry",direction:"asc"};
  const loadTemplates=async(cursor?:string)=>{
    const page=await request<Row>('/templates/installed'+(cursor?'?cursor='+encodeURIComponent(cursor):''),signal);if(!active())return;
    const choices=rows(page.items);
    document.querySelector('#draft-template-list')!.innerHTML=choices.length?`<p class="section-note">本地发布规则通过“生成并比较方案”采用；签名模板可应用默认参数到当前未保存设置。所有方案仍需估价、预检和确认。</p>${choices.map((value,index)=>`<div class="variant"><b>${esc(value.name)} · v${esc(value.version)} · ${esc(value.kind)}</b>${templateLegIcons(value)}<button type="button" data-template-help="${esc(value.template_id)}" data-version="${esc(value.version)}" aria-label="${esc(value.name)}介绍">介绍 ?</button>${value.source==='LOCAL_RELEASE'?'<span class="section-note">通过生成方案比较采用</span>':`<button type="button" data-apply-installed="${index}" ${value.execution_available===false && !value.model_kind?'disabled':''}>${value.model_kind?'选择 '+esc(value.model_kind)+' 模型模板':value.execution_available===false?'仅供研究':'应用到未保存设置'}</button>`}</div>`).join('')}`:'<p class="section-note">暂无已安装模板。可在“本地已安装模型”中核对或安装。</p>';
    if(page.next_cursor){const more=document.createElement('button');more.type='button';more.textContent='下一页模板';more.addEventListener('click',()=>void run(()=>loadTemplates(String(page.next_cursor))),{signal});document.querySelector('#draft-template-list')!.append(more);}
    document.querySelectorAll<HTMLButtonElement>('[data-apply-installed]').forEach(button=>button.addEventListener('click',()=>void run(async()=>{
      const value=choices[Number(button.dataset.applyInstalled)],pin={template_id:value.template_id,version:value.version,kind:value.kind,content_hash:value.content_hash};
      if(value.model_kind==='T03' || value.model_kind==='T05'){
        selectedModelPin=pin;selectedModelKind=String(value.model_kind);
        result('已选择 '+selectedModelKind+' 模型模板。请计算并采用对应方案，服务端将独立预检。');
        if(latestProposal)showProposal(latestProposal);return;
      }
      await request(path+'/templates/apply',signal,{expected_version:item.resource_version,pin,parameters:{}});
      await after('模板已应用到未保存设置。请重新生成方案并保存。');
    }),{signal}));
  };
  document.querySelector('#show-installed-templates')?.addEventListener('click',()=>void run(()=>loadTemplates()),{signal});
  const settings=document.querySelector<HTMLDialogElement>('#trade-settings')!;
  const openSettings=()=>{
    const editor=document.querySelector<HTMLElement>('.plan-editor')!;
    if(editor.tagName==='DETAILS')(editor as HTMLDetailsElement).open=true;
    document.querySelector<HTMLElement>('#preferences')!.hidden=false;
    if(!settings.open)settings.showModal();
  };
  for(const id of ['workspace-settings','edit-plan'])document.querySelector('#'+id)?.addEventListener('click',openSettings,{signal});
  settings.querySelectorAll('[data-close-settings]').forEach(button=>button.addEventListener('click',()=>settings.close(),{signal}));
  const saveStatus=(message:string)=>{const status=settings.querySelector('[data-plan-save-status]');if(status){status.setAttribute('role','status');status.textContent=message;}};
  // Most controls were relocated outside the form but retain form="preferences".
  // Capture at their shared dialog ancestor so native validation is never silent.
  settings.addEventListener('invalid',event=>{
    const control=event.target as HTMLInputElement;
    if(control.form?.id!=='preferences')return;
    openSettings();
    let node:HTMLElement|null=control;
    while(node&&node!==settings){node.hidden=false;if(node instanceof HTMLDetailsElement)node.open=true;node=node.parentElement;}
    const label=control.labels?.[0]?.firstChild?.textContent?.trim()||control.getAttribute('aria-label')||control.name;
    saveStatus('未保存：请检查「'+label+'」：'+control.validationMessage+'；已保留全部输入。');
  },{capture:true,signal});
  document.querySelector('#custom-plan')?.addEventListener('click',()=>{
    panel.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-edit-plan'));const input=document.querySelector<HTMLInputElement>('#pref-order_policy-entry_signed_limit');input?.focus();
  },{signal});
  panel.querySelectorAll<HTMLSelectElement>('[name="price-source"]').forEach(select=>select.addEventListener('change',()=>{
    select.closest('[data-leg]')?.querySelectorAll<HTMLElement>('[data-manual-field]').forEach(field=>field.hidden=select.value!=='MANUAL');
  },{signal}));
  const priceReview=document.querySelector<HTMLElement>('#price-review-inline')||document.querySelector<HTMLDialogElement>('#price-review-dialog')!;
  const showReview=()=>{if(priceReview instanceof HTMLDialogElement){if(!priceReview.open)priceReview.showModal();}else{panel.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-edit-plan'));priceReview.hidden=false;priceReview.scrollIntoView?.({block:'nearest'});}};
  panel.querySelectorAll('[data-check-prices]').forEach(button=>button.addEventListener('click',()=>{
    if(item.status==='RUNNING'){result('当前轮次仍在运行。可以保存后续轮次未保存设置，本轮结束后再保存。');panel.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-edit-plan'));return;}
    if(!row(item.draft).spec || preferencesDirty){result('请在弹窗完成修改并保存。');panel.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-edit-plan'));return;}
    showReview();
  },{signal}));
  priceReview.querySelector('[data-close-review]')?.addEventListener('click',()=>{if(!busy&&priceReview instanceof HTMLDialogElement)priceReview.close();},{signal});
  for(const modal of [settings,priceReview])modal.addEventListener('cancel',event=>{if(busy)event.preventDefault();},{signal});
  const dirtyPreferences=()=>{const advice=document.querySelector<HTMLInputElement>('[name=algorithm_recommendation_id]');if(advice)advice.value='';preferencesDirty=true;review=null;document.querySelector('#plan-review')!.innerHTML='';document.querySelector('#proposal-results')!.innerHTML='';for(const id of ['generate-plan','generate-research','preview-plan','start-plan','daily-plan']){const button=document.querySelector<HTMLButtonElement>('#'+id);if(button)button.disabled=true;}onDirty();};
  const estimateCurrentWorkspace=bindWorkspaceEditor(panel,item,signal,run,dirtyPreferences,onError);
  const adviceRoot=document.querySelector('[data-exit-algorithm]');if(adviceRoot)bindAlgorithmAdvice(adviceRoot,path,null,signal,esc,advice=>{const select=document.querySelector<HTMLSelectElement>('[name=exit_profile]')!;select.value=String(advice.candidate_id);dirtyPreferences();document.querySelector<HTMLInputElement>('[name=algorithm_recommendation_id]')!.value=String(advice.recommendation_id);result('已选择 AI 推荐算法，请核对参数并保存。');});
  document.querySelector('#preferences')?.addEventListener('input',dirtyPreferences,{signal});
  document.querySelectorAll('[form="preferences"]').forEach(control=>control.addEventListener('input',dirtyPreferences,{signal}));
  panel.querySelector('[data-save-review]')?.addEventListener('click',()=>{const form=panel.querySelector<HTMLFormElement>('#preferences')!;saveAndReview=true;if(form.reportValidity())form.requestSubmit();else {saveAndReview=false;const status=settings.querySelector('[data-plan-save-status]');if(status)status.textContent='请补齐已标出的项目；已保留本页价格和全部输入。';}},{signal});
  document.querySelector('#preferences')?.addEventListener('submit',event=>{event.preventDefault();if(busy)return;let values:Row;try{values=preferences(event.target as HTMLFormElement,item);}catch(error){saveStatus(error instanceof Error?error.message:'无法读取计划，已保留输入');onError(error);return;}void run(async()=>{saveStatus('正在保存设置，请等待结果；尚未确认本轮价格已生效。');const message=await saveExecutablePlan(path,signal,values,item);if(!active())return;await refresh();const output=panel.querySelector('#plan-result');if(output)output.textContent=message;});},{signal});
  const dialog=document.querySelector<HTMLDialogElement>('#proposal-dialog')!;
  dialog.querySelectorAll('[data-close-proposal]').forEach(button=>button.addEventListener('click',()=>{if(!busy)dialog.close();},{signal}));
  dialog.addEventListener('cancel',event=>{if(busy)event.preventDefault();},{signal});
  dialog.querySelector('#regenerate-proposal')?.addEventListener('click',()=>document.querySelector<HTMLButtonElement>('#generate-plan')?.click(),{signal});
  const showProposal=(proposal:Row)=>{
    latestProposal=proposal;
    dialog.querySelector('#proposal-title')!.textContent='同一组合 · 交易方案比较';
    document.querySelector('#proposal-results')!.innerHTML=proposalResults(proposal,esc,selectedModelKind,proposalSort,workspaceSpec(item).legs);
    bindAlgorithmAdvice(dialog,path,proposal.proposal_id,signal,esc,advice=>{const button=Array.from(dialog.querySelectorAll<HTMLButtonElement>('[data-adopt]')).find(b=>b.dataset.adopt===advice.candidate_id);if(button){button.dataset.recommendationId=String(advice.recommendation_id);button.click();}});
    if(!dialog.open)dialog.showModal();
    dialog.querySelectorAll<HTMLButtonElement>("[data-proposal-sort]").forEach(button=>button.addEventListener("click",()=>{const key=button.dataset.proposalSort as ProposalSort["key"];proposalSort={key,direction:proposalSort.key===key && proposalSort.direction==="asc"?"desc":"asc"};showProposal(proposal);},{signal}));
    document.querySelectorAll<HTMLButtonElement>('[data-adopt]').forEach(button=>button.addEventListener('click',()=>void run(async()=>{
      const kind=button.dataset.adopt,model=kind==='T03' || kind==='T04' || kind==='T05' || kind==='T06',modelKind=kind==='T04'?'T03':kind;
      const releasePin=rows(proposal.variants).find(v=>v.variant_id===kind)?.model_template_pin;
      if(model && !releasePin && (!selectedModelPin || selectedModelKind!==modelKind))throw new Error('请先选择对应的已安装模型模板。');
      await request(path+'/proposals/'+encodeURIComponent(String(proposal.proposal_id))+'/adopt',signal,
        {expected_version:item.resource_version,proposal_hash:proposal.proposal_hash,variant_id:kind,algorithm_selection_reason:(document.querySelector<HTMLTextAreaElement>('[name=algorithm_selection_reason]')?.value||null),...(button.dataset.recommendationId?{algorithm_recommendation_id:button.dataset.recommendationId}:{}),...(model?{model_template_pin:releasePin || selectedModelPin}:{})});
      await after('已采用方案。预检会重新核对行情、账户、截止和风险。');
    }),{signal}));
  };
  const showWholeRecommendation=(recommendation:PlanRecommendation)=>{
    const stale=recommendation.resourceVersion!==undefined && recommendation.resourceVersion!==item.resource_version;
    if(stale){recommendation.error='计划版本已改变，请基于当前未保存设置重新推荐。';delete recommendation.advice;}
    dialog.querySelector('#proposal-title')!.textContent='整套计划推荐 · 核对后采用';
    dialog.querySelector('#proposal-results')!.innerHTML=planRecommendationHtml(recommendation,esc);
    dialog.querySelector('[data-compare-recommendation]')?.addEventListener('click',()=>{if(recommendation.proposal)showProposal(recommendation.proposal);},{signal});
    dialog.querySelector('[data-use-plan-recommendation]')?.addEventListener('click',()=>void run(async()=>{
      if(stale || !recommendation.advice || !recommendation.proposal)throw new Error('请重新生成当前版本的整套建议。');
      const advice=recommendation.advice,proposal=recommendation.proposal,variant=rows(proposal.variants).find(value=>value.variant_id===advice.candidate_id)!;
      const model=variant.requires_model===true,modelPin=variant.model_template_pin||selectedModelPin;
      if(model&&!modelPin)throw new Error('该候选缺少对应的已安装模型模板，请补齐后重新推荐。');
      await request(path+'/proposals/'+encodeURIComponent(String(proposal.proposal_id))+'/adopt',signal,{expected_version:item.resource_version,proposal_hash:proposal.proposal_hash,variant_id:advice.candidate_id,algorithm_recommendation_id:advice.recommendation_id,...(model?{model_template_pin:modelPin}:{})});
      if(!active())return;await refresh();
      if(panel.dataset.object!==item.basket_id)return;
      panel.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-edit-plan'));
      const output=panel.querySelector('#plan-result');if(output)output.textContent='整套建议已采用到未保存设置。请核对最终价格，再保存；尚未开始交易。';
    }),{signal});
    panel.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-recommendation-ready',{detail:recommendation}));
    if(!dialog.open)dialog.showModal();
  };
  panel.querySelector('#plan-actions')?.addEventListener('workspace-recommend-plan',()=>void run(async()=>{
    const recommendation:PlanRecommendation={basketId:String(item.basket_id)};let saveAttempted=false;
    const progress=(message:string)=>{result(message);panel.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-recommendation-progress',{detail:{message}}));};
    try{
      if(!estimateCurrentWorkspace)throw new Error('当前页面缺少完整价格编辑器，请刷新后重试。');
      progress('正在读取真实报价并计算所有腿的开仓、SL / TP；保留人工覆盖…');
      const estimate=await estimateCurrentWorkspace();recommendation.estimatedAt=estimate.estimated_at;
      const form=panel.querySelector<HTMLFormElement>('#preferences')!;
      const values=readLockedForm(()=>{if(!form.reportValidity())throw new Error('请补齐标出的必填项目，再推荐整套计划。');return preferences(form,item);});
      progress('正在保存当前完整未保存设置；随后推荐整套计划…');saveAttempted=true;
      await request(path+'/preferences',signal,values);recommendation.draftSaved=true;
      await recommendSavedPlan(path,signal,recommendation,progress);
    }catch(error){
      if(signal.aborted)return;
      if(!saveAttempted){progress((error instanceof Error?error.message:'整套推荐未完成。')+' 未保存或采用计划，也未请求 AI 推荐。');throw error;}
      recommendation.error=error instanceof Error?error.message:'整套推荐未完成，请重试。';
    }
    if(!active())return;
    retainPlanRecommendation(recommendation);await refresh();
  }),{signal});
  bindResearchPlan(item,signal,esc,run,active,()=>!!row(item.draft).spec && !preferencesDirty,showProposal,onError);
  document.querySelector('#generate-plan')?.addEventListener('click',()=>void run(async()=>{
    const draft=row(item.draft),spec=row(draft.spec),job=await request<Row>(path+'/proposals',signal,{expected_version:item.resource_version,groups:spec.groups,template_pins:spec.template_pins || [],target_at:null},true);
    const proposal=await request<Row>('/proposals/'+encodeURIComponent(String(job.resource_id)),signal);if(active())showProposal(proposal);
  }));
  document.querySelector('#preview-plan')?.addEventListener('click',()=>void run(async()=>{
    showReview();document.querySelector('#plan-review')!.textContent='正在检查当前计划，检查通过后可在此确认…';review=await request<Row>(path+'/plans/preview',signal,{expected_version:item.resource_version,spec:row(item.draft).spec,...(row(item.draft).model_policy?{model_policy:row(item.draft).model_policy}:{})},true);if(!active())return;
    const decision=row(review.decision),metrics=row(row(decision.evidence).metrics),evidence={...row(decision.evidence),expires_at:review.confirm_until ?? row(decision.evidence).expires_at};
    document.querySelector('#plan-review')!.innerHTML=`<h3>服务端预检结果</h3><p>${decision.allowed?'可确认':'暂不可确认'} · ${esc(Array.isArray(decision.reasons)?decision.reasons.map(planCheckReason).join('；'):'')}</p><dl>${[['入场现金流',metrics.entry_cashflow],['含费用最大损失',metrics.max_loss_cash],['所需现金',metrics.required_cash],['所需购买力',metrics.required_buying_power],['总费用上界',metrics.total_fee_bound_cash],['有效期',evidence.expires_at]].map(([label,value])=>`<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl>${decision.allowed?'<button class="primary" id="confirm-plan">确认此交易计划</button>':''}`;
    document.querySelector('#confirm-plan')?.addEventListener('click',()=>void run(async()=>{if(!review)throw new Error('参数已改变，请重新预检。');await request(path+'/plans/confirm',signal,{expected_version:item.resource_version,review_id:review.review_id,review_hash:review.review_hash});await after(row(row(item.draft).spec).entry_policy && row(row(row(item.draft).spec).entry_policy).mode==='DAILY_FIRST_APPROVED'?'计划已确认。开窗前确认的有效交易日将自动启动首轮；当天已开窗则顺延，后续轮次需人工开始。':'计划已确认。每天需点击开始本次交易，系统才会检查入场条件。');}));
  }));
  for(const[action,endpoint]of [['start-plan','/start'],['daily-plan','/grants/daily-first']])document.querySelector('#'+action)?.addEventListener('click',()=>void run(async()=>{
    const start=row(item.start_request),body={expected_version:start.expected_version,plan_hash:start.plan_hash,trade_date:start.trade_date};
    const button=panel.querySelector<HTMLButtonElement>('#'+action),label=button?.textContent;
    if(button){button.setAttribute('aria-busy','true');button.textContent=endpoint==='/start'?'正在开始…':'正在提交…';}
    result(endpoint==='/start'?'正在提交本次启动，请勿重复点击。':'正在提交每日许可…');
    const started=async(confirmed=true)=>{
      await refresh();
      // refresh owns a new detail lifetime; never navigate to the identical URL.
      if(panel.isConnected && !panel.hidden && panel.dataset.object===item.basket_id){
        panel.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-started'));
        const output=panel.querySelector('#plan-result');if(output)output.textContent=confirmed?'本次启动已受理，正在同步执行状态；受理不代表成交。':'当前组合正在运行，但本次启动回执仍待核对；未自动重发。';
      }
    };
    try{
      await request<Row>(path+endpoint,signal,body);if(!active())return;
      if(endpoint==='/start')await started();
      else await after('每日首轮许可已受理，当前持仓保护继续运行。');
    }catch(error){
      if(!active())return;
      // An uncertain command is never replayed. Reconcile only with a read.
      if(endpoint==='/start' && (!(error instanceof ApiError)||error.status>=500)){
        if(button)button.dataset.startUncertain='true';
        try{const latest=await request<Row>(path,signal);if(!active())return;if(latest.status==='RUNNING'){await started(false);return;}}catch{/* Preserve the original command failure; no second write. */}
        result('启动结果待核对，未自动重发。请重新读取当前组合后再操作。');
      }
      throw error;
    }finally{if(button?.isConnected){button.removeAttribute('aria-busy');button.textContent=label??'开始本次交易';}}

  }));
  document.querySelector('#stop-plan')?.addEventListener('click',()=>void run(async()=>{const start=row(item.start_request),current=await request<Row>('/execution-context',signal);await request(path+'/stop',signal,{execution_target:current.execution_target,expected_version:item.resource_version,trade_date:start.trade_date,reason:'用户停止计划交易日新开仓'});await after('计划交易日的新开仓已停止，已有持仓保护继续运行。');}));
  const pendingRecommendation=takePlanRecommendation(String(item.basket_id));if(pendingRecommendation)showWholeRecommendation(pendingRecommendation);
}

