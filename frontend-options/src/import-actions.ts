import {request} from './api';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
export function importActions(item:Row,esc:(value:unknown)=>string){
  const review=row(item.review),available=rows(review.items).filter(value=>value.status==='REVIEWED');
  const canAccept=item.status==='REVIEWED' && available.length>0 && Date.parse(String(review.expires_at))>Date.now();
  return `<section class="actions"><h3>本地账户与独立复核</h3><button type="button" id="read-context">读取当前已连接账户</button><div id="review-context"></div><button type="button" id="review-import" disabled>重新获取本地数据并复核</button>
    ${item.status==='REVIEW_PENDING'?'<p role="status">正在复核，完成后自动更新。</p>':''}
    ${item.review?`<div>${available.map(value=>`<input type="checkbox" name="selection_id" value="${esc(value.selection_id)}" checked hidden>`).join('')}</div><label class="check"><input type="checkbox" id="accept-ack" ${canAccept?'':'disabled'}>我已检查逐腿身份、数据差异及观点期限；只创建本地草案，所有新组合默认需人工开始。</label><button id="accept-import" disabled>接受符合项并创建本地草案</button><p>复核有效期：${esc(review.expires_at)}</p>`:''}<div id="import-result" role="status"></div>${row(item.last_receipt).receipt_id?`<section class="import-receipt"><h3>本地留存回执</h3><p>回执版本 ${esc(row(item.last_receipt).revision)} · ${esc(row(item.last_receipt).receipt_id)}</p><p>结果状态：${[...new Set(rows(row(item.last_receipt).results).map(result=>String(result.status ?? '未知')))].map(esc).join('、') || '未知'}</p><button type="button" id="export-import-receipt">导出留存回执 JSON</button><p class="section-note">导出当前留存版本，以回执内容的逐项状态为准；复核回执不等于接受回执。不重新复核或接受组合，也不改变 Studio 的接收确认。</p></section>`:''}</section>`;
}
export function bindImportActions(item:Row,signal:AbortSignal,esc:(value:unknown)=>string,onRefresh:()=>Promise<void>,onError:(error:unknown)=>void){
  let context:unknown=item.context, busy=false;
  const active=()=>!signal.aborted && !document.querySelector<HTMLElement>('#detail')?.hidden && document.querySelector('#detail')?.getAttribute('data-object')===item.import_id;
  const controls=()=>Array.from(document.querySelectorAll<HTMLButtonElement>('#detail .actions button'));
  const showContext=()=>{const value=row(context);document.querySelector('#review-context')!.textContent=`${value.broker} · ${value.environment} · ${value.account_id} · ${value.profile_id} / ${value.expected_generation}`;document.querySelector<HTMLButtonElement>('#review-import')!.disabled=false;};
  const execute=async(action:()=>Promise<void>)=>{if(busy)return;busy=true;const prior=controls().map(button=>[button,button.disabled] as const);prior.forEach(([button])=>button.disabled=true);
    try{await action();}catch(error){if(active())onError(error);}finally{busy=false;if(active()){prior.forEach(([button,disabled])=>button.disabled=disabled);if(context)document.querySelector<HTMLButtonElement>('#review-import')!.disabled=false;}}};
  document.querySelector('#export-import-receipt')?.addEventListener('click',()=>{
    if(!active())return;
    const receipt=row(item.last_receipt);if(!receipt.receipt_id)return;
    const link=document.createElement('a'),url=URL.createObjectURL(new Blob([JSON.stringify(receipt,null,2)+'\n'],{type:'application/json'}));
    link.href=url;link.download=String(receipt.receipt_id).replace(/[^a-zA-Z0-9_-]/g,'_')+'.json';link.click();URL.revokeObjectURL(url);
  },{signal});
  if(context)showContext();
  document.querySelector('#read-context')?.addEventListener('click',()=>void execute(async()=>{
    const current=await request<Row>('/execution-context',signal);if(!active())return;
    if(item.context && (['broker','environment','account_id','profile_id'].some(key=>row(item.context)[key]!==row(current.execution_target)[key]) || Number(row(current.execution_target).expected_generation)<Number(row(item.context).expected_generation)))throw new Error('当前账户与已绑定账户不同，请在主界面恢复原账户后复核。');
    context=current.execution_target;showContext();
  }));
  document.querySelector('#review-import')?.addEventListener('click',()=>void execute(async()=>{
    if(!context)throw new Error('请先读取当前已连接账户。');
    await request('/imports/'+encodeURIComponent(String(item.import_id))+'/review',signal,{context,expected_version:item.resource_version});
    if(active())await onRefresh();
  }));
  document.querySelector('#accept-ack')?.addEventListener('change',event=>{document.querySelector<HTMLButtonElement>('#accept-import')!.disabled=!(event.target as HTMLInputElement).checked;});
  document.querySelector('#accept-import')?.addEventListener('click',()=>void execute(async()=>{
    if(!document.querySelector<HTMLInputElement>('#accept-ack')?.checked)throw new Error('请先检查逐腿身份、报价和有效期。');
    const review=row(item.review),itemIds=Array.from(document.querySelectorAll<HTMLInputElement>('input[name="selection_id"]:checked')).map(input=>input.value);
    if(!itemIds.length)throw new Error('请选择已通过复核的方案。');
    if(Date.parse(String(review.expires_at))<=Date.now())throw new Error('复核已过期，请重新复核。');
    const receipt=await request<Row>('/imports/'+encodeURIComponent(String(item.import_id))+'/accept',signal,{context:item.context,expected_version:item.resource_version,review_version:review.review_version,review_hash:review.review_hash,item_ids:itemIds});
    if(active()){await onRefresh();if(!active())return;document.querySelector('#import-result')!.innerHTML=rows(receipt.results).map(value=>value.basket_id?`<p><a data-nav href="/options/baskets/${esc(encodeURIComponent(String(value.basket_id)))}">打开交易草案 ${esc(value.basket_id)}</a></p>`:`<p>${esc(value.selection_id)}：${esc(Array.isArray(value.reason_codes)?value.reason_codes.join('、'):value.status)}</p>`).join('');}
  }));
}
