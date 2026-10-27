import {ApiError,request} from './api';
import {importReasonText} from './import-reasons';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
export function importActions(item:Row,esc:(value:unknown)=>string){
  if(item.status==='ACCEPTED')return '';
  const review=row(item.review),available=rows(review.items).filter(value=>value.status==='REVIEWED');
  const canAccept=item.status==='REVIEWED' && available.length>0 && Date.parse(String(review.expires_at))>Date.now();
  return `<section class="actions"><h3>组合定义复核</h3><div id="review-context" role="status"></div><p id="review-sync" class="section-note" role="status">组合定义自动复核，结果由后端推送更新。</p>
    ${item.status==='REVIEW_PENDING'?'<p role="status">正在复核，完成后自动更新。</p>':''}
    ${item.review?`<div>${available.map(value=>`<input type="checkbox" name="selection_id" value="${esc(value.selection_id)}" checked hidden>`).join('')}</div><label class="check"><input type="checkbox" id="accept-ack" ${canAccept?'':'disabled'}>我已检查组合逐腿定义及观点期限；只创建本地草案，所有新组合默认需人工开始。</label><button id="accept-import" disabled>接受符合项并创建本地草案</button><p>复核有效期：${esc(review.expires_at)}</p>`:''}<div id="import-result" role="status"></div></section>`;
}
export function bindImportActions(item:Row,signal:AbortSignal,esc:(value:unknown)=>string,onRefresh:()=>Promise<void>,onError:(error:unknown)=>void){
  if(item.status==='ACCEPTED')return;
  let busy=false,syncing=true;
  let timer:ReturnType<typeof setTimeout>|undefined,deferredSync:boolean|undefined;
  signal.addEventListener('abort',()=>clearTimeout(timer),{once:true});
  const active=()=>!signal.aborted && !document.querySelector<HTMLElement>('#detail')?.hidden && document.querySelector('#detail')?.getAttribute('data-object')===item.import_id;
  const controls=()=>Array.from(document.querySelectorAll<HTMLButtonElement>('#detail .actions button'));
  const quoteButtons=()=>Array.from(document.querySelectorAll<HTMLButtonElement>('#detail [data-import-retry-quotes]'));

  const execute=async(action:()=>Promise<void>)=>{if(busy)return;busy=true;const prior=controls().map(button=>[button,button.disabled] as const);prior.forEach(([button])=>button.disabled=true);
    try{await action();}catch(error){if(active())onError(error);}finally{busy=false;if(active()){prior.forEach(([button,disabled])=>button.disabled=disabled);if(deferredSync!==undefined){const force=deferredSync;deferredSync=undefined;void sync(force);}}}};
  document.querySelector('#review-context')!.textContent='研究组合与券商无关，可直接创建本地草案。';
  const syncStatus=(message:string)=>{if(active())document.querySelector('#review-sync')!.textContent=message;};
  const sync=async(force=false)=>{
    if(!active())return;
    if(busy){deferredSync=force;return;}
    syncing=true;
    quoteButtons().forEach(button=>button.disabled=true);
    const ack=document.querySelector<HTMLInputElement>('#accept-ack');if(ack){ack.checked=false;ack.disabled=true;}
    const accept=document.querySelector<HTMLButtonElement>('#accept-import');if(accept)accept.disabled=true;
    try{
      const review=row(item.review),bundle=row(item.bundle),expires=Date.parse(String(review.expires_at));
      if(typeof bundle.exp==='number' && bundle.exp*1000<=Date.now()){syncStatus('组合包已过期，无法接受为新草案。');return;}
      if(item.status==='REVIEW_PENDING'){syncStatus('正在自动复核，完成后由后端推送更新。');return;}
      if(item.status==='BLOCKED'){syncStatus('组合包已阻断，请检查逐项原因。');return;}
      if(force||item.status==='RECEIVED'||rows(review.items).some(value=>value.status==='BLOCKED')||!Number.isFinite(expires)||expires<=Date.now()){
        syncStatus('正在复核组合定义…');
        await request('/imports/'+encodeURIComponent(String(item.import_id))+'/review',signal,{expected_version:item.resource_version});
        if(active())await onRefresh();return;
      }
      syncing=false;if(ack)ack.disabled=!rows(review.items).some(value=>value.status==='REVIEWED');
      quoteButtons().forEach(button=>button.disabled=false);
      syncStatus('组合定义已复核，可创建本地草案；券商结果在实际交易时返回。');
      timer=setTimeout(()=>void sync(),Math.max(1,expires-Date.now()+25));
    }catch(error){if(active()){
      if(error instanceof ApiError && error.code==='RESOURCE_VERSION_CONFLICT'){await onRefresh();return;}
      syncStatus('自动同步暂未完成，请重试：'+(error instanceof Error?error.message:'连接暂不可用'));
      const retry=document.createElement('button');retry.type='button';retry.textContent='重试复核';
      retry.addEventListener('click',()=>{retry.remove();void sync(force);},{signal});
      document.querySelector('#review-sync')!.append(retry);
    }}
  };
  quoteButtons().forEach(button=>button.addEventListener('click',()=>{
    if(!syncing&&!busy)void sync(true);
  },{signal}));
  void sync();
  document.querySelector('#accept-ack')?.addEventListener('change',event=>{document.querySelector<HTMLButtonElement>('#accept-import')!.disabled=syncing || !(event.target as HTMLInputElement).checked;});
  document.querySelector('#accept-import')?.addEventListener('click',()=>void execute(async()=>{
    if(syncing)throw new Error('正在同步本地复核，请稍候。');
    if(!document.querySelector<HTMLInputElement>('#accept-ack')?.checked)throw new Error('请先检查组合逐腿定义和有效期。');
    const review=row(item.review),itemIds=Array.from(document.querySelectorAll<HTMLInputElement>('input[name="selection_id"]:checked')).map(input=>input.value);
    if(!itemIds.length)throw new Error('请选择已通过复核的方案。');
    if(Date.parse(String(review.expires_at))<=Date.now())throw new Error('复核已过期，正在等待自动复核更新。');
    const receipt=await request<Row>('/imports/'+encodeURIComponent(String(item.import_id))+'/accept',signal,{expected_version:item.resource_version,review_version:review.review_version,review_hash:review.review_hash,item_ids:itemIds});
    if(active()){await onRefresh();if(!active())return;document.querySelector('#import-result')!.innerHTML=rows(receipt.results).map(value=>value.basket_id?`<p><a data-nav href="/options/baskets/${esc(encodeURIComponent(String(value.basket_id)))}">打开交易草案 ${esc(value.basket_id)}</a></p>`:`<p>${esc(value.selection_id)}：${esc(Array.isArray(value.reason_codes)&&value.reason_codes.length?value.reason_codes.map(importReasonText).join('、'):'未能创建草案，请检查最新复核结果。')}</p>`).join('');}
  }));
}

