import {basketDisplayName,basketDisplayIcons} from './basket-display';
import {performanceNavigation} from './performance-navigation';
import {performanceNumber as numeric,performanceMoney as amount,performanceDuration as duration} from './performance-format';
import {optionLegIcons,summaryLegs} from './option-leg-icons';
import {request} from './api';
import {cursorReadFailure} from './read-recovery';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
export function performancePage(value:Row,esc:(value:unknown)=>string){
 const m=row(value.summary),view=String(value.view),aggregate=view!=='rounds',filters=row(value.filters);
 const metric=(label:string,item:unknown,note:string)=>`<div><dt>${label}</dt><strong>${esc(item??'未知')}</strong><small>${note}</small></div>`;
 const sortHead=(key:string,label:string)=>`<th aria-sort="${filters.sort===key?(filters.direction==='desc'?'descending':'ascending'):'none'}"><button type="button" data-performance-sort="${key}">${label} ${filters.sort===key?(filters.direction==='desc'?'↓':'↑'):'↕'}</button></th>`;
 const wins=(item:Row)=>item.winning_rounds==null?'未知':`${numeric(item.winning_rounds)} / ${numeric(item.known_net_rounds)}`;
 const percent=(item:unknown)=>numeric(item)==='未知'?'未知':numeric(item)+'%';
 const money=(item:unknown)=>amount(item)==='未知'?'未知':amount(item)+' USD';
 const choice=(name:string,label:string,options:Row[])=>{
  const selected=String(filters[name]??''),known=options.some(item=>String(item.id)===selected);
  return `<label>${label}<select name="${name}"><option value="">全部</option>${selected&&!known?`<option value="${esc(selected)}" selected>${esc(selected)}（历史记录）</option>`:''}${options.map(item=>`<option value="${esc(item.id)}" ${String(item.id)===selected?'selected':''}>${esc(item.name||item.id)}</option>`).join('')}</select></label>`;
 };
 const drill=(item:Row)=>{
  const search=new URLSearchParams(location.search);search.delete('cursor');search.delete('sort');search.delete('direction');
  search.set('view','rounds');search.set('executed_only','true');search.set('include_position_legs','true');
  if(view==='baskets'){search.set('basket_id',String(item.basket_id));}
  else{search.set('strategy_template_id',String(item.strategy_template_id));search.delete('basket_id');}
  return '/options/performance?'+search;
 };
 const names=(item:Row)=>view==='baskets'?basketDisplayName(item):item.strategy_template_name||'未知策略模板';
 const items=rows(value.items),allBaskets=new URLSearchParams(location.search);allBaskets.delete('basket_id');allBaskets.delete('cursor');allBaskets.set('view','baskets');
 const scope=filters.basket_id?`<p class="notice" data-performance-scope>当前组合：${esc(basketDisplayName(items[0]??{}))} · <a data-nav href="/options/baskets/${encodeURIComponent(String(filters.basket_id))}">返回组合</a> · <a data-nav href="/options/performance?${esc(allBaskets)}">查看全部组合</a></p>`:'';
 return `${performanceNavigation('performance')}${scope}<form id="filters" class="filters performance-filters"><label>起始纽约平仓日<input name="from_date" type="date" value="${esc(filters.from_date??'')}"></label><label>结束日（含当日）<input name="to_date" type="date" value="${esc(filters.to_date??'')}"></label>${choice('strategy_template_id','策略模板',rows(value.strategy_templates))}${choice('template_id','交易算法',rows(value.trading_algorithms))}${choice('underlying','标的',[{id:'SPY',name:'SPY'},{id:'QQQ',name:'QQQ'}])}<button id="performance-export" type="button">导出当前明细 CSV</button></form>
  <div class="performance-grouping" role="group" aria-label="绩效分组"><span>分组</span><button type="button" data-performance-group="structures" aria-pressed="${view==='structures'}">策略模板</button><button type="button" data-performance-group="baskets" aria-pressed="${view==='baskets'}">交易组合</button></div>
  <div class="summary-grid performance-summary">${metric('已完成轮次',numeric(m.closed_rounds),'实际成交、平仓及归属核对完成')}${metric('区间净收益',money(m.net_pnl),Number(m.provisional_rounds)>0?'含暂计费用，金额可能随最终费用修订':'期权、交割和股票退出现金流减费用')}${metric('实际费用',money(m.fees_cash),'缺少费用时保持未知')}${metric('盈利轮次',wins(m),`按最终费用统计：${numeric(m.known_net_rounds)} 轮；完成共 ${numeric(m.closed_rounds)} 轮`)}</div>
  ${m.summary_complete===false?`<p class="notice error" role="status">${numeric(m.pending_closed_rounds)} 个已关闭轮次尚无当前绩效投影。区间净收益、费用与胜负统计保持未知，不以部分结果冒充完整合计。</p>`:''}
  <p class="notice">${esc(value.environment)} · 本地实际成交，按纽约平仓日统计。暂计费用 ${numeric(m.provisional_rounds)} 轮，待更新投影 ${numeric(value.pending_projection_rounds)} 轮，来源读取异常 ${numeric(value.source_error_rounds)} 轮。仅展示有成交记录的项目；研究上传关闭不影响本页。</p>
  ${items.length?`<div class="table-wrap"><table><thead><tr>${aggregate?`<th>${view==='baskets'?'交易组合名称':'策略模板名称'}</th>`+sortHead('closed_rounds','完成轮次')+sortHead('winning_rounds','盈利 / 最终费用轮次')+sortHead('win_rate','实际样本胜率')+sortHead('net_pnl','净收益 USD')+sortHead('fees_cash','费用 USD')+sortHead('average_net','每轮均值 USD')+sortHead('profit_factor','PF')+sortHead('max_round_loss','最大单轮亏损 USD')+sortHead('average_holding_minutes','平均持有时长')+sortHead('overnight_rounds','隔夜')+sortHead('manual_rounds','人工'):'<th>交易组合 / 轮次</th><th>状态 / 纽约平仓日</th><th>开仓现金流 USD</th><th>退出现金流 USD</th><th>净收益 USD</th><th>费用 USD / 质量</th><th>来源时点 / 处置</th>'}</tr></thead><tbody>${items.map(item=>aggregate?`<tr><td><button type="button" data-performance-drill="${esc(drill(item))}">${esc(names(item))}</button>${view==='baskets'?basketDisplayIcons(item):''}${item.summary_complete===false?`<small>覆盖不完整 · ${numeric(item.pending_closed_rounds)} 个已关闭轮次待更新</small>`:''}</td><td>${numeric(item.closed_rounds)}</td><td>${esc(wins(item))}</td><td>${percent(item.win_rate)}</td><td>${amount(item.net_pnl)}</td><td>${amount(item.fees_cash)}<small>暂计 ${numeric(item.provisional_rounds)} 轮</small></td><td>${amount(item.average_net)}</td><td>${numeric(item.profit_factor)}</td><td>${amount(item.max_round_loss)}</td><td>${duration(item.average_holding_minutes)}</td><td>${numeric(item.overnight_rounds)}</td><td>${numeric(item.manual_rounds)}</td></tr>`:`<tr><td><b>${esc(basketDisplayName(item))} · 第 ${numeric(item.round_no)} 轮</b>${optionLegIcons(summaryLegs(item))}<small>${esc(item.strategy_template_name||'未知策略模板')} · 计划 v${numeric(item.plan_version)}</small></td><td>${esc(item.state)}<small>${esc(item.closed_ny_date??'尚未完成')}</small>${item.projection_current===false?'<small>等待投影更新</small>':''}</td><td>${amount(item.entry_cashflow)}</td><td>${amount(item.exit_cashflow)}<details class="order-identity"><summary>退出现金构成</summary><p>期权平仓 ${amount(item.option_exit_cashflow)} USD</p><p>行权 / 指派 / 到期 ${amount(item.lifecycle_cashflow)} USD</p><p>交割股票退出 ${amount(item.delivery_exit_cashflow)} USD</p><p>股票成交 ${numeric(item.stock_fill_count)} 笔 · 已退出 ${numeric(item.closed_stock_shares)} 股</p></details></td><td>${amount(item.net_pnl)}</td><td>${amount(item.fees_cash)}<small>${esc(item.fees_status)}</small></td><td>${esc(item.source_as_of)}${item.source_error?`<small>${esc(item.source_error)}</small>`:''}<small><a data-nav href="/options/rounds/${encodeURIComponent(String(item.round_id))}">核对成交与费用 →</a></small></td></tr>`).join('')}</tbody></table></div>`:'<div class="empty"><h2>此范围暂无有成交记录的项目</h2><p>不展示未成交的准备记录，不用计划金额或演示样本填充收益。</p></div>'}
  <p class="section-note">策略模板按已保存的策略结构归类，交易组合按组合身份分组；交易算法仅用于筛选，不重复累计同一轮次。来源不明确时保留未知。排序覆盖完整筛选结果后再分页。胜率与 PF 只使用最终费用，未完成轮次不计入已实现收益；持有时长为时:分:秒，缺失精确时刻保持未知。</p><footer><span>读取于 ${esc(value.as_of)}</span>${value.next_cursor?'<button id="next">下一页</button>':''}</footer>`;
}

export function bindPerformanceSort(signal:AbortSignal,navigate:(path:string)=>void){
 document.querySelectorAll<HTMLButtonElement>('[data-performance-sort]').forEach(button=>button.addEventListener('click',()=>{
  const query=new URLSearchParams(location.search),key=button.dataset.performanceSort!;
  const descending=query.get('sort')===key&&query.get('direction')!=='desc';
  query.set('sort',key);query.set('direction',descending?'desc':'asc');query.delete('cursor');
  navigate('/options/performance?'+query);
 },{signal}));
}

/** The modal reads only on explicit open; it never prepares a trading round. */
export function bindPerformanceDrill(signal:AbortSignal,esc:(value:unknown)=>string){
 const dialog=document.createElement('dialog');dialog.className='proposal-dialog';dialog.setAttribute('aria-labelledby','performance-drill-title');
 dialog.innerHTML='<header><h2 id="performance-drill-title">实际轮次 · 只读下钻</h2><button type="button" data-close-performance aria-label="关闭绩效下钻">×</button></header><div data-performance-body></div><footer><button type="button" data-close-performance>返回绩效</button></footer>';
 document.querySelector('#content')?.append(dialog);
 let current:AbortController|undefined,search=new URLSearchParams(),opener:HTMLElement|undefined;
 const body=dialog.querySelector<HTMLElement>('[data-performance-body]')!;
 const load=async()=>{
  current?.abort();const reading=current=new AbortController();body.innerHTML='<p role="status">正在读取实际轮次…</p>';
  try{const page=await request<Row>('/performance?'+search,reading.signal);if(reading.signal.aborted||signal.aborted||!dialog.open)return;
   const template=document.createElement('template');template.innerHTML=performancePage(page,esc);
   body.replaceChildren();for(const node of template.content.querySelectorAll('.table-wrap,.empty'))body.append(node);
   const note=document.createElement('p');note.className='section-note';note.textContent='只读取当前筛选对应的实际轮次；费用暂计或未知时不作为最终胜负。';body.prepend(note);
   if(page.next_cursor){const next=document.createElement('button');next.type='button';next.textContent='下一页实际轮次';next.addEventListener('click',()=>{search.set('cursor',String(page.next_cursor));void load();},{signal});body.append(next);}
  }catch(error){if(reading.signal.aborted||signal.aborted)return;const reset=cursorReadFailure(error);body.innerHTML=`<p role="alert">${esc(error instanceof Error?error.message:'读取失败')}</p><button type="button" data-retry-performance>${reset?'保留筛选，返回首批实际轮次':'重新读取实际轮次'}</button>`;body.querySelector('button')!.addEventListener('click',()=>{if(reset)search.delete('cursor');void load();},{signal});}
 };
 document.querySelectorAll<HTMLButtonElement>('[data-performance-drill]').forEach(button=>button.addEventListener('click',()=>{
  opener=button;const target=new URL(button.dataset.performanceDrill!,location.href);search=new URLSearchParams(target.search);search.delete('sort');search.delete('direction');search.delete('cursor');search.set('limit','20');
  dialog.showModal();void load();
 },{signal}));
 dialog.addEventListener('click',event=>{if(event.target===dialog){const rect=dialog.getBoundingClientRect();if(event.clientX<rect.left||event.clientX>rect.right||event.clientY<rect.top||event.clientY>rect.bottom)dialog.close();}},{signal});
 const stop=()=>{current?.abort();opener?.focus();};dialog.addEventListener('close',stop,{signal});
 dialog.querySelectorAll('[data-close-performance]').forEach(button=>button.addEventListener('click',()=>{dialog.close();stop();},{signal}));
 signal.addEventListener('abort',()=>{current?.abort();dialog.close();dialog.remove();},{once:true});
}

/** A filter change is the query; no second submit or background polling. */
export function bindPerformanceFilters(signal:AbortSignal,navigate:(path:string)=>void){
 const form=document.querySelector<HTMLFormElement>('#filters');if(!form)return;
 const apply=()=>{
  if(signal.aborted||!form.reportValidity())return;
  const query=new URLSearchParams(location.search);query.delete('cursor');
  for(const name of ['account_id','broker','plan_id','plan_version','status','template_version'])query.delete(name);
  if(!['structures','baskets'].includes(query.get('view')||'')&&!(query.get('view')==='rounds'&&query.get('basket_id')))query.set('view','structures');
  for(const field of form.querySelectorAll<HTMLInputElement|HTMLSelectElement>('[name]')){
   if(field.value)query.set(field.name,field.value);else query.delete(field.name);
  }
  query.set('executed_only','true');
  const route='/options/performance?'+query;
  if(route!==location.pathname+location.search)navigate(route);
 };
 document.querySelectorAll<HTMLButtonElement>('[data-performance-group]').forEach(button=>button.addEventListener('click',()=>{
  const query=new URLSearchParams(location.search);query.delete('cursor');query.set('view',button.dataset.performanceGroup!);query.set('executed_only','true');
  if(query.get('view')!==rowView())navigate('/options/performance?'+query);
 },{signal}));
 const rowView=()=>new URLSearchParams(location.search).get('view')||'structures';
 form.addEventListener('change',apply,{signal});
 form.addEventListener('submit',event=>{event.preventDefault();event.stopPropagation();apply();},{signal});
}
