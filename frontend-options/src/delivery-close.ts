import {request} from './api';

type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
type Escape=(value:unknown)=>string;

export function bindDeliveryClose(content:HTMLElement,base:string,page:Row,lots:Row[],signal:AbortSignal,esc:Escape){
  const area=content.querySelector<HTMLElement>('#delivery-close')!;
  let controller=new AbortController(),version=0;
  const active=(current:number)=>!signal.aborted&&current===version&&area.isConnected&&!area.hidden&&!document.hidden;
  const close=()=>{controller.abort();version++;area.hidden=true;};
  signal.addEventListener('abort',close,{once:true});
  document.addEventListener('visibilitychange',()=>{if(document.hidden)close();},{signal});
  content.querySelectorAll<HTMLButtonElement>('[data-close-delivery]').forEach(button=>button.addEventListener('click',()=>{
    close();controller=new AbortController();const current=++version;
    const lot=lots.find(item=>item.lot_id===button.dataset.closeDelivery);
    if(!lot||!Number.isSafeInteger(lot.available_shares)||Number(lot.available_shares)<=0)return;
    const action=Number(lot.signed_delivered_shares)>0?'卖出平仓':'买回平仓';
    area.hidden=false;
    area.innerHTML=`<div class="card-title"><h3>退出指定交割 Lot</h3><button id="close-delivery-form">关闭</button></div>
      <p>${esc(lot.underlying)} · ${action} · 可退出 ${esc(lot.available_shares)} 股</p>
      <p class="section-note">仅分配到当前交割 Lot。提交后以实际成交更新股数，未成交部分继续保留。</p>
      <form id="delivery-close-form"><div class="form-grid">
        <label>退出股数<input name="quantity" type="number" min="1" max="${esc(lot.available_shares)}" step="1" value="${esc(lot.available_shares)}" required></label>
        <label>股票限价 USD<input name="limit" inputmode="decimal" type="number" min="0.00000001" step="any" required></label>
        <label>退出依据<input name="reason" maxlength="1000" required></label></div>
        <button class="primary" type="submit">确认${action}指定股数</button></form>
      <div id="delivery-close-result" role="status"></div>`;
    area.querySelector('#close-delivery-form')!.addEventListener('click',close);
    const form=area.querySelector<HTMLFormElement>('form')!,submit=form.querySelector<HTMLButtonElement>('button')!;
    const result=area.querySelector<HTMLElement>('#delivery-close-result')!;
    let sent=false,controlId:string|undefined;
    const readResult=async()=>{
      if(!controlId||!active(current))return;
      const control=await request<Row>('/controls/'+encodeURIComponent(controlId),controller.signal);
      if(!active(current))return;
      const receipt=row(control.result);
      result.innerHTML=`<p>${control.phase==='SUCCEEDED'?'股票退出已核对成交':control.phase==='FAILED'?'退出未完成':'股票退出处理中'}
        ${receipt.order_id?' · 委托 '+esc(receipt.order_id):''}</p>
        ${control.result?`<p>已核对成交 ${esc(receipt.closed_shares)} 股 · 仍预留 ${esc(receipt.reserved_shares)} 股</p>`:''}
        ${Array.isArray(control.reasons)&&control.reasons.length?`<p class="notice">${control.reasons.map(esc).join('、')}</p>`:''}
        <button id="read-delivery-result">读取退出结果</button>
        <details class="order-identity"><summary>退出回执</summary><pre>${esc(JSON.stringify(control.result??{},null,2))}</pre></details>`;
      result.querySelector('button')!.addEventListener('click',()=>void readResult().catch(error=>{
        if(active(current))result.insertAdjacentHTML('afterbegin',`<p role="alert">${esc(error.message)}</p>`);
      }));
    };
    form.addEventListener('submit',async event=>{
      event.preventDefault();if(sent||!active(current)||!form.reportValidity())return;
      const data=new FormData(form),quantity=Number(data.get('quantity')),limit=String(data.get('limit')??'').trim(),reason=String(data.get('reason')??'').trim();
      if(!Number.isSafeInteger(quantity)||quantity<1||quantity>Number(lot.available_shares)||!reason)return;
      sent=true;submit.disabled=true;form.querySelectorAll('input').forEach(input=>input.disabled=true);
      try{
        const accepted=await request<Row>(base+'/delivery-close',controller.signal,{context:page.execution_target,
          expected_version:page.resource_version,lot_id:lot.lot_id,event_ref:lot.event_ref,quantity,limit_price:limit,reason});
        if(!active(current))return;controlId=String(accepted.resource_id);await readResult();
      }catch(error){
        if(active(current))result.innerHTML=`<p role="alert">${esc(error instanceof Error?error.message:'退出结果未知，请查询原指令。')}</p>
          <p>刷新原委托及交割 Lot 核对结果。</p>`;
      }
    });
  }));
}
