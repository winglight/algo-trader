import {request} from './api';

type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value&&typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
type Escape=(value:unknown)=>string;
const kinds:Record<string,string>={ASSIGNMENT:'被指派',EXERCISE:'行权',EXPIRATION:'到期'};

export function bindLifecycleReview(content:HTMLElement,base:string,signal:AbortSignal,esc:Escape,contract:Escape){
  let controller=new AbortController(),revision=0;
  signal.addEventListener('abort',()=>controller.abort(),{once:true});
  const area=content.querySelector<HTMLElement>('#lifecycle-review')!;
  const active=(version:number)=>!signal.aborted&&revision===version&&area.isConnected&&!area.hidden;
  const close=()=>{controller.abort();revision++;area.hidden=true;};
  content.querySelectorAll<HTMLButtonElement>('[data-review-lifecycle]').forEach(button=>button.addEventListener('click',async()=>{
    controller.abort();controller=new AbortController();const version=++revision;
    area.hidden=false;area.innerHTML='<div class="card-title"><h3>复核生命周期归属</h3><button>关闭归属复核</button></div><p>正在读取当前原生事件与可归属 Lot…</p>';
    area.querySelector('button')!.addEventListener('click',close);
    try {
      const value=await request<Row>(base+'/lifecycle-review?'+new URLSearchParams({event_ref:button.dataset.reviewLifecycle!}),controller.signal);
      if(!active(version))return;
      const event=row(value.event),lots=rows(value.lots);
      area.innerHTML=`<div class="card-title"><h3>复核生命周期归属</h3><button id="close-lifecycle-review">关闭归属复核</button></div>
        <p>${kinds[String(event.kind)]||esc(event.kind)} · 修订 ${esc(event.revision)}${event.correction_of_revision!=null?' · 更正 '+esc(event.correction_of_revision):''} · ${esc(event.effective_at??event.effective_date)}${event.effective_at?'':' · 仅日期'}</p>
        <p class="lifecycle-review-contract">${contract(event.contract_id)}</p><p class="notice">原生事件：期权变化 ${esc(event.signed_option_contracts_delta)} 张 · 交割 ${esc(event.delivered_shares)} 股 · 现金 ${esc(event.cash_delta)} ${esc(event.currency)}。这些数量尚未确定归属。</p>
        <p class="section-note">账户观察 ${esc(value.account_as_of)}。${value.previous_event_ref?'本次替换上一版已归属结果，请按本版完整数量重新选择。':'请根据实际证据选择归属 Lot，未选择的 Lot 不参与分配。'}${event.signed_option_contracts_delta===0?'当前版本撤销原归属，不选择 Lot。':''}</p>
        ${lots.length?`<div class="table-wrap"><table class="reconciliation-table"><thead><tr><th>组合 / 轮次 / Lot</th><th>本事件归属前张数</th><th>平仓预留</th><th>可归属</th><th>本次选择张数</th></tr></thead><tbody>${lots.map((lot,index)=>`<tr>
          <td>${esc(lot.basket_id)}<small>${esc(lot.round_id)}</small><small>${esc(lot.lot_id)}</small></td>
          <td>${esc(lot.signed_remaining_contracts)}</td><td>${esc(lot.reserved_close_contracts)}</td><td>${esc(lot.available_contracts)}</td>
          <td><input type="number" min="0" max="${esc(lot.available_contracts)}" step="1" value="0" data-lifecycle-choice="${index}" aria-label="归属 ${esc(lot.lot_id)} 张数" ${!value.can_allocate||!lot.available_contracts||event.signed_option_contracts_delta===0?'disabled':''}></td></tr>`).join('')}</tbody></table></div>`:''}
        <p id="lifecycle-choice-total" class="section-note"></p>
        ${Array.isArray(value.reasons)&&value.reasons.length?`<p class="notice">${value.reasons.map(esc).join('、')}</p>`:''}
        <form id="lifecycle-review-form"><label>归属依据<input name="lifecycle-reason" required maxlength="1000" placeholder="核对原生事件与本地成交归属的依据"></label>
          <button class="primary" type="submit" disabled>确认归属本版事件</button></form><div id="lifecycle-review-result" role="status"></div>
        <p class="section-note">只改变生命周期归属，不下单。交割股票继续进入复核，不代表已完成股票退出。</p>`;
      area.querySelector('#close-lifecycle-review')!.addEventListener('click',close);
      const form=area.querySelector<HTMLFormElement>('form')!,submit=form.querySelector<HTMLButtonElement>('button')!;
      const result=area.querySelector<HTMLElement>('#lifecycle-review-result')!;
      let sent=false,controlId:string|undefined;
      const choices=()=>Array.from(area.querySelectorAll<HTMLInputElement>('[data-lifecycle-choice]')).map(input=>({input,lot:lots[Number(input.dataset.lifecycleChoice)]}));
      const validChoices=()=>choices().every(({input,lot})=>Number.isSafeInteger(input.valueAsNumber)&&input.valueAsNumber>=0&&input.valueAsNumber<=Number(lot.available_contracts));
      const total=()=>choices().reduce((sum,{input})=>sum+(Number.isSafeInteger(input.valueAsNumber)?BigInt(input.valueAsNumber):0n),0n);
      const required=BigInt(Math.abs(Number(event.signed_option_contracts_delta)));
      const update=()=>{
        area.querySelector('#lifecycle-choice-total')!.textContent=`已选 ${total()} 张 / 需要 ${required} 张`;
        submit.disabled=sent||!value.can_allocate||!validChoices()||total()!==required||!String(new FormData(form).get('lifecycle-reason')??'').trim();
      };
      area.querySelectorAll('input').forEach(input=>input.addEventListener('input',update));update();
      const readReceipt=async()=>{
        if(!controlId)return;
        const data=await request<Row>('/controls/'+encodeURIComponent(controlId),controller.signal);
        if(!active(version))return;
        if(data.phase==='SUCCEEDED'){
          const receipt=row(data.result);
          result.innerHTML=`<p>生命周期归属已保存 · 修订 ${esc(row(receipt.event).revision)} · ${receipt.review_required?'交割需复核':'已记录归属'}</p><details class="order-identity"><summary>归属回执与来源</summary><pre class="audit-json">${esc(JSON.stringify(receipt,null,2))}</pre></details>`;
        }else{
          result.innerHTML=`<p>${data.phase==='FAILED'?'归属未完成，请刷新并重新复核。':'归属处理中，使用原指令继续核对结果。'} ${Array.isArray(data.reasons)?data.reasons.map(esc).join('、'):''}</p><button id="read-lifecycle-result">读取归属结果</button>`;
          result.querySelector('button')!.addEventListener('click',()=>void readReceipt().catch(error=>{if(active(version))result.insertAdjacentHTML('afterbegin',`<p role="alert">${esc(error.message)}</p>`);}));
        }
      };
      form.addEventListener('submit',async e=>{
        e.preventDefault();update();if(submit.disabled)return;sent=true;update();
        form.querySelectorAll<HTMLInputElement>('input').forEach(input=>input.disabled=true);
        area.querySelectorAll<HTMLInputElement>('[data-lifecycle-choice]').forEach(input=>input.disabled=true);
        try {
          const allocations=choices().filter(({input})=>input.valueAsNumber>0).map(({input,lot})=>({lot_id:lot.lot_id,contracts:input.valueAsNumber}));
          const accepted=await request<Row>(base+'/lifecycle-review/allocate',controller.signal,{context:value.context,expected_version:value.resource_version,
            event_ref:event.event_ref,previous_event_ref:value.previous_event_ref,review_hash:value.review_hash,allocations,
            reason:String((form.elements.namedItem('lifecycle-reason') as HTMLInputElement).value).trim()});
          if(!active(version))return;controlId=String(accepted.resource_id);await readReceipt();
        }catch(error){
          if(active(version))result.innerHTML=`<p role="alert">${esc(error instanceof Error?error.message:'归属结果未知，请核对当前事实。')}</p><p>请先刷新对账与生命周期回执；原指令保留，不更换命令自动重试。</p>`;
        }
      });
    }catch(error){
      if(!active(version))return;
      area.insertAdjacentHTML('beforeend',`<p role="alert">${esc(error instanceof Error?error.message:'复核读取未完成。')}</p>`);
    }
  }));
}
