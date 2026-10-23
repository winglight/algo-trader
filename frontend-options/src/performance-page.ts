import {performanceNavigation} from './performance-navigation';
import {optionLegIcons,summaryLegs} from './option-leg-icons';
import {request} from './api';
import {cursorReadFailure} from './read-recovery';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
export function performancePage(value:Row,esc:(value:unknown)=>string){
  const m=row(value.summary),view=String(value.view),aggregate=view!=='rounds',filters=row(value.filters),metric=(label:string,item:unknown,note:string)=>`<div><dt>${label}</dt><strong>${esc(item??'未知')}</strong><small>${note}</small></div>`;
  const sortHead=(key:string,label:string)=>`<th aria-sort="${filters.sort===key?(filters.direction==='desc'?'descending':'ascending'):'none'}"><button type="button" data-performance-sort="${key}">${label} ${filters.sort===key?(filters.direction==='desc'?'↓':'↑'):'↕'}</button></th>`;
  const wins=(value:Row)=>value.winning_rounds==null?'未知':`${value.winning_rounds} / ${value.known_net_rounds}`;
  const percent=(item:unknown)=>item==null?'未知':Number.isFinite(Number(item))?Number(item).toFixed(2)+'%':'未知';
  const money=(item:unknown)=>item==null?'未知':`${esc(item)} USD`;
  const filter=(label:string,name:string,type='text')=>`<label>${label}<input name="${name}" type="${type}" value="${esc(filters[name]??'')}" ${type==='number'?'min="1" step="1"':''}></label>`;
  const drill=(item:Row)=>{const search=new URLSearchParams(location.search);search.delete('cursor');search.set('template_id',String(item.template_id));if(item.template_version!=null)search.set('template_version',String(item.template_version));else search.delete('template_version');search.set('view','rounds');return '/options/performance?'+search;};
  const dailyDrill=(item:Row)=>{const search=new URLSearchParams(location.search);search.delete('cursor');search.set('from_date',String(item.closed_ny_date));search.set('to_date',String(item.closed_ny_date));search.set('view','rounds');return '/options/performance?'+search;};
  return `${performanceNavigation('performance')}<form id="filters" class="filters performance-filters">${filter('起始纽约平仓日','from_date','date')}${filter('结束日（含当日）','to_date','date')}<label>交易环境<select name="environment"><option value="PAPER" ${value.environment==='PAPER'?'selected':''}>PAPER</option><option value="LIVE" ${value.environment==='LIVE'?'selected':''}>LIVE</option></select></label>${filter('模板 ID','template_id')}${filter('模板版本','template_version','number')}<label>统计视图<select name="view"><option value="templates" ${view==='templates'?'selected':''}>按模板版本</option><option value="rounds" ${view==='rounds'?'selected':''}>实际轮次</option><option value="days" ${view==='days'?'selected':''}>纽约交易日</option></select></label>${filter('账户 ID','account_id')}${filter('组合 ID','basket_id')}${filter('计划版本','plan_version','number')}${filter('计划 ID','plan_id')}${filter('状态','status')}${filter('券商标识','broker')}<label>标的<select name="underlying"><option value="">全部</option><option ${filters.underlying==='SPY'?'selected':''}>SPY</option><option ${filters.underlying==='QQQ'?'selected':''}>QQQ</option></select></label><button>查询</button><button id="performance-export" type="button">导出当前明细 CSV</button></form>
    <div class="summary-grid performance-summary">${metric('已完成轮次',m.closed_rounds,'实际成交、平仓及归属核对完成')}${metric('区间净收益',money(m.net_pnl),Number(m.provisional_rounds)>0?'含暂计费用，金额可能随最终费用修订':'期权、交割和股票退出现金流减费用')}${metric('实际费用',money(m.fees_cash),Number(m.provisional_rounds)>0?'含暂计费用；缺少费用时保持未知':'缺少费用时保持未知')}${metric('盈利轮次',wins(m),`按最终费用统计：${m.known_net_rounds} 轮；完成共 ${m.closed_rounds} 轮`)}</div>
    ${m.summary_complete===false?`<p class="notice error" role="status">${esc(m.pending_closed_rounds)} 个已关闭轮次尚无当前绩效投影。以下完成数仅为已投影样本，区间净收益、费用与胜负统计保持未知，不以部分结果冒充完整合计。</p>`:''}
    <p class="notice">${esc(value.environment)} · 本地实际成交，按纽约平仓日统计。暂计费用 ${esc(m.provisional_rounds)} 轮，待更新投影 ${esc(value.pending_projection_rounds)} 轮，来源读取异常 ${esc(value.source_error_rounds)} 轮。研究上传关闭不影响本页。</p>
    ${rows(value.items).length?`<div class="table-wrap"><table><thead><tr>${aggregate?(view==='days'?'<th>纽约平仓日</th>':'<th>模板 / 版本</th>')+sortHead('closed_rounds','完成轮次')+sortHead('winning_rounds','盈利 / 最终费用轮次')+sortHead('win_rate','实际样本胜率')+sortHead('net_pnl','净收益 USD')+sortHead('fees_cash','费用 USD')+sortHead('average_net','每轮均值')+sortHead('profit_factor','PF')+sortHead('max_round_loss','最大单轮亏损')+sortHead('average_holding_minutes','平均持有分钟')+sortHead('overnight_rounds','隔夜')+sortHead('manual_rounds','人工'):'<th>轮次 / 计划</th><th>账户 / 环境</th><th>状态 / 纽约平仓日</th><th>开仓现金流</th><th>退出现金流</th><th>净收益 USD</th><th>费用 / 质量</th><th>来源时点 / 处置</th>'}</tr></thead><tbody>${rows(value.items).map(item=>aggregate?`<tr><td>${view==='days'?`<button type="button" data-performance-drill="${esc(dailyDrill(item))}">${esc(item.closed_ny_date)}</button><small><a data-nav href="${esc(dailyDrill(item))}">完整轮次页面 →</a></small>`:`<button type="button" data-performance-drill="${esc(drill(item))}">${esc(item.template_id)}${item.template_version!=null?' · v'+esc(item.template_version):' · 自定义'}</button><small><a data-nav href="${esc(drill(item))}">完整轮次页面 →</a></small><small>${esc(item.kind)}</small>`}${item.summary_complete===false?`<small>覆盖不完整 · ${esc(item.pending_closed_rounds)} 个已关闭轮次待更新</small>`:''}</td><td>${esc(item.closed_rounds)}</td><td>${esc(wins(item))}</td><td>${percent(item.win_rate)}</td><td>${esc(item.net_pnl??'未知')}</td><td>${esc(item.fees_cash??'未知')}<small>暂计 ${esc(item.provisional_rounds)} 轮</small></td><td>${esc(item.average_net??'—')}</td><td>${esc(item.profit_factor??'—')}</td><td>${esc(item.max_round_loss??'—')}</td><td>${esc(item.average_holding_minutes??'—')}</td><td>${esc(item.overnight_rounds)}</td><td>${esc(item.manual_rounds)}</td></tr>`:`<tr><td><b>${esc(item.underlying)} · 第 ${esc(item.round_no)} 轮</b>${optionLegIcons(summaryLegs(item))}<small>计划 v${esc(item.plan_version)}</small></td><td>${esc(row(item.execution_target).account_id)}<small>${esc(row(item.execution_target).broker)} · ${esc(row(item.execution_target).environment)}</small></td><td>${esc(item.state)}<small>${esc(item.closed_ny_date??'尚未完成')}</small>${item.projection_current===false?'<small>等待投影更新</small>':''}</td><td>${esc(item.entry_cashflow)}</td><td>${esc(item.exit_cashflow)}<details class="order-identity"><summary>退出现金构成</summary><p>期权平仓 ${esc(item.option_exit_cashflow??'未知')} USD</p><p>行权 / 指派 / 到期 ${esc(item.lifecycle_cashflow??'未知')} USD</p><p>交割股票退出 ${esc(item.delivery_exit_cashflow??'未知')} USD</p><p>股票成交 ${esc(item.stock_fill_count??0)} 笔 · 已退出 ${esc(item.closed_stock_shares??0)} 股</p></details></td><td>${esc(item.net_pnl??'未知')}</td><td>${esc(item.fees_cash??'未知')}<small>${esc(item.fees_status)}</small></td><td>${esc(item.source_as_of)}${item.source_error?`<small>${esc(item.source_error)}</small>`:''}<small><a data-nav href="/options/rounds/${encodeURIComponent(String(item.round_id))}">核对成交与费用 →</a></small></td></tr>`).join('')}</tbody></table></div>`:'<div class="empty"><h2>此范围暂无已采集的实际轮次</h2><p>投影在后台持续更新，不用计划金额或演示样本填充收益。</p></div>'}
    <p class="section-note">排序覆盖当前筛选的完整结果，再分页展示。模板维度可能引用同一轮次，不能相加。胜率、盈利轮次与 PF 只使用最终费用，暂计净收益仍保留并明确标示。PF 缺少亏损分母时不显示；最大回撤暂无完整权益序列。未完成轮次不计入已实现收益，费用修订重述原平仓日；生命周期只有日期时，保留纽约平仓日，精确持有分钟未知。</p><footer><span>读取于 ${esc(value.as_of)}</span>${value.next_cursor?'<button id="next">下一页</button>':''}</footer>`;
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
 dialog.innerHTML='<header><h2 id="performance-drill-title">实际轮次 · 只读下钻</h2><button type="button" data-close-performance aria-label="关闭绩效下钻">×</button></header><div data-performance-body></div><footer><a class="button" data-nav data-performance-route>完整轮次页面 →</a><button type="button" data-close-performance>返回绩效</button></footer>';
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
  dialog.querySelector<HTMLAnchorElement>('[data-performance-route]')!.href=target.pathname+'?'+search;
  dialog.showModal();void load();
 },{signal}));
 const stop=()=>{current?.abort();opener?.focus();};dialog.addEventListener('close',stop,{signal});
 dialog.querySelectorAll('[data-close-performance]').forEach(button=>button.addEventListener('click',()=>{dialog.close();stop();},{signal}));
 signal.addEventListener('abort',()=>{current?.abort();dialog.close();dialog.remove();},{once:true});
}
