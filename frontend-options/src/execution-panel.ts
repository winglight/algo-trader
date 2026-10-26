import {optionLegIcons} from './option-leg-icons';
import {optionLabel} from './contract-labels';
import {ApiError,request,downloadCsv} from './api';
import {listFilters} from './list-filters';
import {feeReview} from './fee-review';
import {bindLifecycleReview} from './lifecycle-review';
import {bindDeliveryClose} from './delivery-close';
import {bindLifecycleDetails, lifecycleView, reconciliationView} from './reconciliation-panel';

type Row = Record<string, unknown>;
const row = (value: unknown): Row => value && typeof value === 'object' ? value as Row : {};
const rows = (value: unknown): Row[] => Array.isArray(value) ? value.map(row) : [];
const labels: Record<string, string> = {groups: '委托', fills: '成交与费用', lots: '实际归属持仓', reconciliation: '对账缺口', lifecycle: '生命周期与交割', deliveries:'交割 Lot'};
const states: Record<string, string> = {PENDING: '待处理', SENDING: '发送中', SUBMISSION_UNKNOWN: '提交未知，待对账',
  ACKNOWLEDGED: '已受理', PARTIALLY_FILLED: '部分成交', FILLED: '已成交', CANCEL_PENDING: '撤单待确认',
  CANCELED: '已撤单', REJECTED: '已拒绝', EXPIRED: '已失效'};
const actions: Record<string, string> = {OPEN: '开仓', CLOSE: '平仓', REDUCE_RESIDUAL: '残腿减仓'};

export function executionPanel(fixedLegs?:unknown) {
  return `<section class="card pad execution-panel" id="execution-panel"><div class="card-title"><h3>订单与对账${optionLegIcons(fixedLegs)}</h3><button id="open-execution">查看委托与成交</button></div><div id="execution-content" hidden></div></section>`;
}

export function bindExecutionPanel(round: Row, signal: AbortSignal, esc: (value: unknown) => string, open = false) {
  const panel = document.querySelector<HTMLElement>('#detail')!;
  const content = panel.querySelector<HTMLElement>('#execution-content')!;
  const button = panel.querySelector<HTMLButtonElement>('#open-execution')!;
  const base = '/rounds/' + encodeURIComponent(String(round.round_id));
  const legs = rows(row(row(round.entry_request).spec).legs);
  let kind = round.state==='CLOSED'?'fills':'groups', current: Row | null = null, loading = false, visible = false, revision = 0;
  let queryController = new AbortController();
  const filters:Record<string,URLSearchParams>=Object.fromEntries(Object.keys(labels).map(kind=>[kind,new URLSearchParams()]));
  let closeFeeReview: (()=>void)|undefined;
  const active = () => !signal.aborted && panel.isConnected && !panel.hidden && panel.dataset.object === round.round_id && visible;
  signal.addEventListener('abort', () => queryController.abort(), {once: true});
  const contract = (id: unknown) => {
    const leg = legs.find(leg => row(leg.contract).contract_id === id), value = row(leg?.contract);
    return leg ? `${esc(optionLabel(value))}<small>${esc(value.expiry)}</small>` : esc(id);
  };
  const table = (headings: string[], body: string[]) => `<div class="table-wrap"><table><thead><tr>${headings.map(value => `<th>${value}</th>`).join('')}</tr></thead><tbody>${body.join('')}</tbody></table></div>`;
  function render(message = '') {
    if (!active()) return;
    const facts = rows(current?.items), reconciliation = row(current?.reconciliation);
    let body = '';
    if (facts.length && kind === 'groups') body = table(['动作 / 委托组', '状态', '计划组数', '有符号净限价', '处理状态'], facts.map(item => `<tr>
      <td><b>${actions[String(item.action)] || esc(item.action)}</b><small class="mono">${esc(item.group_id)}</small></td>
      <td><span class="badge">${states[String(item.status)] || esc(item.status)}</span></td><td>${esc(item.groups)}</td><td>${esc(item.signed_limit)}</td>
      <td>${item.active_close ? '持有退出槽位' : ''}${item.reprice_pending ? ' · 改价处理中' : ''}
      ${Array.isArray(item.progress_reasons) ? item.progress_reasons.map(esc).join('、') : ''}
      ${item.rejection_reason ? `<p class="notice">券商返回：${esc(item.rejection_reason)}</p>` : ''}
      <details class="order-identity"><summary>委托身份与逐腿进度</summary><dl><div><dt>Intent</dt><dd>${esc(item.intent_id)}</dd></div><div><dt>Command</dt><dd>${esc(item.command_id)}</dd></div><div><dt>版本</dt><dd>${esc(item.resource_version)}</dd></div></dl>${rows(item.legs).map(leg=>`<p>${contract(leg.contract_id)} · ${leg.side==='BUY'?'买入':'卖出'}<small>计划 ${esc(leg.planned_contracts)} · 已成交 ${esc(leg.filled_contracts)} · 未成交 ${esc(leg.remaining_contracts)} 张</small></p>`).join('')}<button data-native-group="${esc(item.group_id)}">查看券商订单标识</button><div data-native-identity hidden></div></details></td></tr>`));
    if (facts.length && kind === 'fills') body = table(['合约 / 委托组', '方向 / 张数', '成交价 / 乘数', '费用 USD', '成交时刻 / 来源'], facts.map(item => `<tr>
      <td>${contract(item.contract_id)}<small class="mono">${esc(item.order_group_id)}</small></td><td>${item.side === 'BUY' ? '买入' : '卖出'} / ${esc(item.contracts)}${item.is_bust ? '<small class="negative">成交已撤销</small>' : ''}</td>
      <td>${esc(item.price)} / ${esc(item.multiplier)}</td><td>${esc(item.fee_cash ?? '未知')}<small>${item.fee_status === 'FINAL' ? '最终费用' : item.fee_status === 'PROVISIONAL' ? '暂计费用' : '尚无费用证据'}${item.fee_revision != null ? ' · 修订 '+esc(item.fee_revision) : ''}</small>${!item.is_bust?`<button class="fee-review-open" data-fee-fill="${esc(item.fill_id)}">归属账户费用</button>`:''}</td>
      <td>${esc(item.effective_at)}<small>${esc(item.source)} · 成交修订 ${esc(item.revision)}</small><details class="order-identity"><summary>成交身份</summary><p>${esc(item.broker_execution_id)}</p><p>${esc(item.fill_id)}</p></details></td></tr>`));
    if (facts.length && kind === 'lots') body = table(['合约', '实际带符号张数', '已预留平仓张数', '归属 Lot'], facts.map(item => `<tr><td>${contract(item.contract_id)}</td>
      <td>${esc(item.signed_remaining_contracts)}</td><td>${esc(item.reserved_close_contracts)}</td><td class="mono">${esc(item.lot_id)}</td></tr>`));
    if (current && kind === 'reconciliation') body = reconciliationView(current,esc,contract,legs);
    if (current && kind === 'lifecycle') body = lifecycleView(current,esc,contract);
    if (current && kind === 'deliveries') body = '<p class="section-note">按最新原生修订与已核对的股票退出成交计算剩余股数；预留中的退出不会重复分配。新开仓须等待交割与账户复核完成。</p>'+
      (facts.length?table(['交割标的 / 来源期权','交割 / 剩余股数','原生现金变化 USD','日期 / 修订与来源','股票退出'],facts.map(item=>`<tr>
        <td><b>${esc(item.underlying)} · ${Number(item.signed_delivered_shares)>0?'交付多仓':'交付空仓'}</b><small>${contract(item.contract_id)}</small></td>
        <td><span>${esc(item.signed_delivered_shares)}</span><small>剩余 ${esc(item.signed_remaining_shares)} · 已退出 ${esc(item.closed_shares)} · 预留 ${esc(item.reserved_close_shares)}</small></td><td>${esc(item.cash_delta)}</td>
        <td>${esc(item.effective_at ?? item.effective_date)}${item.effective_at?'':' · 仅日期'}<small>${esc(item.source)} · 修订 ${esc(item.revision)}</small>
        <details class="order-identity"><summary>交割归属身份</summary><dl><div><dt>交割 Lot</dt><dd>${esc(item.lot_id)}</dd></div><div><dt>原期权 Lot</dt><dd>${esc(item.source_option_lot_id)}</dd></div><div><dt>交割活动 / 当前修订</dt><dd>${esc(item.delivery_event_id)}<br>${esc(item.event_ref)}</dd></div><div><dt>归属记录时刻 / 财务序列</dt><dd>${esc(item.allocated_at)} / ${esc(item.financial_sequence)}</dd></div></dl></details></td>
        <td><button data-close-delivery="${esc(item.lot_id)}" ${Number.isSafeInteger(item.available_shares)&&Number(item.available_shares)>0?'':'disabled'}>${Number(item.signed_delivered_shares)>0?'卖出':'买回'}指定 Lot</button><small>可退出 ${esc(item.available_shares)} 股</small></td></tr>`)):'<div class="empty"><h3>当前没有有效归属交割 Lot</h3><p>仍须核对未归属事件与实际股票持仓。</p></div>');
    content.innerHTML = `<div class="execution-tabs" role="tablist" aria-label="订单事实">${Object.entries(labels).map(([value, label]) => `<button role="tab" aria-selected="${value === kind}" data-execution-tab="${value}">${label}</button>`).join('')}</div>
      <div class="execution-status">${current?.source_state === 'NOT_PREPARED' ? '本轮尚未完成准备，尚无 Orders 查询依据。' : current?.kind === 'lifecycle' ? 'Orders 生命周期归属档案 · 按本轮筛选' : current?.kind==='deliveries'?`Orders 最新交割归属 · 查询时刻 ${esc(current.as_of)}` : current ? `Orders 观察时刻 ${esc(reconciliation.as_of)} · ${reconciliation.complete ? '账户归属证据完整' : '账户归属仍需对账'}` : '选择后读取当前 Orders 事实。'}</div>
      ${Array.isArray(reconciliation.quality_reasons) && reconciliation.quality_reasons.length ? `<p class="notice">${reconciliation.quality_reasons.map(esc).join('、')}</p>` : ''}
      ${message ? `<p class="notice error" role="alert">${esc(message)}</p>` : ''}
      ${kind in filters?listFilters('execution-'+kind,'execution-filters')+'<p id="execution-export-result" class="notice error" role="alert" hidden></p>':''}
      ${kind==='fills' && current?.fee_basis==='ALPACA_PAPER_ZERO_FEES'?'<p class="section-note">Alpaca 模拟账户：佣金 0，不模拟监管费。</p>':''}${kind==='fills'?'<section id="fee-review" class="fee-review" hidden></section>':''}
      ${kind==='deliveries'?'<section id="delivery-close" class="fee-review" hidden></section>':''}
      ${body || (!loading && current ? `<div class="empty"><h3>${current?.round_state==='CLOSED' && current?.close_reason==='CANCELED_BEFORE_OPEN'?'本轮开仓前取消，没有成交或持仓':'当前视图没有记录'}</h3><p>${current?.round_state==='CLOSED'?'本轮已结束；未成交的委托可在委托标签查看。':'无记录不代表 broker 已平仓或所有事实已对账。'}</p></div>` : '')}
      <footer><span>${loading ? '正在读取…' : '仅显示当前事实，不从时间或请求回执推断成交。'}</span><div><button id="refresh-execution" ${loading ? 'disabled' : ''}>刷新当前视图</button>${current?.next_cursor ? `<button id="next-execution" ${loading ? 'disabled' : ''}>下一页</button>` : ''}</div></footer>
      <p class="section-note">提交未知时继续查询原委托；撤单仍可能晚到成交。实际持仓以 Orders 归属和 Account 对账为准。</p>`;
    content.querySelectorAll<HTMLButtonElement>('[data-execution-tab]').forEach(tab => tab.addEventListener('click', () => {
      if (kind === tab.dataset.executionTab) return;
      kind = tab.dataset.executionTab!; current = null; void load();
    }));
    const filterForm=content.querySelector<HTMLFormElement>('#execution-filters');
    if(filterForm){
      for(const field of filterForm.querySelectorAll<HTMLInputElement|HTMLSelectElement>('[name]')){
        field.value=filters[kind].get(field.name)||'';
        if(field.value&&field.closest('.filter-advanced'))filterForm.querySelector<HTMLDetailsElement>('.filter-advanced')!.open=true;
      }
      filterForm.addEventListener('submit',event=>{event.preventDefault();const search=new URLSearchParams();for(const[key,value]of new FormData(filterForm))if(value)search.set(key,String(value));filters[kind]=search;void load();});
      const exportButton=filterForm.querySelector<HTMLButtonElement>('[data-list-export]')!;
      exportButton.disabled=loading||current===null;
      exportButton.addEventListener('click',async()=>{
        const scoped=['reconciliation','lifecycle','deliveries'].includes(kind);
        const search=new URLSearchParams(filters[kind]);if(!scoped)search.set('kind',kind);const localSignal=queryController.signal;
        exportButton.disabled=true;
        try{await downloadCsv(base+'/'+(kind==='deliveries'?'delivery-lots':scoped?kind:'execution')+'/export','options-'+(scoped?'':'execution-')+kind+'.csv',search,localSignal);}
        catch(error){if(active()&&!localSignal.aborted){const result=content.querySelector<HTMLElement>('#execution-export-result')!;result.hidden=false;result.textContent=error instanceof Error?error.message:'导出未完成。';}}
        finally{if(exportButton.isConnected)exportButton.disabled=false;}
      });
    }
    content.querySelectorAll<HTMLButtonElement>('[data-fee-fill]').forEach(button=>button.addEventListener('click',()=>{
      const fill=facts.find(item=>item.fill_id===button.dataset.feeFill);if(!fill)return;
      closeFeeReview?.();closeFeeReview=feeReview(content.querySelector<HTMLElement>('#fee-review')!,String(current?.basket_id ?? round.basket_id),fill,queryController.signal,esc,contract(fill.contract_id));
    }));
    content.querySelectorAll<HTMLButtonElement>('[data-native-group]').forEach(button=>{
      const detail=button.closest('details')!;
      const area=detail.querySelector<HTMLElement>('[data-native-identity]')!;
      let controller=new AbortController();
      queryController.signal.addEventListener('abort',()=>controller.abort(),{once:true});
      detail.addEventListener('toggle',()=>{if(!detail.open){controller.abort();area.hidden=true;button.textContent='查看券商订单标识';}});
      button.addEventListener('click',async()=>{
        if(!area.hidden){controller.abort();area.hidden=true;button.textContent='查看券商订单标识';return;}
        controller.abort();controller=new AbortController();const localSignal=controller.signal;
        area.hidden=false;area.textContent='正在读取已校验的券商订单标识…';button.textContent='收起券商订单标识';
        try{
          const identity=await request<Row>(base+'/execution/groups/'+encodeURIComponent(button.dataset.nativeGroup!)+'/identity',localSignal);
          if(!active()||localSignal.aborted||!area.isConnected)return;
          area.innerHTML=`<p>Client Order Ref：${esc(identity.client_order_ref??'尚未生成')}</p>${rows(identity.links).length?table(['父单 / 腿','券商订单 ID','会话标识','核对来源'],rows(identity.links).map(link=>`<tr><td>${link.leg_id?esc(link.leg_id):'父单'}</td><td class="mono">${esc(link.broker_order_id)}</td><td class="mono" title="${esc(link.broker_session_ref)}">${esc(String(link.broker_session_ref??'').slice(0,12))}</td><td class="mono">${esc(link.receipt_id)}</td></tr>`)):'<p>尚无已校验的券商订单标识。</p>'}<p class="section-note">读取于 ${esc(identity.as_of)}</p>`;
        }catch(error){if(active()&&!localSignal.aborted&&area.isConnected)area.textContent=error instanceof ApiError?error.code+' · '+error.message:error instanceof Error?error.message:'券商订单标识暂时无法读取。';}
      });
    });
    if (kind === 'reconciliation' && current) bindLifecycleReview(content,base,queryController.signal,esc,contract);
    if (kind === 'lifecycle' && current) bindLifecycleDetails(content,base+'/lifecycle',queryController.signal,esc,contract);
    if (kind === 'deliveries' && current) bindDeliveryClose(content,base,current,facts,queryController.signal,esc);
    content.querySelector('#refresh-execution')?.addEventListener('click', () => void load());
    content.querySelector('#next-execution')?.addEventListener('click', () => void load(String(current?.next_cursor)));
  }
  async function load(cursor?: string) {
    closeFeeReview?.();queryController.abort(); queryController = new AbortController();
    const localRevision = ++revision;
    loading = true; render();
    try {
      const scoped = kind === 'reconciliation' || kind === 'lifecycle' || kind === 'deliveries';
      const query = new URLSearchParams(filters[kind]);query.set('limit','50'); if (!scoped) query.set('kind',kind); if (cursor) query.set('cursor', cursor);
      const result = await request<Row>(base + '/' + (kind==='deliveries'?'delivery-lots':scoped ? kind : 'execution') + '?' + query, queryController.signal);
      if (!active() || revision !== localRevision) return;
      current = result; loading = false; render();
    } catch (error) {
      if (!active() || revision !== localRevision) return;
      loading = false; render(error instanceof Error ? error.message : '读取未完成，请刷新当前视图。');
    }
  }
  button.addEventListener('click', () => {
    visible = !visible; content.hidden = !visible; button.textContent = visible ? '收起委托与成交' : '查看委托与成交';
    if (visible) void load(); else { closeFeeReview?.();queryController.abort(); revision++; loading = false; }
  });
  if (open) button.click();
}
