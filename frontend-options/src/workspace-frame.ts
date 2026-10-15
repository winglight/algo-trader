import {workspaceSpec,workspaceName} from './workspace-model';
import {bindModelReadouts} from './workspace-model-readouts';
import {bindWorkspaceChrome} from './workspace-chrome';
import {request} from './api';
import {marketMarkup,bindMarket} from './market-workspace';
import {bindWorkspaceLayout} from './workspace-layout';
import {positionMarkup,bindWorkspaceFacts} from './workspace-position';
import {archiveMarkup,bindWorkspaceArchive} from './workspace-archive';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
type Escape=(value:unknown)=>string;
const time=(value:unknown)=>{if(typeof value!=='string' || isNaN(Date.parse(value)))return value;const parts=new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).formatToParts(new Date(value)),get=(type:string)=>parts.find(part=>part.type===type)?.value;return `${get('month')}-${get('day')} ${get('hour')}:${get('minute')} ET`;};

export function panelHead(id:string,title:string,extra=''){
  return `<header class="workspace-panelhead"><div class="pane-heading"><button type="button" class="pane-drag" data-pane-drag="${id}" aria-label="拖动${title}" title="调整布局后可拖动" draggable="false">⠿</button><h3>${title}</h3></div><div class="pane-tools">${extra}<button type="button" data-pane-collapse="${id}" aria-label="收起${title}" aria-expanded="true">−</button><button type="button" data-pane-expand="${id}" aria-label="放大${title}" aria-pressed="false">⛶</button></div></header>`;
}

export function workspaceGuide(){
  return `<dialog id="workspace-guide" class="proposal-dialog"><header><h2>操作前 / 中 / 后</h2><button type="button" data-close-guide aria-label="关闭操作指南">×</button></header><section><h3>操作前 · 准备与估价</h3><p>核对组合合约、账户、有效交易日、开仓窗口和轮次额度；逐腿检查报价来源与人工覆盖。生成并比较方案后，先保存，再预检并确认价格。没有用户观点时不绘制预测路径。</p></section><section><h3>操作中 · 入场与持仓</h3><p>确认价格不会自动提交本轮订单。开始本轮后查看入场检查、订单和实际成交；已有持仓以实际数量和有效保护为准。停止新开仓不停止已有持仓保护。</p></section><section><h3>操作后 · 复盘与归档</h3><p>核对实际平仓、费用与轮次损益；通过事件与审计查看保存、确认及执行记录。修改已确认参数需要重新保存、预检和确认。</p></section><footer><button type="button" data-close-guide>返回工作区</button></footer></dialog>`;
}

export function workspaceSummary(item:Row,esc:Escape){
  const plan=row(item.plan),spec=workspaceSpec(item),policy=row(spec.entry_policy),exit=row(spec.exit_policy);
  const selection=row(row(item.origin).selection),legs=rows(spec.legs),draftMode=!plan.spec || !!item.draft && spec.plan_version!==plan.version;
  const metric=(id:string,label:string,value:unknown,note:string)=>`<div><label>${label}</label><strong data-workspace-${id}>${esc(value)}</strong><small data-workspace-${id}-note ${draftMode && ['net','stop'].includes(id)?'hidden':''}>${note}</small></div>`;
  return `<section class="card workspace-overview" aria-label="组合状态摘要"><div class="card-title"><h3>${esc(workspaceName(item))}</h3><span class="badge">${draftMode?'价格待确认':'已确认计划 v'+esc(plan.version)}</span><small>${esc(row(item.execution_target).broker)} · ${esc(row(item.execution_target).environment)}</small></div><div class="workspace-metrics">
    <div><label>${esc(selection.underlying ?? row(legs[0]?.contract).underlying)} · Bid / Ask / Price</label><strong data-underlying-summary>— / — / —</strong></div>
    ${metric('quantity','实际数量 / 合约张数',draftMode?legs.map(()=>0).join(' / '):'—',`· ${legs.length} 合约${draftMode?'':' · 读取本轮归属数量'}`)}
    ${metric('net','净浮盈 · 当前清算参考','—','实际现金流与持仓清算参考 · 未计未来平仓费')}
    ${metric('stop','有效 SL · 期权 / 净价',draftMode?'未激活':'—','计划止损不代表已激活保护')}
    ${metric('next','下一必须动作',time(policy.entry_deadline) ?? '待设置','每日开仓窗口截止')}
    </div><div class="workspace-overview-foot"><div><span data-workspace-health>${draftMode?'尚无持仓':'正在读取本轮状态'}</span><span aria-hidden="true"> · </span><span data-underlying-summary-time>等待本地行情</span></div><span>绝对最晚持仓 ${esc(time(exit.due_at) ?? '待设置')}</span></div></section>`;
}

export function workspaceFooter(item:Row,esc:Escape){
  return `${row(item.plan).spec && !item.draft?archiveMarkup(panelHead,item)+positionMarkup(panelHead):row(item.plan).spec && row(row(item.draft).spec).plan_version===row(item.plan).version?archiveMarkup(panelHead,item)+positionMarkup(panelHead):''}<section id="workspace-market" class="card workspace-pane">${panelHead('workspace-market','行情工作区 · 底层 / 组合')}<div class="workspace-pane-body pad">${marketMarkup(item,esc)}</div></section><section id="workspace-events" class="card workspace-pane">${panelHead('workspace-events','事件与审计')}<div class="workspace-pane-body pad"><div id="workspace-timeline" aria-live="polite"><p class="section-note">进入此区域后加载本组合的保存、确认与轮次事件。</p></div><div class="workspace-event-actions"><button type="button" id="workspace-events-refresh">刷新事件</button><a class="button" data-nav href="/options/audit?basket_id=${encodeURIComponent(String(item.basket_id))}">查看本组合操作事件 →</a></div></div></section>`;
}

export function workspaceOrigin(item:Row,esc:Escape){
  const origin=row(item.origin),selection=row(origin.selection);
  if(!origin.selection)return '';
  const fact=(label:string,value:unknown)=>`<div><dt>${label}</dt><dd>${esc(value??'—')}</dd></div>`;
  return `<footer class="workspace-origin"><div>研究来源 ${esc(selection.strategy_id??'—')} v${esc(selection.strategy_version??'—')} · ${esc(selection.selection_id??'—')}<small>本地计划、权限及真实持仓独立；云端参考不是当前执行价。</small></div><button type="button" data-open-origin>查看来源</button></footer><dialog id="workspace-origin-dialog" class="proposal-dialog" aria-labelledby="workspace-origin-title"><header><h2 id="workspace-origin-title">研究来源 · 已接受的合约快照</h2><button type="button" data-close-origin aria-label="关闭研究来源">×</button></header><dl class="plan-facts">${fact('研究策略',selection.strategy_id)}${fact('策略版本',selection.strategy_version)}${fact('选择 ID',selection.selection_id)}${fact('结构',selection.structure)}${fact('发行方',origin.issuer)}${fact('组合包',origin.bundle_id)}${fact('导入 ID',origin.import_id)}${fact('来源 hash',selection.content_hash)}${fact('本地复核 hash',origin.review_hash)}</dl><p class="section-note">这里只展示接受时保留的来源。当前价格、交易设置和执行授权由本地系统独立核对。</p><footer><button type="button" data-close-origin>返回工作区</button></footer></dialog>`;
}

export function bindWorkspaceFrame(item:Row,signal:AbortSignal,esc:Escape){
  const workspace=document.querySelector<HTMLElement>('.confirmed-workspace,.analysis-workspace');if(!workspace)return;
  bindWorkspaceChrome(workspace,signal,esc);
  const guide=workspace.querySelector<HTMLDialogElement>('#workspace-guide');
  const origin=workspace.querySelector<HTMLDialogElement>('#workspace-origin-dialog');
  workspace.querySelector('[data-open-origin]')?.addEventListener('click',()=>origin?.showModal(),{signal});
  origin?.querySelectorAll('[data-close-origin]').forEach(button=>button.addEventListener('click',()=>origin.close(),{signal}));
  workspace.querySelectorAll<HTMLAnchorElement>('a[href^="#workspace-"]').forEach(link=>link.addEventListener('click',event=>{
    event.preventDefault();
    const target=workspace.querySelector<HTMLElement>(link.getAttribute('href')!);if(!target)return;
    if(target.classList.contains('pane-collapsed'))target.querySelector<HTMLButtonElement>('[data-pane-collapse]')?.click();
    target.style.scrollMarginTop=String((document.querySelector('.topbar')?.getBoundingClientRect().height||0)+15)+'px';
    target.scrollIntoView({block:'start',behavior:'smooth'});
  },{signal}));
  workspace.querySelector('[data-open-guide]')?.addEventListener('click',()=>guide?.showModal(),{signal});
  guide?.querySelectorAll('[data-close-guide]').forEach(button=>button.addEventListener('click',()=>guide.close(),{signal}));
  workspace.querySelector<HTMLButtonElement>('[data-stage-collapse]')?.addEventListener('click',event=>{
    const button=event.currentTarget as HTMLButtonElement,description=workspace.querySelector<HTMLElement>('.workspace-stage-notice p')!;
    description.hidden=!description.hidden;button.setAttribute('aria-expanded',String(!description.hidden));button.textContent=description.hidden?'+':'−';
  },{signal});
  bindWorkspaceLayout(workspace,item,signal);
  if(!workspace.classList.contains('analysis-workspace')){bindWorkspaceFacts(workspace,item,signal,esc);bindWorkspaceArchive(workspace,item,signal,esc);}
  bindTimeline(workspace,item,signal,esc);
  bindMarket(workspace,item,signal,esc);
  bindModelReadouts(workspace,item,signal);
}

function bindTimeline(workspace:HTMLElement,item:Row,signal:AbortSignal,esc:Escape){
  const host=workspace.querySelector<HTMLElement>('#workspace-timeline')!,body=host.parentElement!;
  let busy=false,loaded=false,events:Row[]=[],cursor:string|null=null;
  const names:Record<string,string>={'command.preferences':'已保存交易参数','command.draft':'已保存交易草案',
    'command.proposal':'报价方案已生成','command.adopt':'已采用价格方案','command.review':'计划预检已完成','command.confirm':'价格计划已确认',
    'command.start':'本轮开始请求已受理','command.stop':'已停止新开仓','round.state':'交易轮次状态更新',
    'grant.state':'入场许可状态更新','control.state':'交易操作状态更新'};
  const aggregates:Record<string,string>={LocalBasket:'组合',ExecutionRound:'交易轮次',EntryGrant:'入场许可',LocalControl:'交易操作',ExecutionResearch:'研究记录'};
  async function load(more=false){
    if(busy || signal.aborted)return;busy=true;
    const refresh=workspace.querySelector<HTMLButtonElement>('#workspace-events-refresh')!;
    refresh.disabled=true;host.setAttribute('aria-busy','true');
    try{
      const query=new URLSearchParams({basket_id:String(item.basket_id),limit:'20'});if(more && cursor)query.set('cursor',cursor);
      const page=await request<Row>('/audit?'+query,signal);if(signal.aborted || !host.isConnected)return;
      loaded=true;events=more?[...events,...rows(page.items)]:rows(page.items);cursor=typeof page.next_cursor==='string'?page.next_cursor:null;
      host.innerHTML=(events.length?`<ol class="workspace-timeline">${events.map(event=>`<li><time datetime="${esc(event.event_time)}">${esc(time(event.event_time))}</time><div><strong>${esc(names[String(event.event_type)] ?? event.event_type)}</strong><small>${esc(aggregates[String(event.aggregate_type)] ?? event.aggregate_type)} · v${esc(event.aggregate_version)}</small></div><a data-nav href="/options/audit/${encodeURIComponent(String(event.sequence))}" aria-label="查看事件 ${esc(event.sequence)}">详情 →</a></li>`).join('')}</ol>`:'<p class="section-note">本组合暂无已保留事件。</p>')+`<footer><span>读取于 ${esc(time(page.as_of))}</span>${cursor?'<button type="button" id="workspace-events-more">更早事件</button>':''}</footer>`;
      host.querySelector('#workspace-events-more')?.addEventListener('click',()=>void load(true),{signal});
    }catch(error){if(!signal.aborted){const notice=document.createElement('p');notice.className='notice error';notice.textContent=error instanceof Error?error.message:'事件暂时无法读取，请刷新。';host.querySelector('.notice.error')?.remove();host.append(notice);}}
    finally{busy=false;host.setAttribute('aria-busy','false');refresh.disabled=false;}
  }
  workspace.querySelector('#workspace-events-refresh')!.addEventListener('click',()=>void load(),{signal});
  const observer=new IntersectionObserver(entries=>{if(!loaded && entries.some(entry=>entry.isIntersecting))void load();});
  observer.observe(body);signal.addEventListener('abort',()=>observer.disconnect(),{once:true});
}
