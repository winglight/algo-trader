import {optionLegIcons} from './option-leg-icons';
import {request} from './api';

type Row = Record<string, unknown>;
const row = (value: unknown): Row => value && typeof value === 'object' ? value as Row : {};
const rows = (value: unknown): Row[] => Array.isArray(value) ? value.map(row) : [];
type Escape = (value: unknown) => string;
const kinds: Record<string,string> = {ORDER_PENDING:'委托待核对',OWNERSHIP_GAP:'成交归属缺口',PROTECTION_GAP:'保护证据缺口',
  SOURCE_UNAVAILABLE:'来源不可用',SOURCE_STALE:'来源已过期',ACCOUNT_GAP:'账户证据缺口',POSITION_DIFF:'持仓差异',
  UNALLOCATED_LIFECYCLE:'生命周期待归属',NOT_PREPARED:'尚未准备',ASSIGNMENT:'被指派',EXERCISE:'行权',EXPIRATION:'到期',
  DELIVERY:'交割',CASH_ADJUSTMENT:'现金调整',CORPORATE_ACTION:'公司行动'};
const fields: Record<string,string> = {status:'状态',action:'动作',dispatch_attempted:'已尝试发送',as_of:'来源时刻',lease_expires_at:'租约到期',
  round_signed_contracts:'本轮归属张数',broker_signed_contracts:'账户 broker 张数',account_owned_signed_contracts:'账户已归属张数',
  unallocated_signed_contracts:'账户未归属张数',kind:'事件类型',revision:'修订',effective_at:'发生时刻',effective_date:'发生日期'};
const table = (head: string[], body: string[]) => `<div class="table-wrap"><table class="reconciliation-table"><thead><tr>${head.map(x=>`<th>${x}</th>`).join('')}</tr></thead><tbody>${body.join('')}</tbody></table></div>`;

export function reconciliationView(data: Row, esc: Escape, contract: Escape, fixedLegs?: unknown) {
  const sources=row(data.evidence_sources), orders=row(sources.orders), guardian=row(sources.guardian), account=row(sources.account);
  const meta=`<p>本轮冻结组合${optionLegIcons(fixedLegs)}</p><p class="section-note">Orders 查询时刻 ${esc(orders.as_of ?? '未知')} · 财务序列 ${esc(orders.financial_sequence ?? '未知')}<br>
    Guardian 状态 ${esc(guardian.state ?? '未知')} · 版本 ${esc(guardian.version ?? '未知')} · 最近评估 ${esc(guardian.last_evaluated_at ?? '未知')} · 租约到期 ${esc(guardian.lease_expires_at ?? '未知')}<br>
    Guardian 留存的 Account 观察时刻 ${esc(account.as_of ?? '未知')} · 记录时刻 ${esc(account.recorded_at ?? '未知')}</p>`;
  const body=table(['缺口 / 来源','对象与事实','原因','处理'],rows(data.items).map(item=>{
    const facts=row(item.facts);
    return `<tr><td><b>${kinds[String(item.kind)] || esc(item.kind)}</b><small>${esc(item.source)}</small></td>
      <td>${item.kind==='POSITION_DIFF'||item.kind==='UNALLOCATED_LIFECYCLE'?contract(item.identity):esc(item.identity)}
      ${Object.entries(facts).filter(([key])=>fields[key]).map(([key,value])=>`<small>${fields[key]}：${esc(value ?? '未知')}</small>`).join('')}</td>
      <td>${Array.isArray(item.reasons)?item.reasons.map(esc).join('、'):''}</td><td>${item.kind==='UNALLOCATED_LIFECYCLE'&&facts.event_ref?`<button data-review-lifecycle="${esc(facts.event_ref)}">复核归属</button>`:''}</td></tr>`;
  }));
  return meta+(rows(data.items).length?body:'<div class="empty"><h3>当前读取未列出缺口</h3><p>仍需结合来源时刻、租约和证据完整性判断。</p></div>')+
    '<section id="lifecycle-review" class="fee-review" hidden></section><p class="section-note">账户数量是该合约的账户总量；本轮数量只含本轮归属。提交未知时查询原委托，生命周期缺口需要明确归属证据。</p>';
}

export function lifecycleView(data: Row, esc: Escape, contract: Escape) {
  const body=table(['事件 / 修订','合约 / 日期','本轮归属变化','回执'],rows(data.items).map(item=>`<tr>
    <td><b>${kinds[String(item.kind)] || esc(item.kind)}</b><small>${esc(item.source)} · 修订 ${esc(item.revision)}${item.correction_of_revision!=null?' · 更正 '+esc(item.correction_of_revision):''}</small></td>
    <td>${contract(item.contract_id)}<small>${esc(item.effective_at ?? item.effective_date ?? '未知')}${item.effective_at?'':' · 仅日期'}</small></td>
    <td>期权 ${esc(item.signed_option_contracts_delta)} 张<small>交割股票 ${esc(item.delivered_shares)} 股 · 现金 ${esc(item.cash_delta)}</small>
    <small>${item.reversed?'归属已撤销':item.review_required?'交割需复核':'已记录归属'}</small></td><td><button data-lifecycle-sequence="${esc(item.sequence)}">查看归属回执</button></td></tr>`));
  return '<p class="section-note">以下为本轮已归属的历史修订回执，不能累加为当前股票持仓。日期来源不补造时刻；未归属事件请查看对账缺口。</p>'+
    (rows(data.items).length?body:`<div class="empty"><h3>本页暂无本轮归属记录</h3><p>${data.next_cursor?'可继续下一页查看。':'无记录不代表没有行权或交割事件。'}</p></div>`)+
    '<section id="lifecycle-receipt" class="fee-review" hidden></section>';
}

export function bindLifecycleDetails(content: HTMLElement, path: string, signal: AbortSignal, esc: Escape, contract: Escape) {
  let controller=new AbortController(), revision=0;
  signal.addEventListener('abort',()=>controller.abort(),{once:true});
  const area=content.querySelector<HTMLElement>('#lifecycle-receipt')!;
  content.querySelectorAll<HTMLButtonElement>('[data-lifecycle-sequence]').forEach(button=>button.addEventListener('click',async()=>{
    controller.abort();controller=new AbortController();const current=++revision;
    area.hidden=false;area.innerHTML='<p>正在读取归属回执…</p><button id="close-lifecycle-receipt">关闭归属回执</button>';
    const close=()=>{controller.abort();revision++;area.hidden=true;};
    area.querySelector('button')!.addEventListener('click',close);
    try {
      const data=await request<Row>(path+'/'+encodeURIComponent(button.dataset.lifecycleSequence!),controller.signal);
      if(signal.aborted||current!==revision||!area.isConnected)return;
      const receipt=row(data.receipt);
      area.innerHTML=`<div class="card-title"><h3>生命周期归属回执</h3><button id="close-lifecycle-receipt">关闭归属回执</button></div>
        <p>${kinds[String(receipt.kind)] || esc(receipt.kind)} · 修订 ${esc(receipt.revision)} · ${esc(receipt.effective_at ?? receipt.effective_date)}${receipt.effective_at?'':' · 仅日期'}</p>
        ${receipt.reversed?`<p class="notice">本版已撤销前版归属；本版期权、股票和现金效果均为零。</p>${table(['受影响合约 / 原 Lot'],rows(receipt.affected_lots).map(item=>`<tr><td>${contract(item.contract_id)}<small>${esc(item.lot_id)}</small></td></tr>`))}`:
        table(['合约 / Lot','期权变化','交割股票','现金变化'],rows(receipt.attributions).map(item=>`<tr><td>${contract(item.contract_id)}<small>${esc(item.lot_id)}</small></td>
          <td>${esc(item.signed_option_contracts_delta)}</td><td>${esc(item.delivered_shares)}</td><td>${esc(item.cash_delta)}</td></tr>`))}
        <p class="section-note">仅显示本轮归属。交割股票仍需复核，此回执不代表已完成股票退出。</p>
        <details class="order-identity"><summary>回执来源与身份</summary><pre class="audit-json">${esc(JSON.stringify(receipt,null,2))}</pre></details>`;
      area.querySelector('button')!.addEventListener('click',close);
    } catch(error) {
      if(signal.aborted||current!==revision||!area.isConnected)return;
      area.innerHTML=`<p role="alert">${esc(error instanceof Error?error.message:'读取未完成')}</p><button>关闭归属回执</button>`;
      area.querySelector('button')!.addEventListener('click',close);
    }
  }));
}
