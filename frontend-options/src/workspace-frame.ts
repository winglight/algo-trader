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
    </div></div></section><section id="workspace-events" class="card workspace-pane">${panelHead('workspace-events','事件与审计')}<div class="workspace-pane-body pad"><p class="section-note">查看本组合已保留的保存、确认和状态变化记录。</p><a class="button" data-nav href="/options/audit?aggregate_id=${encodeURIComponent(String(item.basket_id))}">查看本组合操作事件 →</a></div></section>`;
}

export function bindWorkspaceFrame(signal:AbortSignal){
  const workspace=document.querySelector<HTMLElement>('.confirmed-workspace');if(!workspace)return;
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
