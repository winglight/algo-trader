import {admissionReasonLabel} from './admission-reasons';
import {meaningfulName,basketDisplayIcons} from './basket-display';
import {optionLegIcons,summaryLegs} from './option-leg-icons';
import {downloadCsv} from './api';
import './audit-page.css';

type Row=Record<string,unknown>;
type Escape=(value:unknown)=>string;
const row=(value:unknown):Row=>value&&typeof value==='object'&&!Array.isArray(value)?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
const queryNow=()=>new URLSearchParams(typeof location==='undefined'?'':location.search);
const structures:Record<string,string>={LONG_CALL:'买入看涨期权',LONG_PUT:'买入看跌期权',CASH_SECURED_PUT:'现金担保卖出看跌期权',CALL_DEBIT_VERTICAL:'看涨借记价差',PUT_DEBIT_VERTICAL:'看跌借记价差',CALL_CREDIT_VERTICAL:'看跌信用价差',PUT_CREDIT_VERTICAL:'看涨信用价差',IRON_CONDOR:'铁鹰式组合',IRON_BUTTERFLY:'铁蝶式组合',CALL_BUTTERFLY:'看涨蝶式组合',LONG_STRADDLE:'买入跨式组合',LONG_STRANGLE:'买入宽跨式组合',STRADDLE:'跨式组合',STRANGLE:'宽跨式组合',BUTTERFLY:'蝶式组合'};
const states:Record<string,string>={RECEIVED:'待复核',REVIEW_PENDING:'复核中',REVIEWED:'已复核',ACCEPTED:'已接受',DRAFT:'草案',READY:'计划已保存',RUNNING:'运行中',PREPARING:'准备入场',WAITING:'等待条件满足',WAITING_TRIGGER:'等待入场条件',OPEN_ACCEPTED:'开仓已受理',PROTECTED:'持仓保护中',CLOSED:'已结束',CANCELED:'已取消',CANCELLED:'已取消',BLOCKED:'已阻断',UNKNOWN:'等待核对',REVIEW_REQUIRED:'等待复核',FAILED:'处理失败',SUCCEEDED:'处理成功',ERROR:'发生异常',PENDING:'等待处理',SENDING:'正在发送',ACKED:'已确认接收',SUPPRESSED:'已停止传输',CONFLICT:'内容冲突',QUARANTINED:'已隔离待核对',ARCHIVED:'已归档',FILLED:'已成交',PARTIALLY_FILLED:'部分成交',SUBMITTED:'已提交',REJECTED:'已拒绝',EXPIRED:'已过期',ACTIVE:'正在运行',PAUSED:'已暂停',STOPPED:'已停止',OBSERVED:'已读取',SKIPPED:'本次跳过'};
const reasons:Record<string,string>={PLAN_SOURCE_REQUIRED:'缺少组合合约定义',CONTRACT_EXPIRED:'组合中有合约已到期',BASKET_ARCHIVED:'组合已归档',PLAN_DRAFT_REQUIRED:'尚未保存交易设置',PLAN_CONFIRMATION_REQUIRED:'交易计划尚未确认',OPTIONS_NEW_ENTRY_DISABLED:'新开仓已暂停',EXECUTION_TARGET_CHANGED:'执行连接已变化，需要重新核对',ACCOUNT_LIMITS_REQUIRED:'尚未设置交易限额',CAPABILITY_EVIDENCE_UNAVAILABLE:'交易能力信息暂不可用',CAPABILITY_EXPIRED:'交易能力信息已过期',STRUCTURE_NOT_RELEASED:'当前通道尚未开放此策略结构',CALENDAR_EXPIRED:'交易日历信息已过期',MARKET_SESSION_CLOSED:'当前不在期权交易时段',ENTRY_WINDOW_CLOSED:'已超过计划开仓时段',RESOURCE_VERSION_CONFLICT:'组合设置已变化，需要重新读取',ACCOUNT_LIMITS_UNAVAILABLE:'交易限额暂时无法读取',ACCOUNT_ADMISSION_UNAVAILABLE:'交易准入状态暂时无法读取',CAPABILITIES_UNAVAILABLE:'交易能力暂时无法读取',CALENDAR_UNAVAILABLE:'交易日历暂时无法读取',MARKET_UNAVAILABLE:'期权行情暂时无法读取',UNDERLYING_UNAVAILABLE:'标的行情暂时无法读取',EXECUTION_CONTEXT_UNAVAILABLE:'执行连接暂时无法读取',EXECUTION_CONTEXT_FINAL_UNAVAILABLE:'执行连接最终核对未完成',EXECUTION_CONTEXT_CURRENT_UNAVAILABLE:'当前执行连接暂时无法读取',PREFLIGHT_UNAVAILABLE:'本次预检未完成，请重新检查',GREEKS_MISSING:'缺少策略所需的风险敏感度数据',GREEKS_MISSING_L1:'首条期权腿缺少风险敏感度数据',GREEKS_STALE:'风险敏感度数据已过期',QUOTE_MISSING:'缺少可用的期权报价',QUOTE_STALE:'期权报价已过期',QUOTE_EXPIRED:'期权报价已超出有效期',QUOTE_LEG_SKEW:'各腿报价时刻差超过允许范围',DATA_ENTITLEMENT_DENIED:'尚未获得所需行情权限',OPTION_FEED_REQUIRED:'尚未配置期权行情源',OPTION_MARKET_TRANSPORT_UNAVAILABLE:'期权行情通道暂不可用',MARKET_DATA_UNAVAILABLE:'市场数据暂不可用',BROKER_CONNECTION_UNAVAILABLE:'券商连接暂不可用',ACCOUNT_EVIDENCE_UNAVAILABLE:'资金与持仓信息暂未齐备',ACCOUNT_RECONCILIATION_REQUIRED:'账户资金或持仓证据待更新',RECOVERY_RECONCILIATION_REQUIRED:'重连后等待订单与持仓对账',UNRESOLVED_ORDERS:'仍有订单结果未明，需要核对原单',ORDER_STATE_UNRESOLVED:'先前订单状态尚未核清',EXIT_RECONCILIATION_REQUIRED:'平仓结果尚待对账',OWNERSHIP_REVIEW_REQUIRED:'持仓归属尚待核对',PROTECTION_TRANSPORT_UNAVAILABLE:'持仓保护通道暂不可用',PROTECTION_INPUTS_REQUIRED:'保护条件所需数据尚未齐备',CONSENT_CHANGED:'研究数据回传设置已变化'};
const categories:Record<string,string>={trading:'交易执行',orders:'订单与对账',calendar:'到期与计划动作',system:'系统与运行'};
const eventLabels:Record<string,string>={'round.state':'交易轮次状态变化','basket.state':'交易组合状态变化','control.state':'交易控制状态变化','local.control':'交易控制状态变化','plan.confirmed':'交易计划已确认','plan.saved':'交易计划已保存','import.state':'组合导入状态变化','research.state':'研究数据回传状态变化','performance.updated':'交易绩效已更新','grant.state':'开仓许可状态变化'};
const severityLabels:Record<string,string>={CRITICAL:'严重',ERROR:'错误',WARNING:'警告',INFO:'记录'};
/** Unknown machine keys are kept out of labels, while human diagnostic prose remains useful. */
export function auditHumanText(value:unknown,fallback:string):string{
 if(typeof value!=='string'||!value.trim())return fallback;
 const text=value.trim();
 return /^[A-Z][A-Z0-9_:.\/-]*$/.test(text)||/^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$/.test(text)||/^[a-z][a-z0-9]*_[a-z0-9_]+$/.test(text)||/^[a-f\d]{8}-[a-f\d-]{20,}$/i.test(text)?fallback:text;
}
export const auditStateLabel=(value:unknown)=>states[String(value)]??auditHumanText(value,'状态待确认');
export const auditStructureLabel=(value:unknown)=>structures[String(value)]??auditHumanText(value,'策略模板未留存');
export const auditReasonLabel=(value:unknown)=>admissionReasonLabel(value)??reasons[String(value)]??auditHumanText(value,'存在尚待核查的运行问题，请查看日志详情');
export function auditBasketName(item:Row):string{
 const name=item.basket_name??item.name;
 if(meaningfulName(name) && name!==item.basket_id)return auditHumanText(name,'交易组合名称未留存');
 return item.underlying?String(item.underlying)+' · '+(structures[String(item.structure??item.strategy_template_id)]??'交易组合'):item.basket_id?'交易组合名称未留存':'系统运行';
}
const strategyName=(item:Row)=>auditHumanText(item.strategy_template_name,structures[String(item.strategy_template_id??item.structure)]??(item.basket_id?'策略模板未留存':'不涉及策略模板'));
function time(value:unknown):string{
 if(typeof value!=='string'||Number.isNaN(Date.parse(value)))return '时刻未留存';
 return new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'});
}
const severity=(value:unknown)=>Object.hasOwn(severityLabels,String(value))?String(value):'UNKNOWN';
const severityBadge=(value:unknown,e:Escape)=>`<span class="audit-severity audit-severity-${severity(value).toLowerCase()}"><i aria-hidden="true"></i>${e(severityLabels[severity(value)]??'待分类')}</span>`;
const category=(item:Row)=>categories[String(item.category)]??auditHumanText(item.category_label,'操作记录');
const eventTitle=(item:Row)=>auditHumanText(item.event_label,eventLabels[String(item.event_type)]??'已记录操作变化');
const auditLegIcons=(item:Row)=>{const legs=summaryLegs(item);return Array.isArray(legs)&&legs.length||item.strategy_template_id&&item.strategy_template_id!=='UNKNOWN'?basketDisplayIcons(item):'';};

export function auditTabs(view:'logs'|'health',query=queryNow()){
 const logs=new URLSearchParams(query);logs.delete('view');logs.delete('include_rounds');
 return `<nav class="audit-tabs" aria-label="审计功能"><a data-nav href="/options/audit${logs.size?'?'+String(logs).replace(/&/g,'&amp;'):''}" ${view==='logs'?'aria-current="page"':''}><span aria-hidden="true">≣</span>交易日志</a><a data-nav href="/options/audit?view=health" ${view==='health'?'aria-current="page"':''}><span aria-hidden="true">◌</span>运行健康与自检</a></nav>`;
}

export function auditFilters(page:Row,e:Escape,query=queryNow()){
 const options=row(page.filter_options),filters=row(page.filters);
 const selected=(name:string,fallback='')=>query.get(name)??String(filters[name]??fallback);
 const select=(name:string,label:string,choices:Row[],fallback='',all=true)=>{
  const current=selected(name,fallback),known=choices.some(item=>String(item.id)===current);
  return `<label>${label}<select name="${name}">${all?'<option value="">全部</option>':''}${current&&!known?`<option value="${e(current)}" selected>当前筛选范围</option>`:''}${choices.map(item=>`<option value="${e(item.id)}" ${String(item.id)===current?'selected':''}>${e(auditHumanText(item.name,'名称未留存'))}</option>`).join('')}</select></label>`;
 };
 const choices=(map:Record<string,string>)=>Object.entries(map).map(([id,name])=>({id,name}));
 const baskets=rows(options.baskets),templates=rows(options.strategy_templates).length?rows(options.strategy_templates):choices(structures);
 const orderChoices=selected('sort','severity')==='time'?[{id:'desc',name:'最新在前'},{id:'asc',name:'最早在前'}]:[{id:'desc',name:'严重到轻微'},{id:'asc',name:'轻微到严重'}];
 return `<form id="audit-filters" class="audit-filters" aria-label="筛选交易日志">${select('category','日志类型',choices(categories))}${select('severity','严重程度',choices(severityLabels))}<label>查找组合选项<input name="basket_search" type="search" maxlength="100" value="${e(selected('basket_search'))}" placeholder="标的、策略、到期日或行权价" title="查找匹配的组合选项，再选择交易组合筛选日志"></label>${select('basket_id','交易组合',baskets)}${select('strategy_template_id','策略模板',templates)}${select('sort','排序方式',[{id:'severity',name:'异常优先'},{id:'time',name:'发生时间'}],'severity',false)}${select('direction','排序顺序',orderChoices,'desc',false)}<details class="audit-date-filter" ${selected('from_date')||selected('to_date')?'open':''}><summary>日期范围</summary><div><label>起始日期（UTC）<input type="date" name="from_date" value="${e(selected('from_date'))}"></label><label>结束日期（UTC）<input type="date" name="to_date" value="${e(selected('to_date'))}"></label></div></details><button type="submit">查询日志</button><button type="button" data-audit-clear>重置</button><button type="button" data-audit-export>导出当前日志 CSV</button>${options.baskets_more?'<p class="audit-filter-help">当前仅列出最近 100 个组合，可先查找组合选项，再选择交易组合。</p>':''}</form>`;
}

export function auditList(page:Row,e:Escape,query=queryNow()){
 const items=rows(page.items),hasPrevious=!!(page.previous_cursor||query.get('cursor'));
 return `<div class="audit-workspace">${auditFilters(page,e,query)}<section class="audit-log-panel" aria-labelledby="audit-log-title"><header class="audit-log-heading"><div><h2 id="audit-log-title">交易日志</h2><p>统一查看交易执行、订单对账、计划动作与运行异常。</p></div><span class="audit-page-size">每页 10 条</span></header>${items.length?`<div class="table-wrap"><table class="audit-table"><thead><tr><th>严重程度</th><th>发生时间 <small>北京时间</small></th><th>交易组合</th><th>策略模板</th><th>日志与结果</th><th><span class="audit-visually-hidden">查看日志</span></th></tr></thead><tbody>${items.map(item=>`<tr><td>${severityBadge(item.severity,e)}</td><td class="audit-time">${e(time(item.event_time))}</td><td class="audit-basket"><b>${e(auditBasketName(item))}</b>${auditLegIcons(item)}${item.round_no?`<small>第 ${e(item.round_no)} 轮</small>`:''}</td><td class="audit-strategy">${e(strategyName(item))}</td><td class="audit-event"><span class="audit-category">${e(category(item))}</span><strong>${e(eventTitle(item))}</strong><p>${e(auditHumanText(item.summary,item.status_label?auditHumanText(item.status_label,'等待查看详细记录'):item.status?auditStateLabel(item.status):'操作已留存，可查看当时的详细记录'))}</p></td><td class="audit-open"><button data-detail="${e(item.sequence)}" data-path="audit" aria-label="查看${e(eventTitle(item))}详情">查看详情 <span aria-hidden="true">→</span></button></td></tr>`).join('')}</tbody></table></div>`:'<div class="empty audit-empty"><h2>暂无匹配的交易日志</h2><p>调整筛选条件，或在交易组合发生状态变化后查看。</p></div>'}<footer class="audit-pagination"><span>本页 ${items.length} 条 · 每页 10 条${page.as_of?' · 更新于 '+e(time(page.as_of))+' 北京时间':''}</span><div><button id="previous" type="button" ${hasPrevious?'':'disabled'}>上一页</button><button id="next" type="button" ${page.next_cursor?'':'disabled'}>下一页</button></div></footer></section></div>`;
}

export function bindAuditFilters(signal:AbortSignal,navigate:(url:string)=>void,onError?:(error:unknown)=>void){
 const form=document.querySelector<HTMLFormElement>('#audit-filters');if(!form)return;
 const apply=()=>{
  if(signal.aborted||!form.reportValidity())return;
  const query=new URLSearchParams();
  for(const field of form.querySelectorAll<HTMLInputElement|HTMLSelectElement>('[name]'))if(field.value)query.set(field.name,field.value);
  query.set('limit','10');
  const url='/options/audit?'+query;
  if(url!==location.pathname+location.search)navigate(url);
 };
 form.addEventListener('change',apply,{signal});
 form.addEventListener('submit',event=>{event.preventDefault();event.stopPropagation();apply();},{signal});
 form.querySelector('[data-audit-clear]')?.addEventListener('click',()=>navigate('/options/audit'),{signal});
 form.querySelector<HTMLButtonElement>('[data-audit-export]')?.addEventListener('click',async event=>{
  const button=event.currentTarget as HTMLButtonElement;if(button.disabled||signal.aborted)return;
  const query=queryNow();for(const name of ['cursor','limit','view'])query.delete(name);
  button.disabled=true;
  try{await downloadCsv('/audit/export','options-audit.csv',query,signal);}
  catch(error){if(!signal.aborted){if(onError)onError(error);else{const notice=document.querySelector('#notice');if(notice)notice.textContent=error instanceof Error?error.message:'日志导出失败，请重试。';}}}
  finally{if(button.isConnected)button.disabled=false;}
 },{signal});
}

export function auditDetail(value:Row,e:Escape){
 const event=row(value.event),detail={...event,...row(value.summary)},payload=row(event.payload),diagnostics=row(value.diagnostics);
 const issues=rows(diagnostics.reasons),traces=rows(diagnostics.stack_traces).filter(item=>typeof item.stack==='string'&&item.stack.trim());
 const failed=['CRITICAL','ERROR','WARNING'].includes(severity(detail.severity))||issues.length>0||traces.length>0;
 const fact=(label:string,item:unknown)=>`<div><dt>${label}</dt><dd>${e(item)}</dd></div>`;
 const basket=detail.basket_id??(event.aggregate_type==='LocalBasket'?event.aggregate_id:undefined),roundId=detail.round_id??(['ExecutionRound','ExecutionResearch'].includes(String(event.aggregate_type))?event.aggregate_id:payload.round_id);
 const tradeDate=detail.trade_date??payload.trade_date;
 const summary=auditHumanText(detail.summary,detail.status?auditStateLabel(detail.status):'操作已记录，以下为当时保留的事实。');
 const messages=[payload.message,row(payload.error).message,payload.error_message].filter(item=>typeof item==='string'&&item!==summary).map(item=>auditHumanText(item,'相关错误信息需要进一步核查'));
 const calendar=row(value.calendar),schedule=row(calendar.schedule);
 const calendarFacts=[['计划交易日',calendar.trade_date],['入场开始（北京时间）',calendar.entry_open?time(calendar.entry_open):null],['入场截止（北京时间）',calendar.entry_deadline?time(calendar.entry_deadline):null],['必须退出（北京时间）',calendar.exit_due?time(calendar.exit_due):null],['合约到期日',Array.isArray(calendar.expiry_dates)?calendar.expiry_dates.join(' / '):null],['计划有效起日',schedule.valid_from],['计划有效止日',schedule.valid_to],['每日入场时段（纽约）',schedule.entry_start&&schedule.entry_end?String(schedule.entry_start)+' — '+String(schedule.entry_end):null],['隔夜政策',calendar.overnight==='DENY'?'禁止隔夜':calendar.overnight==='REVIEW_DAILY'?'每日独立复核隔夜':null]].filter(([,item])=>item);
 const calendarSection=calendarFacts.length?`<section class="audit-diagnostics"><h3>计划动作与到期时间</h3><dl class="audit-detail-facts">${calendarFacts.map(([label,item])=>fact(String(label),item)).join('')}</dl><p class="section-note">以上为关联计划保留的时间安排。当前券商截止边界可通过上方入口按需读取。</p></section>`:'';
 const receipt=row(payload.receipt),controlFacts=[['指令处理结果',receipt.status?auditStateLabel(receipt.status):null],['处理阶段',payload.phase?auditStateLabel(payload.phase):null]].filter(([,item])=>item);
 const controlSection=controlFacts.length?`<section class="audit-diagnostics"><h3>事件处理结果</h3><dl class="audit-detail-facts">${controlFacts.map(([label,item])=>fact(String(label),item)).join('')}</dl></section>`:'';
 return `<article class="audit-detail card pad"><header class="audit-detail-heading"><div><span class="audit-category">${e(category(detail))}</span><h2>${e(eventTitle(detail))}</h2><p>${e(time(event.event_time??detail.event_time))} · 北京时间</p></div>${severityBadge(detail.severity,e)}</header><p class="audit-detail-summary">${e(summary)}</p><dl class="audit-detail-facts">${fact('交易组合',auditBasketName({...detail,basket_id:basket}))}${fact('策略模板',strategyName({...detail,basket_id:basket}))}${detail.round_no?fact('交易轮次','第 '+String(detail.round_no)+' 轮'):''}${detail.status?fact('记录状态',auditHumanText(detail.status_label,auditStateLabel(detail.status))):''}</dl><div class="audit-detail-actions">${roundId?`<a data-nav class="button" href="/options/rounds/${encodeURIComponent(String(roundId))}">核对轮次与交易控制 →</a><a data-nav class="button" href="/options/orders/${encodeURIComponent(String(roundId))}">查看订单与对账 →</a><button type="button" data-diagnostics="${e(roundId)}">下载本轮诊断</button>`:''}${basket?`<a data-nav class="button" href="/options/baskets/${encodeURIComponent(String(basket))}">打开交易组合${auditLegIcons(event)} →</a><a data-nav class="button" href="/options/calendar/${encodeURIComponent(String(basket))}${tradeDate?'?trade_date='+encodeURIComponent(String(tradeDate)):''}">查看计划动作与到期边界 →</a>`:''}${event.aggregate_type==='Import'&&event.aggregate_id?`<a data-nav class="button" href="/options/inbox/${encodeURIComponent(String(event.aggregate_id))}">查看组合导入 →</a>`:''}</div>${calendarSection}${controlSection}${failed?`<section class="audit-diagnostics" aria-labelledby="audit-diagnostic-title"><h3 id="audit-diagnostic-title">异常排查</h3>${issues.length?`<ul>${issues.map(issue=>`<li>${e(auditHumanText(issue.label,auditReasonLabel(issue.code)))}</li>`).join('')}</ul>`:'<p>请结合下方堆栈及关联交易记录核对异常发生的位置。</p>'}${messages.map(message=>`<p>${e(message)}</p>`).join('')}<section class="audit-stack-section" aria-labelledby="audit-stack-title"><h3 id="audit-stack-title">异常堆栈</h3>${traces.length?traces.map((trace,index)=>`<details class="audit-stack" ${index===0?'open':''}><summary>${e(auditHumanText(trace.label,'异常调用堆栈'))}</summary><pre tabindex="0" aria-label="异常调用堆栈">${e(trace.stack)}</pre></details>`).join(''):'<p class="audit-stack-empty">这条记录未留存异常堆栈。已保留的原因见上方，可继续查看关联轮次或下载运行健康中的诊断包。</p>'}</section></section>`:messages.length?`<section class="audit-diagnostics"><h3>记录说明</h3>${messages.map(message=>`<p>${e(message)}</p>`).join('')}</section>`:''}<p class="section-note">展示事件发生时留存的记录；当前交易结果与保护状态可在关联轮次中核对。</p></article>`;
}

