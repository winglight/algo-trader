import {optionLabel} from './contract-labels';
import {request} from './api';
type Row=Record<string,unknown>;
const object=(v:unknown):Row=>v && typeof v==='object'?v as Row:{};
const rows=(v:unknown):Row[]=>Array.isArray(v)?v.map(object):[];
const state:Record<string,string>={RECEIVED:'待本地复核',REVIEW_PENDING:'复核中',REVIEWED:'本地复核完成',ACCEPTED:'已创建本地草案',BLOCKED:'不能接受'};
export const importStateLabel=(value:unknown)=>state[String(value)] || String(value);
const structures:Record<string,string>={LONG_CALL:'买入看涨',LONG_PUT:'买入看跌',CALL_DEBIT_VERTICAL:'牛市看涨借记价差',PUT_DEBIT_VERTICAL:'熊市看跌借记价差',CALL_CREDIT_VERTICAL:'熊市看涨信用价差',PUT_CREDIT_VERTICAL:'牛市看跌信用价差',IRON_CONDOR:'铁鹰式',IRON_BUTTERFLY:'铁蝶式',CALL_BUTTERFLY:'看涨蝶式',LONG_STRADDLE:'买入跨式',LONG_STRANGLE:'买入宽跨式'};
const date=(v:unknown)=>v?new Date(typeof v==='number'?v:String(v)).toLocaleString('zh-CN'):'—';
export const importStages=()=>`<div class="import-stages"><div><b>01 接收组合定义</b><small>版本 / 摘要 / 来源用途</small></div><div><b>02 逐腿独立复核</b><small>精确合约 / 当前数据 / 时效</small></div><div><b>03 只建立草案</b><small>稍后确认，再等待条件</small></div></div>`;
export function receivedCards(items:Row[],esc:(v:unknown)=>string){return `<h3>本地收到的组合包 ${items.length}</h3>${items.map(item=>`<button class="received-packet" data-detail="${esc(item.import_id)}" data-path="imports"><b>${esc(item.underlying)} · ${esc(item.selection_count)} 个组合</b><span>${esc(state[String(item.status)] || item.status)}</span><small>${esc(date(item.created_at))}</small><small>${esc(item.bundle_id)}</small></button>`).join('') || '<p class="empty">先从云端组合卡片导入。</p>'}`;}
export function importReview(item:Row,esc:(v:unknown)=>string){
  const bundle=object(item.bundle),review=object(item.review);
  return `<header class="import-review-head"><div><h3>${esc(state[String(item.status)] || item.status)}</h3><small>${esc(item.import_id)} · 摘要 ${esc(String(bundle.payload_hash || '').slice(0,14))}…</small></div></header><div class="import-review-body"><div class="import-sourcebar"><div><label>云端生成</label><b>${esc(typeof bundle.iat==='number'?date(bundle.iat*1000):undefined)}</b></div><span>→</span><div><label>本地复核时间</label><b>${esc(date(review.reviewed_at ?? review.created_at))}</b></div><div><label>交付权限</label><b>研究组合定义</b><small>不含订单或开始许可</small></div></div>${rows(bundle.selections).map(selection=>{
    const result=rows(review.items).find(value=>value.selection_id===selection.selection_id),quotes=rows(object(result?.quotes).quotes),bindings=rows(result?.bindings);
    return `<article class="import-review-item"><div class="card-title"><div><h2>${esc(selection.underlying)} · ${esc(structures[String(selection.structure)] || selection.structure)}</h2><small>${esc(selection.selection_id)}</small></div><span class="badge">${esc(result?state[String(result.status)] || result.status:'待本地复核')}</span></div><div class="table-wrap"><table aria-label="逐腿独立复核"><thead><tr><th>精确合约身份</th><th>比例</th><th>云端 Bid / Ask</th><th>本地 Bid / Ask</th><th>本地映射</th></tr></thead><tbody>${rows(selection.legs).map(leg=>{
      const contract=object(leg.contract),binding=bindings.find(v=>v.canonical_id===contract.contract_id || v.contract_id===contract.contract_id),quote=quotes.find(v=>v.canonical_id===contract.contract_id || v.contract_id===contract.contract_id);
      return `<tr><td><b>${esc(optionLabel(contract))} · ${esc(contract.expiry)}</b><small>${esc(contract.settlement)} · ×${esc(contract.multiplier)} ${esc(contract.currency)}</small></td><td>${esc(leg.ratio)}</td><td data-cloud-leg="${esc(contract.contract_id)}">— / —</td><td>${esc(quote?.bid)} / ${esc(quote?.ask)}</td><td>${binding?'<span class="badge green">精确匹配</span>':'待复核'}</td></tr>`;
    }).join('')}</tbody></table></div><div class="import-price-diff" data-import-prices="${esc(selection.selection_id)}"><span>云端净参考价 <b>—</b></span><span>本地复核净参考价 <b>—</b></span><span>差异 <b>—</b></span></div><p class="import-target">用户目标 ${esc(date(selection.target_at))}</p>${Array.isArray(result?.reason_codes)&&result.reason_codes.length?`<div class="notice">${result.reason_codes.map(esc).join(' · ')}</div>`:''}</article>`;
  }).join('')}<details class="technical-details"><summary>组合包版本与有效期</summary><dl><div><dt>签发方</dt><dd>${esc(bundle.iss)}</dd></div><div><dt>环境</dt><dd>${esc(bundle.environment)}</dd></div><div><dt>有效期</dt><dd>${esc(typeof bundle.exp==='number'?date(bundle.exp*1000):undefined)}</dd></div><div><dt>复核版本</dt><dd>${esc(review.review_version)}</dd></div></dl></details></div>`;
}

export async function loadCloudReference(item:Row,signal:AbortSignal,esc:(v:unknown)=>string){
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
  }catch(error){if(!signal.aborted && document.querySelector('#detail')?.getAttribute('data-object')===item.import_id){
    const note=document.createElement('p');note.className='notice';note.textContent='云端冻结报价暂未读取：'+(error instanceof Error?error.message:'读取失败');document.querySelector('.import-review-body')?.append(note);
  }}
}
