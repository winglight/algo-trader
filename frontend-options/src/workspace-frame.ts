import { currentDteLabel, bindCurrentDte } from './current-dte';
import {optionLegIcons} from './option-leg-icons';
import {workspaceSpec,workspaceName} from './workspace-model';
import {bindModelReadouts} from './workspace-model-readouts';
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

export {workspaceGuide} from './workspace-guide';

export function workspaceSummary(item:Row,esc:Escape){
  const plan=row(item.plan),spec=workspaceSpec(item),policy=row(spec.entry_policy),exit=row(spec.exit_policy);
  const selection=row(row(item.origin).selection),legs=rows(spec.legs),draftMode=!plan.spec || !!item.draft && spec.plan_version!==plan.version;
  const metric=(id:string,label:string,value:unknown,note:string)=>`<div><label>${label}</label><strong data-workspace-${id}>${esc(value)}</strong><small data-workspace-${id}-note ${draftMode && ['net','stop'].includes(id)?'hidden':''}>${note}</small></div>`;
  return `<section class="card workspace-overview" aria-label="组合状态摘要"><div class="card-title"><h3>${esc(workspaceName(item))}${optionLegIcons(spec.legs)}</h3><span class="badge">${draftMode?'价格待确认':'已保存计划 v'+esc(plan.version)}</span><small>${esc(row(item.execution_target).broker)} · ${esc(row(item.execution_target).environment)}</small></div><div class="workspace-metrics">
    <div data-underlying-metric><label>${esc(selection.underlying ?? row(legs[0]?.contract).underlying)} · Bid / Ask / Price</label><strong data-underlying-summary>— / — / —</strong></div><div data-archived-trades hidden><label>本轮实际成交</label><strong data-archived-trade-count></strong><small>开平仓明细见归档表</small></div>
    <div><label>当前 DTE</label><strong data-current-dte>${esc(currentDteLabel(legs))}</strong><small>纽约自然日 · 非快照值</small></div>
    ${metric('quantity','实际数量 / 合约张数',draftMode?legs.map(()=>0).join(' / '):'—',`· ${legs.length} 合约${draftMode?'':' · 读取本轮归属数量'}`)}
    ${metric('net','净浮盈 · 当前清算参考','—','实际现金流与持仓清算参考 · 未计未来平仓费')}
    ${metric('stop','有效 SL · 期权 / 净价',draftMode?'未激活':'—','计划止损不代表已激活保护')}
    ${metric('next','下一必须动作',time(policy.entry_deadline) ?? '待设置','每日开仓窗口截止')}
    </div><div class="workspace-overview-foot"><div><span data-workspace-health>${draftMode?'尚无持仓':'正在读取本轮状态'}</span><span aria-hidden="true"> · </span><span data-underlying-summary-time>等待本地行情</span></div><span>绝对最晚持仓 ${esc(time(exit.due_at) ?? '待设置')}</span></div></section>`;
}

export function workspaceFooter(item:Row,esc:Escape){
  if(item.status==='RUNNING' && row(item.plan).spec)return archiveMarkup(panelHead,item)+positionMarkup(panelHead,row(row(item.plan).spec).legs)+`<section id="workspace-market" class="card workspace-pane">${panelHead('workspace-market','行情工作区 · 底层 / 组合')}<div class="workspace-pane-body pad">${marketMarkup({...item,draft:null},esc)}</div></section>`;
  return `${row(item.plan).spec && !item.draft?archiveMarkup(panelHead,item)+positionMarkup(panelHead,row(row(item.plan).spec).legs):row(item.plan).spec && row(row(item.draft).spec).plan_version===row(item.plan).version?archiveMarkup(panelHead,item)+positionMarkup(panelHead,row(row(item.plan).spec).legs):''}<section id="workspace-market" class="card workspace-pane">${panelHead('workspace-market','行情工作区 · 底层 / 组合')}<div class="workspace-pane-body pad">${marketMarkup(item,esc)}</div></section>`;
}

export function workspaceOrigin(item:Row,esc:Escape){
  const origin=row(item.origin),selection=row(origin.selection);
  if(!origin.selection)return '';
  const fact=(label:string,value:unknown)=>`<div><dt>${label}</dt><dd>${esc(value??'—')}</dd></div>`;
  return `<footer class="workspace-origin"><div>研究来源 ${optionLegIcons(selection.legs,{compact:true})}${esc(selection.strategy_id??'—')} v${esc(selection.strategy_version??'—')} · ${esc(selection.selection_id??'—')}<small>本地计划、权限及真实持仓独立；云端参考不是当前执行价。</small></div><button type="button" data-open-origin>查看来源</button></footer><dialog id="workspace-origin-dialog" class="proposal-dialog" aria-labelledby="workspace-origin-title"><header><h2 id="workspace-origin-title">研究来源 · 已接受的合约快照${optionLegIcons(selection.legs)}</h2><button type="button" data-close-origin aria-label="关闭研究来源">×</button></header><dl class="plan-facts">${fact('研究策略',selection.strategy_id)}${fact('策略版本',selection.strategy_version)}${fact('选择 ID',selection.selection_id)}${fact('结构',selection.structure)}${fact('发行方',origin.issuer)}${fact('组合包',origin.bundle_id)}${fact('导入 ID',origin.import_id)}${fact('来源 hash',selection.content_hash)}${fact('本地复核 hash',origin.review_hash)}</dl><p class="section-note">这里只展示接受时保留的来源。当前价格、交易设置和执行授权由本地系统独立核对。</p><footer><button type="button" data-close-origin>返回工作区</button></footer></dialog>`;
}

export function bindWorkspaceFrame(item:Row,signal:AbortSignal,esc:Escape){
  const workspace=document.querySelector<HTMLElement>('.confirmed-workspace,.analysis-workspace');if(!workspace)return;
  bindCurrentDte(workspace, rows(workspaceSpec(item).legs), signal);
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
  workspace.querySelector<HTMLButtonElement>('[data-stage-collapse]')?.addEventListener('click',event=>{
    const button=event.currentTarget as HTMLButtonElement,description=workspace.querySelector<HTMLElement>('.workspace-stage-notice p')!;
    description.hidden=!description.hidden;button.setAttribute('aria-expanded',String(!description.hidden));button.textContent=description.hidden?'+':'−';
  },{signal});
  if(workspace.dataset.experience!=='v2')bindWorkspaceLayout(workspace,item,signal);
  const activeItem=item.status==='RUNNING' && row(item.plan).spec?{...item,draft:null}:item;
  if(!workspace.classList.contains('analysis-workspace') || activeItem!==item){bindWorkspaceFacts(workspace,activeItem,signal,esc);bindWorkspaceArchive(workspace,activeItem,signal,esc);}
  bindMarket(workspace,activeItem,signal,esc);
  bindModelReadouts(workspace,item,signal);
}
