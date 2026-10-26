import {optionLegIcons,summaryLegs} from './option-leg-icons';
import {downloadCsv,request} from './api';
import {tradeSummary} from './trade-summary';
type Row=Record<string,any>;
type Escape=(value:unknown)=>string;
const value=(input:unknown)=>input===null || input===undefined?'—':String(input);
const time=(input:unknown)=>input?new Date(String(input)).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+' ET':'—';

export function archiveSnapshotContent(item:Row,esc:Escape){
  const plan=item.plan||{},spec=plan.spec,reference=item.plan_reference_snapshot;
  return `${spec?`<dl class="plan-facts"><div><dt>确认版本</dt><dd>v${esc(plan.version)}${optionLegIcons(spec.legs)}</dd></div><div><dt>内容摘要</dt><dd class="mono">${esc(plan.content_hash)}</dd></div><div><dt>组数</dt><dd>${esc(spec.groups)}</dd></div></dl><details><summary>查看原确认参数</summary><pre class="audit-json">${esc(JSON.stringify(plan,null,2))}</pre></details>${reference?`<details><summary>查看原参考价格与来源</summary><pre class="audit-json">${esc(JSON.stringify(reference,null,2))}</pre></details>`:'<p class="section-note">当前留存结果未提供独立参考价格快照。</p>'}`:'<p>当前没有已确认计划快照。</p>'}<p class="section-note">这里只读取原确认版本；当前行情和未确认草案不会改写此快照。</p>`;
}

/** A records tab is not proof of a completed trade. */
export function archiveRoundStatus(item:Row){
  if(!Object.prototype.hasOwnProperty.call(item,'current_round'))return '当前轮次状态待核对。';
  const round=item.current_round;
  if(!round)return item.status==='RUNNING'?'当前交易轮次状态待核对。':'当前计划尚未开始交易。';
  if(round.plan_version!==item.plan?.version)return '当前计划尚未开始交易。';
  const label=`第 ${Number(round.round_no)} 轮`;
  if(['CANCELED','BLOCKED'].includes(round.state))return round.entry_counted?`${label}已结束，成交与持仓状态以本轮回执为准。`:`${label}未成交，已结束。`;
  if(round.state==='CLOSED')return `${label}已结束；成交、平仓和费用以本轮实际记录为准。`;
  return `${label}交易尚未结束；请在行情交易台查看当前状态。`;
}

export function archiveMarkup(head:(id:string,title:string,extra?:string)=>string,item:Row){
  const basket=encodeURIComponent(item.basket_id);
  return `<section id="workspace-results" class="card workspace-pane" hidden>${head('workspace-results','轮次绩效与归档',optionLegIcons(item.plan?.spec?.legs))}<div class="workspace-pane-body pad"><div data-archive-results>进入此区域后读取本组合实际轮次绩效。</div><div class="workspace-event-actions"><button type="button" id="workspace-results-refresh">刷新归档结果</button><button type="button" id="workspace-results-more" hidden>更多轮次</button><button type="button" id="workspace-results-export" disabled>导出本组合轮次报告 CSV</button><a class="button" data-nav href="/options/performance?basket_id=${basket}&environment=${encodeURIComponent(item.execution_target.environment)}&view=rounds">查看本组合绩效报表 →</a></div></div></section><section id="workspace-archive" class="card workspace-pane" hidden>${head('workspace-archive','复盘与复用',optionLegIcons(item.plan?.spec?.legs))}<div class="workspace-pane-body pad"><p data-archive-status>${archiveRoundStatus(item)}</p><p class="section-note">历史成交与费用按原轮次保留。费用更正更新原结果；新行情不改变归档收益。下一轮需重新人工开始，并再次通过入场条件。</p><div class="archive-actions" data-archive-start></div><div class="archive-actions"><button type="button" id="archive-revalue">原合约重新评估</button><button type="button" id="archive-snapshot">查看原分析与确认快照</button><a class="button" data-nav href="/options/inbox">导入重新选约方案 →</a></div><p class="section-note">修改执行价或到期日须生成新组合；编辑当前计划需重新保存、预检和确认。</p></div></section>`;
}

/** Existing retained performance projection only; no remote collection or trade. */
export function bindWorkspaceArchive(workspace:HTMLElement,item:Row,signal:AbortSignal,esc:Escape){
  const pane=workspace.querySelector<HTMLElement>('#workspace-results')!,body=pane.querySelector<HTMLElement>('.workspace-pane-body')!;
  const host=pane.querySelector<HTMLElement>('[data-archive-results]')!;
  const refresh=pane.querySelector<HTMLButtonElement>('#workspace-results-refresh')!,more=pane.querySelector<HTMLButtonElement>('#workspace-results-more')!;
  const exportButton=pane.querySelector<HTMLButtonElement>('#workspace-results-export')!;
  let exportController:AbortController|undefined;
  let visible=false,loaded=false,controller:AbortController|undefined,cursor:string|null=null,items:Row[]=[];
  const mounted=()=>workspace.isConnected && !pane.hidden && !pane.classList.contains('pane-collapsed') && !signal.aborted;
  const eligible=()=>visible && mounted() && !document.hidden;
  async function load(next=false){
    if(!eligible() || controller)return;
    const current=controller=new AbortController();refresh.disabled=more.disabled=true;host.setAttribute('aria-busy','true');
    try{
      const query=new URLSearchParams({basket_id:item.basket_id,environment:item.execution_target.environment,view:'rounds',limit:'20'});
      if(next && cursor)query.set('cursor',cursor);
      const page=await request<Row>('/performance?'+query,current.signal);if(current.signal.aborted || !mounted())return;
      items=next?[...items,...page.items]:page.items;cursor=page.next_cursor;loaded=true;
      const summary=page.summary,metric=(label:string,input:unknown)=>`<div><label>${label}</label><strong>${esc(value(input))}</strong></div>`;
      host.innerHTML=`<div class="workspace-position-metrics">${metric('已实现净收益 / USD',summary.net_pnl??(items.length && items.every(entry=>entry.outcome==='NO_TRADE')?'无成交':null))}${metric('实际平仓轮次',summary.closed_rounds)}${metric('盈利 / 最终费用轮次',summary.closed_rounds===0?'不适用':summary.winning_rounds==null?'未知':summary.winning_rounds+' / '+summary.known_net_rounds)}${metric('已发生费用 / USD',summary.fees_cash??(items.length && items.every(entry=>entry.outcome==='NO_TRADE')?'0':null))}</div>${summary.provisional_rounds?'<p class="notice">含暂计费用，净收益可能随最终费用修订；盈利轮次只使用最终费用。</p>':''}${page.pending_projection_rounds?'<p class="notice">部分轮次等待实际绩效更新，尚未计入已完成结果。</p>':''}${page.source_error_rounds?'<p class="notice">部分数据源未成功更新；以下为保留的实际结果，请核对来源时刻。</p>':''}${items.length?`<div class="table-wrap"><table class="archive-rounds"><thead><tr><th>轮次 / 计划</th><th>开仓 / 平仓（纽约）</th><th>模板版本</th><th>毛收益 / USD</th><th>净收益 / USD</th><th>费用 / USD</th><th>隔夜</th><th></th></tr></thead><tbody>${[...items].sort((a,b)=>Number(!!b.fill_count)-Number(!!a.fill_count)||b.round_no-a.round_no).map(entry=>`<tr><td>第 ${esc(entry.round_no)} 轮${optionLegIcons(summaryLegs(entry))}<small>计划 v${esc(entry.plan_version)} · ${entry.outcome==='NO_TRADE'?'未成交 · 已结束':entry.realized?'已平仓':esc(entry.state)}</small>${entry.projection_current===false?'<small>等待更新</small>':''}</td><td>${esc(entry.outcome==='NO_TRADE'?'未开仓':time(entry.opened_at))}<small>${esc(entry.outcome==='NO_TRADE'?'未发生平仓':time(entry.closed_at))}</small></td><td>${entry.template_pins?.length?entry.template_pins.map((pin:Row)=>esc(pin.template_id)+' v'+esc(pin.version)).join('<br>'):'自定义'}</td><td>${esc(entry.outcome==='NO_TRADE'?'无成交':value(entry.gross_pnl))}</td><td>${esc(entry.outcome==='NO_TRADE'?'无成交':entry.realized?value(entry.net_pnl):'尚未完成')}</td><td>${esc(value(entry.fees_cash))}<small>${esc(({FINAL:'已确认',PROVISIONAL:'暂计',UNKNOWN:'费用未齐'} as Record<string,string>)[entry.fees_status] || entry.fees_status)}</small></td><td>${entry.outcome==='NO_TRADE'?'不适用':entry.overnight===true?'是':entry.overnight===false?'否':'未知'}</td><td><a data-nav href="/options/rounds/${encodeURIComponent(entry.round_id)}">查看成交明细 →</a></td></tr>${entry.fill_count?`<tr><td colspan="8">${tradeSummary(entry.trade_legs,esc)}${entry.fee_basis==='ALPACA_PAPER_ZERO_FEES'?'<small>Alpaca 模拟账户：佣金 0，不模拟监管费。</small>':''}</td></tr>`:''}`).join('')}</tbody></table></div>`:'<p class="section-note">尚无已采集的实际轮次，等待后台投影；不以计划收益填充。</p>'}<p class="section-note">读取 ${esc(time(page.as_of))} · ${esc(page.environment)} · 实际成交与费用。未成交轮次不计入交易绩效；有成交时按实际现金流计算。</p>`;
      more.hidden=!cursor;
    }catch(error){if(!current.signal.aborted){const notice=document.createElement('p');notice.className='notice error';notice.textContent=error instanceof Error?error.message:'归档读取失败，请刷新。';host.querySelector('.notice.error')?.remove();host.append(notice);}}
    finally{if(controller===current){controller=undefined;refresh.disabled=more.disabled=false;exportButton.disabled=!loaded || !eligible() || !!exportController;host.setAttribute('aria-busy','false');}}
  }
  // Lifecycle changes update one text node, preserving the active tab and editor.
  let lifecycleDirty=false,lifecycleReading:AbortController|undefined,lifecycleTimer:ReturnType<typeof setTimeout>|undefined;
  const status=workspace.querySelector<HTMLElement>('[data-archive-status]')!;
  async function refreshLifecycle(){
    if(!lifecycleDirty||lifecycleReading||!mounted()||document.hidden)return;
    lifecycleDirty=false;const current=lifecycleReading=new AbortController();
    try{
      const latest=await request<Row>('/baskets/'+encodeURIComponent(item.basket_id),current.signal);
      if(!current.signal.aborted&&!signal.aborted&&!lifecycleDirty)status.textContent=archiveRoundStatus(latest);
    }catch(error){if(!current.signal.aborted)status.textContent='当前轮次状态暂时无法读取，请刷新核对。';}
    finally{if(lifecycleReading===current){lifecycleReading=undefined;if(lifecycleDirty&&mounted()&&!document.hidden)lifecycleTimer=setTimeout(()=>void refreshLifecycle(),150);}}
  }
  (workspace.closest('#detail')||workspace).addEventListener('workspace-lifecycle-invalidated',()=>{
    lifecycleDirty=true;status.textContent='交易状态已更新，正在核对当前轮次。';
    clearTimeout(lifecycleTimer);if(mounted()&&!document.hidden&&!lifecycleReading)lifecycleTimer=setTimeout(()=>void refreshLifecycle(),150);
  },{signal});
  const sync=()=>{void refreshLifecycle();if(!mounted()){controller?.abort();controller=undefined;exportController?.abort();exportButton.disabled=true;refresh.disabled=more.disabled=false;host.setAttribute('aria-busy','false');}else {exportButton.disabled=!loaded || !!exportController;if(eligible()&&!loaded&&!controller)void load();}};
  exportButton.addEventListener('click',async()=>{
    if(!eligible() || !loaded || exportController)return;
    const current=exportController=new AbortController();exportButton.disabled=true;
    try{
      const query=new URLSearchParams({basket_id:item.basket_id,environment:item.execution_target.environment,view:'rounds'});
      await downloadCsv('/performance/export','options-basket-rounds.csv',query,current.signal);
    }catch(error){if(!current.signal.aborted){const notice=document.createElement('p');notice.className='notice error';notice.textContent=error instanceof Error?error.message:'报告导出失败，请重试。';host.querySelector('.notice.error')?.remove();host.append(notice);}}
    finally{if(exportController===current){exportController=undefined;exportButton.disabled=!loaded || !eligible();}}
  },{signal});
  refresh.addEventListener('click',()=>{lifecycleDirty=true;void refreshLifecycle();void load();},{signal});more.addEventListener('click',()=>void load(true),{signal});
  const observer=new IntersectionObserver(entries=>{visible=entries.some(entry=>entry.isIntersecting);sync();});observer.observe(body);
  const mutation=new MutationObserver(sync);mutation.observe(pane,{attributes:true,attributeFilter:['class','hidden']});
  document.addEventListener('visibilitychange',sync,{signal});
  workspace.querySelector('#archive-revalue')!.addEventListener('click',()=>{
    const editor=workspace.querySelector<HTMLDetailsElement>('.plan-editor')!;editor.open=true;workspace.querySelector<HTMLButtonElement>('#edit-plan')!.click();editor.scrollIntoView({behavior:'smooth',block:'start'});
  },{signal});
  let snapshotDialog:HTMLDialogElement|undefined;
  const snapshotButton=workspace.querySelector<HTMLButtonElement>('#archive-snapshot')!;
  snapshotButton.addEventListener('click',()=>{
    if(!snapshotDialog){
      snapshotDialog=document.createElement('dialog');snapshotDialog.className='proposal-dialog';snapshotDialog.id='archive-snapshot-dialog';snapshotDialog.setAttribute('aria-labelledby','archive-snapshot-title');
      snapshotDialog.innerHTML=`<header><h2 id="archive-snapshot-title">原始分析与确认快照（只读）${optionLegIcons(item.plan?.spec?.legs)}</h2><button type="button" data-close-archive-snapshot aria-label="关闭确认快照">×</button></header>${archiveSnapshotContent(item,esc)}<footer><button type="button" data-close-archive-snapshot>返回工作区</button></footer>`;
      workspace.append(snapshotDialog);
      snapshotDialog.querySelectorAll('[data-close-archive-snapshot]').forEach(button=>button.addEventListener('click',()=>{snapshotDialog!.close();snapshotButton.focus();},{signal}));
    }
    snapshotDialog.showModal();
  },{signal});
  signal.addEventListener('abort',()=>snapshotDialog?.remove(),{once:true});
  signal.addEventListener('abort',()=>{controller?.abort();exportController?.abort();lifecycleReading?.abort();clearTimeout(lifecycleTimer);observer.disconnect();mutation.disconnect();},{once:true});
}
