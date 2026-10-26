import {optionLegIcons,optionLegCountIcons} from './option-leg-icons';
import {optionLabel} from './contract-labels';
import {ApiError,request} from './api';
import {contractChartDialog} from './workspace-charts';
import {priceChart} from './workspace-chart-prices';
import {importReasonText} from './import-reasons';
type Row=Record<string,unknown>;
const object=(v:unknown):Row=>v && typeof v==='object'?v as Row:{};
const rows=(v:unknown):Row[]=>Array.isArray(v)?v.map(object):[];
const state:Record<string,string>={RECEIVED:'待本地复核',REVIEW_PENDING:'复核中',REVIEWED:'复核结果已生成',ACCEPTED:'已创建本地草案',BLOCKED:'不能接受'};
export const importStateLabel=(value:unknown)=>state[String(value)] || String(value);
function selectionReviewLabel(result:Row|undefined){
  if(!result)return '待本地复核';
  if(result.status!=='REVIEWED')return importStateLabel(result.status);
  if(result.basis==='ECONOMIC_DEFINITION')return '组合定义已复核';
  const snapshot=object(result.quotes),codes=Array.isArray(result.reason_codes)?result.reason_codes:[];
  if(snapshot.complete===false || codes.includes('REVIEW_QUOTES_INCOMPLETE'))return '合约已核对 · 报价不完整';
  if(!result.quotes)return '合约已核对 · 报价不可用';
  if(codes.length)return '合约已核对 · 有复核提示';
  return snapshot.complete===true?'合约与报价已复核':'合约核对完成';
}
function quoteResolution(item:Row,selection:Row,result:Row|undefined,esc:(value:unknown)=>string){
  if(result?.status!=='REVIEWED' || result.basis==='ECONOMIC_DEFINITION')return '';
  const codes=Array.isArray(result.reason_codes)?result.reason_codes:[];
  if(object(result.quotes).complete===true && !codes.some(code=>['REVIEW_QUOTES_INCOMPLETE','QUOTE_MISSING','QUOTE_STALE','QUOTE_LEG_SKEW'].includes(String(code))))return '';
  const accepted=rows(object(item.last_receipt).results).find(value=>value.selection_id===selection.selection_id && typeof value.basket_id==='string' && value.basket_id);
  if(accepted)return `<div class="import-quote-resolution"><a class="button primary" data-nav href="/options/baskets/${esc(encodeURIComponent(String(accepted.basket_id)))}">打开组合详情</a><small>在组合详情中查看当前行情并继续配置。</small></div>`;
  if(item.status==='ACCEPTED')return `<div class="import-quote-resolution"><a class="button" data-nav href="/options/baskets?underlying=${esc(encodeURIComponent(String(selection.underlying)))}">查找本地组合</a></div>`;
  return '<div class="import-quote-resolution"><button type="button" data-import-retry-quotes disabled>重新获取报价</button><small>重新读取本地行情并更新复核结果。</small></div>';
}
const structures:Record<string,string>={LONG_CALL:'买入看涨',LONG_PUT:'买入看跌',CALL_DEBIT_VERTICAL:'牛市看涨借记价差',PUT_DEBIT_VERTICAL:'熊市看跌借记价差',CALL_CREDIT_VERTICAL:'熊市看涨信用价差',PUT_CREDIT_VERTICAL:'牛市看跌信用价差',IRON_CONDOR:'铁鹰式',IRON_BUTTERFLY:'铁蝶式',CALL_BUTTERFLY:'看涨蝶式',LONG_STRADDLE:'买入跨式',LONG_STRANGLE:'买入宽跨式'};
const date=(v:unknown)=>v?new Date(typeof v==='number'?v:String(v)).toLocaleString('zh-CN'):'—';
export const importStages=()=>`<div class="import-stages"><div><b>01 接收组合定义</b><small>版本 / 摘要 / 来源用途</small></div><div><b>02 复核组合定义</b><small>逐腿内容 / 来源 / 时效</small></div><div><b>03 只建立草案</b><small>稍后确认，再等待条件</small></div></div>`;
export function receivedCards(items:Row[],esc:(v:unknown)=>string){return items.map(item=>`<button class="received-packet" data-detail="${esc(item.import_id)}" data-path="imports"><div class="received-packet-title"><b>${esc(item.underlying)} · ${esc(item.selection_count)} 个组合</b>${optionLegCountIcons(item.selection_leg_counts,{compact:true,focusable:false})}</div><span class="received-packet-state">${esc(state[String(item.status)] || item.status)}</span><small>${esc(date(item.created_at))}</small></button>`).join('');}
export function importReview(item:Row,esc:(v:unknown)=>string){
  const bundle=object(item.bundle),review=object(item.review);
  return `<header class="import-review-head"><div><h3>${esc(state[String(item.status)] || item.status)}</h3><small>${esc(item.import_id)} · 摘要 ${esc(String(bundle.payload_hash || '').slice(0,14))}…</small></div></header><div class="import-review-body"><div class="import-sourcebar"><div><label>云端生成</label><b>${esc(typeof bundle.iat==='number'?date(bundle.iat*1000):undefined)}</b></div><span>→</span><div><label>本地复核时间</label><b>${esc(date(review.reviewed_at ?? review.created_at))}</b></div><div><label>交付权限</label><b>研究组合定义</b><small>不含订单或开始许可</small></div></div>${rows(bundle.selections).length?'<div class="toolbar"><button type="button" data-read-cloud-reference>读取云端冻结报价</button><span data-cloud-reference-status role="status">历史参考按需读取，不影响本地准备。</span></div>':''}${rows(bundle.selections).map(selection=>{
    const result=rows(review.items).find(value=>value.selection_id===selection.selection_id),quotes=rows(object(result?.quotes).quotes),bindings=rows(result?.bindings);
    return `<article class="import-review-item"><div class="card-title"><div><h2>${esc(selection.underlying)} · ${esc(structures[String(selection.structure)] || selection.structure)}${optionLegIcons(selection.legs)}</h2><small>${esc(selection.selection_id)}</small></div><span class="badge">${esc(selectionReviewLabel(result))}</span></div><div class="table-wrap"><table aria-label="逐腿独立复核"><thead><tr><th>精确合约身份</th><th>比例</th><th>云端 Bid / Ask</th><th>本地 Bid / Ask</th><th>本地映射</th></tr></thead><tbody>${rows(selection.legs).map(leg=>{
      const contract=object(leg.contract),binding=bindings.find(v=>v.canonical_id===contract.contract_id || v.contract_id===contract.contract_id),quote=quotes.find(v=>v.canonical_id===contract.contract_id || v.contract_id===contract.contract_id);
      return `<tr><td>${binding&&result?.status==='REVIEWED'?`<button type="button" class="chart-title-link" data-import-chart="${esc(contract.contract_id)}" data-selection="${esc(selection.selection_id)}">${esc(optionLabel(contract))} · ${esc(contract.expiry)}</button>`:`<b>${esc(optionLabel(contract))} · ${esc(contract.expiry)}</b><small>当前行情与 K 线可在组合详情中读取</small>`}<small>${esc(contract.settlement)} · ×${esc(contract.multiplier)} ${esc(contract.currency)}</small></td><td>${esc(leg.ratio)}</td><td data-cloud-leg="${esc(contract.contract_id)}">— / —</td><td>${esc(quote?.bid)} / ${esc(quote?.ask)}</td><td>${binding?'<span class="badge green">精确匹配</span>':'交易时解析'}</td></tr>`;
    }).join('')}</tbody></table></div><div class="import-price-diff" data-import-prices="${esc(selection.selection_id)}"><span>云端净参考价 <b>—</b></span><span>本地复核净参考价 <b>—</b></span><span>差异 <b>—</b></span></div><p class="import-target">用户目标 ${esc(date(selection.target_at))}</p>${Array.isArray(result?.reason_codes)&&result.reason_codes.length?`<div class="notice">复核提示：${result.reason_codes.map(code=>esc(importReasonText(code))).join(' · ')}</div>`:''}${quoteResolution(item,selection,result,esc)}</article>`;
  }).join('')}<details class="technical-details"><summary>组合包版本与有效期</summary><dl><div><dt>签发方</dt><dd>${esc(bundle.iss)}</dd></div><div><dt>环境</dt><dd>${esc(bundle.environment)}</dd></div><div><dt>有效期</dt><dd>${esc(typeof bundle.exp==='number'?date(bundle.exp*1000):undefined)}</dd></div><div><dt>复核版本</dt><dd>${esc(review.review_version)}</dd></div></dl></details></div>`;
}

export function loadCloudReference(item:Row,signal:AbortSignal,esc:(v:unknown)=>string){
  const button=document.querySelector<HTMLButtonElement>('[data-read-cloud-reference]');
  const status=document.querySelector<HTMLElement>('[data-cloud-reference-status]');
  if(!button||!status)return;
  button.addEventListener('click',async()=>{
  if(button.disabled||signal.aborted)return;
  button.disabled=true;status.textContent='正在读取历史冻结报价…';
  try{const facts=await request<{items:Row[]}>('/imports/'+encodeURIComponent(String(item.import_id))+'/cloud-reference',signal);
    if(signal.aborted || document.querySelector('#detail')?.getAttribute('data-object')!==item.import_id)return;
    for(const selection of facts.items){
      const comparison=Array.from(document.querySelectorAll<HTMLElement>('[data-import-prices]')).find(v=>v.dataset.importPrices===selection.selection_id);
      const difference=selection.difference_signed_price;
      if(comparison)comparison.innerHTML=`<span>云端净参考价 <b>${esc(selection.cloud_entry_signed_price)}</b></span><span>本地复核净参考价 <b>${esc(selection.local_review_entry_signed_price)}</b></span><span>差异 <b>${difference!=null && difference!=='0' && !String(difference).startsWith('-')?'+':''}${esc(difference)}</b></span><small>每单位权利金；两侧分别保留原观察时点，不作为当前执行价。</small>`;
      for(const quote of rows(selection.quotes)){
      const cell=Array.from(document.querySelectorAll<HTMLElement>('[data-cloud-leg]')).find(v=>v.dataset.cloudLeg===quote.contract_id);
      if(cell){cell.innerHTML=esc(quote.bid)+' / '+esc(quote.ask);cell.title='云端冻结报价 '+date(quote.quote_at);}
      }
    }
    status.textContent='已读取云端冻结报价；保留原观察时刻，不作为当前执行价。';
  }catch(error){if(!signal.aborted){
    status.textContent='云端冻结报价暂未读取：'+(error instanceof Error?error.message:'读取失败');
  }}finally{if(!signal.aborted){button.disabled=false;button.textContent='重新读取云端冻结报价';}}
  },{signal});
}

export function bindImportCharts(item:Row,signal:AbortSignal,esc:(v:unknown)=>string){
 const panel=document.querySelector<HTMLElement>('#detail');if(!panel)return;
 const dialog=contractChartDialog();panel.append(dialog);
 dialog.querySelector('[data-chart-note]')!.textContent='原生历史成交 K 线；按已复核合约和当前账户读取，不创建实时订阅，不提供执行报价。';
 const host=dialog.querySelector<HTMLElement>('.contract-chart-host')!;
 let requestController:AbortController|undefined,selected='',contract='',cursor:string|null=null,bars:Row[]=[],opener:HTMLElement|undefined;
 const initialDate=()=>new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date(Number.isFinite(Date.parse(String(object(item.review).reviewed_at)))?String(object(item.review).reviewed_at):new Date().toISOString()));
 const form=document.createElement('form');form.className='market-toolbar';form.innerHTML=`<label>纽约历史日期<input type="date" name="history_date" value="${esc(initialDate())}" required></label><label>成交周期<select name="timeframe"><option value="1Min">1 分钟</option><option value="5Min">5 分钟</option><option value="15Min">15 分钟</option><option value="30Min">30 分钟</option></select></label><button>读取历史</button>`;
 const chart=document.createElement('div'),status=document.createElement('p'),more=document.createElement('button');status.setAttribute('role','status');more.type='button';more.textContent='下一页原生成交 K 线';more.hidden=true;host.append(form,status,chart,more);
 async function load(append=false){
  requestController?.abort();const reading=requestController=new AbortController();status.textContent='正在读取原生历史 K 线…';more.disabled=true;
  if(!append){bars=[];cursor=null;chart.replaceChildren();more.hidden=true;}
  const search=new URLSearchParams({selection_id:selected,contract_id:contract,history_date:(form.elements.namedItem('history_date') as HTMLInputElement).value,timeframe:(form.elements.namedItem('timeframe') as HTMLSelectElement).value});if(append&&cursor)search.set('cursor',cursor);
  try{const page=await request<Row>('/imports/'+encodeURIComponent(String(item.import_id))+'/market/history?'+search,reading.signal);if(reading.signal.aborted||signal.aborted||!dialog.open||panel?.dataset.object!==item.import_id)return;
   bars=page.coverage==='UNAVAILABLE'?[]:append?[...bars,...rows(page.bars)]:rows(page.bars);cursor=page.coverage==='UNAVAILABLE'?null:typeof page.next_cursor==='string'?page.next_cursor:null;
   chart.innerHTML=priceChart([],[],esc,[],bars,3000,chart.clientWidth);
   const coverage=page.coverage==='COMPLETE'?'原生源声明完整覆盖':page.coverage==='PARTIAL'?'原生源声明部分覆盖':page.coverage==='UNAVAILABLE'?'原生历史不可用；数据权限或覆盖范围尚未满足':'原生历史覆盖范围未知';
   const data=bars.length?`原生成交 ${bars.length} 根 · ${String(page.time_from)} — ${String(page.time_to)}`:'该时段暂无原生成交数据';
   status.textContent=`${data} · ${coverage} · ${page.complete===true?'当前原生分页已完成':page.complete===false?'原生分页尚未完成':'分页完成状态未知'} · ${cursor?'仍有下一页':'当前游标已耗尽；不等于数据全覆盖'}`;more.hidden=!cursor;
  }catch(error){if(!reading.signal.aborted&&!signal.aborted){
   bars=[];cursor=null;chart.replaceChildren();more.hidden=true;
   const guidance:Record<string,string>={
    CHART_WINDOW_INVALID:'所选纽约日期尚未开始交易。请选择已经开盘的历史日期，再点击“读取历史”。',
    CONTRACT_QUALIFICATION_REQUIRED:'本地原生合约资格需要更新。请关闭图表，等待自动复核更新；复核完成后再次打开合约图，读取历史。',
    IMPORT_CHART_REVIEW_REQUIRED:'此合约尚无可用的本地精确复核。请关闭图表，等待自动复核更新；完成后再读历史。',
    CONTRACT_BINDING_CHANGED:'留存的原生合约映射已变化。请关闭图表并等待自动复核完成后，再读历史。',
    EXECUTION_TARGET_CHANGED:'当前账户或连接已变化。请关闭图表，核对当前连接账户并等待自动复核完成后，再读历史。',
   };
   status.textContent=error instanceof ApiError&&guidance[error.code] || (error instanceof Error?error.message:'历史暂时无法读取，请点击读取历史重试。')+' 历史读取仍需当前精确合约资格；若资格已过期，请关闭图表，等待自动复核完成后再读取。';
  }}
  finally{if(requestController===reading)more.disabled=false;}
 }
 form.addEventListener('submit',event=>{event.preventDefault();void load();},{signal});more.addEventListener('click',()=>void load(true),{signal});
 panel.querySelectorAll<HTMLButtonElement>('[data-import-chart]').forEach(button=>button.addEventListener('click',()=>{
  opener=button;selected=button.dataset.selection!;contract=button.dataset.importChart!;dialog.querySelector('h2')!.textContent=button.textContent+' · 原生 K 线';dialog.querySelector('.contract-chart-context')!.textContent='已复核精确合约 · 历史数据仅供研究';dialog.showModal();void load();
 },{signal}));
 const stop=()=>{requestController?.abort();opener?.focus();};dialog.querySelectorAll('[data-close-contract-chart]').forEach(button=>button.addEventListener('click',()=>{dialog.close();stop();},{signal}));dialog.addEventListener('close',stop,{signal});
 signal.addEventListener('abort',()=>{requestController?.abort();dialog.close();dialog.remove();},{once:true});
}
