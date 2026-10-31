import {ApiError,request} from './api';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];

export function feeReview(host:HTMLElement,basketId:string,fill:Row,signal:AbortSignal,esc:(value:unknown)=>string,description:string){
  const controller=new AbortController();
  signal.addEventListener('abort',()=>controller.abort(),{once:true});
  const active=()=>!controller.signal.aborted && host.isConnected && !host.hidden;
  const path='/baskets/'+encodeURIComponent(basketId)+'/fees';
  let page:Row|null=null,loading=false,busy=false,selected:Row|null=null;
  host.hidden=false;
  function render(message=''){
    if(!active())return;
    const fees=rows(page?.fees);
    host.innerHTML=`<div class="card-title"><h3>将账户费用归属到此成交</h3><button id="close-fee-review">关闭费用归属</button></div><p class="section-note">${description} · ${esc(fill.side==='BUY'?'买入':'卖出')} ${esc(fill.contracts)} 张 · ${esc(fill.effective_at)}</p>
      <p class="section-note">仅选择核对后属于此成交的账户费用。金额沿用券商原记录，负数表示退款；人工归属仍为暂计费用。</p>
      ${message?`<p class="notice error" role="alert">${esc(message)}</p>`:''}
      ${loading?'<p class="section-note">正在读取待归属费用…</p>':fees.length?`<div class="table-wrap"><table><thead><tr><th>选择</th><th>费用 / 退款 USD</th><th>来源 / 类型</th><th>原生日期 / 时刻</th></tr></thead><tbody>${fees.map((item,index)=>{const fee=row(item.fee);return `<tr><td><input type="radio" name="pending-fee" aria-label="选择费用 ${index+1}" value="${index}" ${selected?.fee_key===item.fee_key?'checked':''}></td><td>${esc(fee.fee_cash)}</td><td>${esc(fee.source)}<small>${esc(fee.fee_subtype)}</small><details class="order-identity"><summary>费用来源记录</summary><p>${esc(fee.activity_id)}</p><p>${esc(fee.raw_ref)}</p></details></td><td>${esc(fee.effective_at ?? fee.effective_date)}</td></tr>`;}).join('')}</tbody></table></div>
      <form id="fee-review-form"><label>归属依据<input name="fee-reason" maxlength="1000" required placeholder="说明费用与此成交的对应依据"></label><button class="primary" ${!selected?'disabled':''}>确认归属此费用</button></form>`:'<p class="section-note">当前页没有待归属账户费用。</p>'}
      <div id="fee-review-result" role="status"></div><footer><span>成交当前费用修订 ${esc(fill.fee_revision ?? 0)}</span><div><button id="refresh-pending-fees" ${loading?'disabled':''}>重新读取费用</button>${page?.has_more?'<button id="next-pending-fees">下一页费用</button>':''}</div></footer>`;
    host.querySelector('#close-fee-review')?.addEventListener('click',()=>{controller.abort();host.hidden=true;});
    host.querySelector('#refresh-pending-fees')?.addEventListener('click',()=>void load(0));
    host.querySelector('#next-pending-fees')?.addEventListener('click',()=>void load(Number(page?.next_cursor)));
    host.querySelectorAll<HTMLInputElement>('[name="pending-fee"]').forEach(input=>input.addEventListener('change',()=>{
      selected=fees[Number(input.value)];host.querySelector<HTMLButtonElement>('#fee-review-form button')!.disabled=false;
    }));
    host.querySelector('#fee-review-form')?.addEventListener('submit',event=>{event.preventDefault();if(busy||!selected)return;
      const reason=host.querySelector<HTMLInputElement>('[name="fee-reason"]')!.value.trim();if(!reason)return;
      const body={fee_key:selected.fee_key,fee_hash:selected.fee_hash,fill_id:fill.fill_id,expected_fee_revision:fill.fee_revision ?? 0,reason};
      busy=true;host.querySelectorAll<HTMLInputElement|HTMLButtonElement>('button,input').forEach(input=>input.disabled=true);
      void request<Row>(path+'/allocate',controller.signal,body).then(receipt=>{
        if(!active())return;const revision=row(receipt.revision);
        host.querySelector('#fee-review-result')!.innerHTML=`<p class="notice">费用归属已保存 · 暂计费用 ${esc(revision.fee_cash)} USD · 修订 ${esc(revision.revision)}。刷新成交视图可查看当前费用。</p>`;
      }).catch(error=>{if(active())host.querySelector('#fee-review-result')!.textContent=error instanceof ApiError && error.status===409?'归属或费用版本已变化，请关闭此面板并刷新成交视图后重新核对。':(error instanceof Error?error.message:'请求结果未知，请刷新成交视图核对。');
      }).finally(()=>{busy=false;if(active())host.querySelector<HTMLButtonElement>('#close-fee-review')!.disabled=false;});
    });
  }
  async function load(cursor:number){
    if(loading||busy)return;loading=true;selected=null;render();
    try{const result=await request<Row>(path+'/pending?cursor='+cursor+'&limit=50&fill_id='+encodeURIComponent(String(fill.fill_id)),controller.signal);if(!active())return;page=result;loading=false;render();}
    catch(error){if(active()){loading=false;page=null;render(error instanceof Error?error.message:'费用读取失败。');}}
  }
  void load(0);
  return ()=>{controller.abort();host.hidden=true;};
}

