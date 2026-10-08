import {request} from './api';
type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object'?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
type Escape=(value:unknown)=>string;
const time=(value:unknown)=>typeof value==='string' && !isNaN(Date.parse(value))?new Date(value).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+' ET':value;

export function panelHead(id:string,title:string,extra=''){
  return `<header class="workspace-panelhead"><h3>${title}</h3><div class="pane-tools">${extra}<button type="button" data-pane-collapse="${id}" aria-label="收起${title}" aria-expanded="true">−</button><button type="button" data-pane-expand="${id}" aria-label="放大${title}">⛶</button></div></header>`;
}

export function workspaceSummary(item:Row,esc:Escape){
  const plan=row(item.plan),spec=row(plan.spec),policy=row(spec.entry_policy),exit=row(spec.exit_policy);
  const selection=row(row(item.origin).selection),legs=rows(spec.legs);
  const metric=(label:string,value:unknown,note:string)=>`<div><label>${label}</label><strong>${esc(value)}</strong><small>${note}</small></div>`;
  return `<section class="card workspace-overview" aria-label="组合状态摘要"><div class="card-title"><h3>${esc(selection.underlying)} · 组合状态</h3><span class="badge">确认版本 v${esc(plan.version)}</span></div><div class="workspace-metrics">
    ${metric('底层 Bid / Ask / 最新价','— / — / —','尚未接入工作区实时行情')}
    ${metric('实际数量 / 合约张数','—',`${legs.length} 个固定合约 · 实际数量须核对轮次`)}
    ${metric('净浮盈','—','尚无本页实时持仓估值')}
    ${metric('有效 SL','—','计划止损不代表已激活保护')}
    ${metric('计划入场截止',time(policy.entry_deadline),'实际下一动作须核对轮次')}
    </div><div class="workspace-overview-foot"><span>已保存确认计划 · 行情与执行状态未在本页实时观察</span><span>必须退出 ${esc(time(exit.due_at))}</span></div></section>`;
}

export function workspaceFooter(item:Row,esc:Escape){
  const spec=row(row(item.plan).spec),legs=rows(spec.legs),policy=row(spec.order_policy),exit=row(spec.exit_policy);
  const chart=(title:string,note:string,wide=false)=>`<article class="workspace-chart ${wide?'chart-wide':''}"><div class="card-title"><h3>${title}</h3><small>尚无行情序列</small></div><div class="chart-unavailable"><span>暂无可展示的行情</span><small>${note}</small></div></article>`;
  return `<section id="workspace-market" class="card workspace-pane">${panelHead('workspace-market','行情工作区 · 底层 / 组合')}<div class="workspace-pane-body pad"><p class="section-note">底层、逐腿与同步净价工作区。当前接口未提供历史或实时序列，保留空态。</p><div class="workspace-charts">
    ${chart(`${esc(row(legs[0]?.contract).underlying)} 底层走势`,'尚无底层报价与 K 线数据',true)}
    ${legs.map((leg,index)=>{const contract=row(leg.contract);return chart(`L${index+1} · ${esc(contract.expiry)} ${esc(contract.strike)} ${contract.right==='C'?'Call':'Put'}`,'尚无该合约的 Bid / Ask 序列');}).join('')}
    ${chart('组合同步净清算价（非 K 线）',`确认净限价 ${esc(policy.entry_signed_limit)} · 初始 SL ${esc(exit.initial_stop_value)} · TP ${esc(exit.take_profit_value ?? '未设置')}`,true)}
    </div></div></section><section id="workspace-events" class="card workspace-pane">${panelHead('workspace-events','事件与审计')}<div class="workspace-pane-body pad"><div id="workspace-timeline" aria-live="polite"><p class="section-note">进入此区域后加载本组合的保存、确认与轮次事件。</p></div><div class="workspace-event-actions"><button type="button" id="workspace-events-refresh">刷新事件</button><a class="button" data-nav href="/options/audit?basket_id=${encodeURIComponent(String(item.basket_id))}">查看本组合操作事件 →</a></div></div></section>`;
}

export function bindWorkspaceFrame(item:Row,signal:AbortSignal,esc:Escape){
  const workspace=document.querySelector<HTMLElement>('.confirmed-workspace');if(!workspace)return;
  bindTimeline(workspace,item,signal,esc);
  workspace.addEventListener('click',event=>{
    const button=(event.target as Element).closest<HTMLButtonElement>('button');if(!button)return;
    if(button.dataset.paneCollapse){const pane=document.getElementById(button.dataset.paneCollapse);if(!pane)return;
      const collapsed=pane.classList.toggle('pane-collapsed');button.setAttribute('aria-expanded',String(!collapsed));button.textContent=collapsed?'+':'−';button.setAttribute('aria-label',(collapsed?'展开':'收起')+pane.querySelector('h3')!.textContent);}
    if(button.dataset.paneExpand){const pane=document.getElementById(button.dataset.paneExpand);if(!pane)return;
      const expanded=!pane.classList.contains('pane-expanded');workspace.querySelectorAll('.pane-expanded').forEach(node=>node.classList.remove('pane-expanded'));pane.classList.toggle('pane-expanded',expanded);button.setAttribute('aria-label',(expanded?'还原':'放大')+pane.querySelector('h3')!.textContent);}
    if(button.id==='workspace-reset'){workspace.querySelectorAll('.pane-collapsed,.pane-expanded').forEach(node=>node.classList.remove('pane-collapsed','pane-expanded'));workspace.querySelectorAll<HTMLButtonElement>('[data-pane-collapse]').forEach(node=>{node.setAttribute('aria-expanded','true');node.textContent='−';node.setAttribute('aria-label','收起'+node.closest('section,aside')!.querySelector('h3')!.textContent);});workspace.querySelectorAll<HTMLButtonElement>('[data-pane-expand]').forEach(node=>node.setAttribute('aria-label','放大'+node.closest('section,aside')!.querySelector('h3')!.textContent));workspace.dataset.equalColumns='false';}
    if(button.id==='workspace-layout'){workspace.dataset.equalColumns=String(workspace.dataset.equalColumns!=='true');}
  },{signal});
  document.addEventListener('keydown',event=>{if(workspace.isConnected && event.key==='Escape')workspace.querySelectorAll('.pane-expanded [data-pane-expand]').forEach(node=>(node as HTMLButtonElement).click());},{signal});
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
