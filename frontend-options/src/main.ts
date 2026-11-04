import {createEventInvalidation} from './event-invalidation';
import {basketDisplayName} from './basket-display';
import {funnelPage,bindFunnel} from './funnel-page';
import {tradeSummary} from './trade-summary';
import {bindPositionStrip} from './position-strip';
import {optionLegIcons,summaryLegs} from './option-leg-icons';
import './option-leg-icons.css';
import {dte} from './contract-labels';
import {workspaceSpec,workspaceName} from './workspace-model';
import {prepareWorkspaceExperience,consumeWorkspacePriceIntent} from './workspace-experience';
import {protectionObservation} from './protection-observation';
import {accountLimitsPanel,bindAccountLimits} from './account-limits';
import {archivePreview,bindArchivePreview} from './archive-preview';
import {readFailureMarkup} from './read-recovery';
import {ApiError,request,restoreSession,subscribeSession} from './api';
import {followVisibleEvents} from './event-sync';
import {importActions,bindImportActions} from './import-actions';
import {planActions,bindPlanActions} from './plan-actions';
import {bindWorkspaceFrame,workspaceGuide} from './workspace-frame';
import {bindWorkspaceChrome} from './workspace-chrome';
import {bindWorkspaceNavigation,invalidateWorkspaceNavigation} from './workspace-navigation';
import {roundActions,bindRoundActions} from './round-actions';
import {executionPanel,bindExecutionPanel} from './execution-panel';
import {calendarList,calendarDetail} from './calendar-page';
import {healthPage} from './operations-page';
import {auditTabs,auditList,auditDetail,bindAuditFilters} from './audit-page';
import {bindPreflight} from './preflight';
import {performancePage,bindPerformanceFilters,bindPerformanceSort,bindPerformanceDrill} from './performance-page';
import {settingsPage,settingsUnavailable,bindSettings,researchBatchDetail} from './settings-page';
import {downloadDiagnostics} from './api';
import {bindPerformanceExport} from './performance-export';
import {listFilters,bindListFilters} from './list-filters';
import {accountPage,bindAccountPage} from './account-page';
import {installedTemplates,bindInstalledTemplates} from './installed-templates';
import './style.css';
import {bindSidebar} from './sidebar';
import './sidebar.css';
import {cloudSelectionCards} from './cloud-catalog';
import {basketLibrary,bindBasketLibrary} from './basket-library';
import {bindInboxList} from './inbox-list';
import {importStages,importReview,bindImportCharts,loadCloudReference,importStateLabel} from './import-review';

type Row=Record<string,unknown>;
type Page={rounds?:Row,counts?:Row,items:Row[],next_cursor:string|null,projection_revision?:number,as_of?:string};
const root=document.querySelector<HTMLDivElement>('#app')!;
const object=(value:unknown):Row=>value && typeof value==='object' && !Array.isArray(value)?value as Row:{};
const array=(value:unknown):unknown[]=>Array.isArray(value)?value:[];
const text=(value:unknown)=>value===undefined || value===null?'—':String(value);
const esc=(value:unknown)=>text(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]!));
const labels:Record<string,string>={inbox:'导入与本地复核',baskets:'本地交易组合',rounds:'交易轮次',orders:'订单与对账',calendar:'到期与动作日历',accounts:'账户与 Adapter 能力',templates:'本地已安装模型',health:'运行健康',audit:'交易审计 Audit',analysis:'交易全流程分析',performance:'本地方案绩效',settings:'研究数据回传'};
const status:Record<string,string>={RECEIVED:'待复核',REVIEW_PENDING:'复核中',REVIEWED:'已复核',ACCEPTED:'已接受',DRAFT:'未保存',READY:'已保存',RUNNING:'运行中',
  PREPARING:'准备中',WAITING_TRIGGER:'等待入场条件',OPEN_ACCEPTED:'开仓已受理',PROTECTED:'保护中',CLOSED:'已结束',CANCELED:'已取消',BLOCKED:'已阻断',UNKNOWN:'待对账'};
let controller=new AbortController(),detailController=new AbortController(), generation=0, selected='', selectedDate:string|undefined, section='inbox', lastCursor=0, dirty=false;
let liveRound:Row|undefined,contentRevision:number|undefined;
let refreshInbox:(()=>Promise<void>)|undefined;
let refreshBaskets:(()=>Promise<void>)|undefined;
const auditCursors=new Map<string,string>();
const auditView=()=>new URLSearchParams(location.search).get('view')==='health'?'health':'logs';
const auditSection=()=>['audit','rounds','orders','calendar','health'].includes(section);
function auditScope(search:URLSearchParams){const scope=new URLSearchParams(search);scope.delete('cursor');scope.delete('limit');scope.sort();return scope.toString();}
const badge=(value:unknown)=>`<span class="badge">${esc(status[text(value)] || value)}</span>`;
const stateBadge=(item:Record<string,unknown>)=>badge(item.state==='PREPARING' &&
  (object(item.resolution).state==='WAITING' || array(item.reasons).some(code=>code==='ENTRY_TRIGGER_NOT_MET' || code==='ENTRY_UNDERLYING_TRIGGER_NOT_MET'))
  ?'WAITING_TRIGGER':item.status ?? item.state);
const fact=(label:string,value:unknown)=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`;
function target(value:unknown){const context=object(value);return `<div class="context">${esc(context.broker)} · ${esc(context.environment)} · ${esc(context.account_id)}</div>`;}
function legs(values:unknown){return `<div class="table-wrap"><table><thead><tr><th>标的</th><th>到期日 / DTE</th><th>类型</th><th>执行价</th><th>比例 / 实际张数</th><th>合约身份</th></tr></thead><tbody>${array(values).map(value=>{const leg=object(value),contract=object(leg.contract);return `<tr><td>${esc(contract.underlying)}</td><td>${esc(contract.expiry)} · ${esc(dte(contract.expiry))}DTE</td><td>${esc(contract.right)}</td><td>${esc(contract.strike)}</td><td>${esc(leg.ratio ?? leg.signed_contracts ?? leg.contracts)}</td><td class="mono">${esc(contract.contract_id ?? leg.contract_id)}</td></tr>`;}).join('')}</tbody></table></div>`;}
function reasons(values:unknown){const items=array(values);return items.length?`<ul class="reasons">${items.map(value=>`<li>${esc(value)}</li>`).join('')}</ul>`:'';}
function notice(message:string,error=false){const node=document.querySelector<HTMLElement>('#notice');if(node){node.textContent=message;node.className=error?'notice error':'notice';}}

const icons:Record<string,string>={inbox:'↧',baskets:'▣',rounds:'≋',orders:'≡',calendar:'▦',accounts:'⇆',templates:'◇',health:'◌',audit:'≣',analysis:'◴',performance:'▥',settings:'⇡'};
function navigation(){
  const groups:[string,string[]][]=[['',['inbox','baskets','performance','analysis','settings','templates']],['服务查询与运行',['audit','accounts']]];
  return groups.map(([title,keys],index)=>`${title?`<div class="navgroup">${title}</div>`:''}${keys.map(key=>`<a href="/options/${key}" aria-label="${labels[key]}" title="${labels[key]}" data-nav class="${key===section?'active':''}"><span class="navicon" aria-hidden="true">${icons[key]}</span><span class="navlabel">${labels[key]}</span></a>`).join('')}${index===0?'<div class="navgroup">独立工作区</div><div class="sidelist" data-workspace-navigation aria-label="独立工作区">正在读取组合目录…</div>':''}`).join('');
}
function pageActions(){
  return section==='inbox'?'<button id="open-cloud-import" class="primary">导入组合包</button>':section==='baskets'?'<button id="refresh">刷新</button><a class="button" data-nav href="/options/performance">方案绩效 ↗</a><a class="button primary" data-nav href="/options/inbox">＋ 导入云端组合</a>':section==='analysis'?'':'<button id="refresh">刷新</button>';
}
function setPageTitle(title:string,legs?:unknown){
  const heading=document.querySelector<HTMLElement>('#page-title')!;
  heading.innerHTML=esc(title)+(legs?optionLegIcons(legs,{compact:true,focusable:false}):'');heading.title=title;
}
function pendingPage(){
  const headings=section==='analysis'?['研究与选择','交易执行与损益','决策归因']:section==='performance'?['方案表现','成交与费用']:section==='baskets'?['交易组合','计划与执行状态']:[labels[section],'数据明细'];
  return `<div class="page-data-pending" role="status"><span>正在后台查询数据，页面导航可正常使用</span><div class="pending-summary">${headings.map(title=>`<section class="card pad"><h2>${title}</h2><div class="data-placeholder" aria-hidden="true"></div></section>`).join('')}</div><div class="table-wrap"><table><thead><tr><th>${section==='audit'?'交易组合 / 日志':'名称 / 对象'}</th><th>状态</th><th>更新时间</th></tr></thead><tbody>${[0,1,2,3].map(()=>'<tr><td><div class="data-placeholder"></div></td><td>—</td><td>—</td></tr>').join('')}</tbody></table></div></div>`;
}
function skeleton(){
  // Keep the navigation's scroll/focus owners mounted; only the right pane changes.
  if(!root.querySelector('.layout'))root.innerHTML=`<div class="layout"><aside class="sidebar" id="options-sidebar"><button type="button" class="sidebar-toggle" data-sidebar-toggle aria-controls="options-sidebar" aria-expanded="true" aria-label="收起菜单侧栏">‹</button><a class="brand" href="/" aria-label="ATI交易系统" title="ATI交易系统"><b>ATI</b><span class="brand-name">交易系统</span></a><nav aria-label="本地期权导航">${navigation()}</nav><div class="sidebarfoot"><span class="badge">LOCAL</span><p>交易状态来自本地服务。关闭页面后，已有保护继续运行。</p><a href="/">返回主界面 ↗</a></div></aside><div class="shell"></div></div>${workspaceGuide()}`;
  bindSidebar(root);
  root.querySelectorAll<HTMLAnchorElement>('.sidebar nav > a[data-nav], .sidebar a.sideworkspace').forEach(link=>{
    const active=link.classList.contains('sideworkspace')
      ?link.pathname===location.pathname.replace(/\/$/,'')
      :link.getAttribute('href')===`/options/${auditSection()?'audit':section}`;
    link.classList.toggle('active',active);
    if(active)link.setAttribute('aria-current','page');else link.removeAttribute('aria-current');
  });
  root.querySelector<HTMLElement>('.shell')!.innerHTML=`<header class="topbar"><h1 id="page-title">${labels[section]}</h1><div class="topbar-actions" id="page-actions">${pageActions()}</div><a href="/">返回主界面 ↗</a></header><main><div id="notice" role="status"></div>${section==='inbox'?importStages()+'<dialog id="cloud-import-dialog" class="cloud-import-dialog"><header><h2>导入 Studio 研究组合</h2><button id="close-cloud-import" aria-label="关闭导入组合包">×</button></header><section id="cloud-catalog-host"></section></dialog><div class="inbox-layout">':''}<section id="content" class="panel" aria-busy="true">${pendingPage()}</section><section id="detail" class="panel" hidden></section>${section==='inbox'?'</div>':''}</main>`;
}
function filters(){return listFilters(section);}
const libraryMarkup=(page:Page)=>basketLibrary(page,esc,badge,new URLSearchParams(location.search))+`<footer>${page.next_cursor?'<button id="next">下一页组合</button>':''}</footer>`;
function list(page:Page){contentRevision=page.projection_revision;const path=section==='inbox'?'imports':section==='orders'?'rounds':section, idField=section==='inbox'?'import_id':section==='baskets'?'basket_id':'round_id';
  document.querySelector('#content')!.innerHTML=section==='accounts'?accountPage(page,esc):section==='templates'?filters()+installedTemplates(page,esc):section==='settings'?settingsPage(page,esc):section==='analysis'?funnelPage(page,esc):section==='performance'?performancePage(page,esc):section==='health'?healthPage(page,esc):section==='audit'?auditTabs(auditView(),new URLSearchParams(location.search))+(auditView()==='health'?healthPage(page,esc):auditList(page,esc,new URLSearchParams(location.search))):section==='calendar'?filters()+calendarList(page,esc):section==='baskets'?libraryMarkup(page):section==='inbox'?'':filters()+(!page.items.length?`<div class="empty"><h2>暂无${labels[section]}</h2><p>${section==='inbox'?'从 Studio 交付方案后，在这里复核并接受。':'接受方案并创建本地交易计划后，记录会显示在这里。'}</p></div>`:
    `<div class="table-wrap"><table><thead><tr><th>对象</th><th>账户 / 环境</th><th>状态</th><th>版本 / 轮次</th>${section==='orders'?'<th>最近归属张数</th>':''}<th>创建时间</th><th></th></tr></thead><tbody>${page.items.map(item=>`<tr><td><strong>${esc(basketDisplayName(item))}</strong>${optionLegIcons(summaryLegs(item))}</td><td>${section==='inbox'&&!item.execution_target?'尚未绑定 · '+esc(item.environment):target(item.execution_target)}</td><td>${stateBadge(item)}</td><td>${esc(item.plan_version ?? item.resource_version)}${item.round_no?' / '+esc(item.round_no):''}</td>${section==='orders'?`<td>${array(object(item.protection).actual_legs).length?array(object(item.protection).actual_legs).map(value=>esc(object(value).signed_contracts)).join(' / '):'待观察'}</td>`:''}<td>${esc(item.created_at)}</td><td><button data-detail="${esc(item[idField])}" data-path="${path}">查看</button></td></tr>`).join('')}</tbody></table></div>`)+
    `<footer><span>更新于 ${esc(page.as_of)}</span>${page.next_cursor?`<button id="next">下一页</button>`:''}</footer>`;
  if(section==='accounts'||section==='settings'){
    document.querySelector('#content')!.insertAdjacentHTML('afterbegin',accountLimitsPanel());
    bindAccountLimits(controller.signal,esc,error=>notice(error instanceof Error?error.message:'限额操作未完成',true),()=>{dirty=true;});
  }
  document.querySelector('#content')!.setAttribute('aria-busy','false');

  if(section==='inbox')refreshInbox=bindInboxList(document.querySelector<HTMLElement>('#content')!,page,controller.signal,esc);
  if(section==='baskets')refreshBaskets=bindBasketUpdates(page);
  if(section==='accounts')bindAccountPage(page,controller.signal,esc);
  if(section==='health' || section==='audit' && auditView()==='health')bindPreflight(controller.signal,esc);
  if(section==='audit' && auditView()==='logs')bindAuditFilters(controller.signal,navigate);
  if(section==='analysis')bindFunnel(page,controller.signal,notice,navigate);
  if(section==='performance'){bindPerformanceFilters(controller.signal,navigate);bindPerformanceSort(controller.signal,navigate);bindPerformanceDrill(controller.signal,esc);}
  if(section==='templates')bindInstalledTemplates(controller.signal,esc,error=>notice(error instanceof Error?error.message:'定义读取失败',true),load);
  if(section==='settings')bindSettings(page,controller.signal,esc,load,error=>notice(error instanceof Error?error.message:'设置未保存',true),()=>{dirty=true;});
  bindDiagnostics(controller.signal,document.querySelector('#content')!);
  if(section!=='audit')bindListFilters(section,controller.signal,error=>notice(error instanceof Error?error.message:'导出失败',true));
  const search=new URLSearchParams(location.search);
  for(const name of ['underlying','account_id','status','from_date','to_date','plan_version','kind','event_type','aggregate_id']){const field=document.querySelector<HTMLInputElement|HTMLSelectElement>(`[name="${name}"]`);if(field) field.value=search.get(name) || '';}
  bindPerformanceExport(controller.signal,notice);
  document.querySelector('#next')?.addEventListener('click',()=>{
    const next=section==='health'?object(page.rounds).next_cursor:page.next_cursor;if(!next)return;
    if(section==='audit'){
      auditCursors.set(auditScope(search)+'|'+String(next),search.get('cursor')||'');
    }
    search.set('cursor',String(next));navigate(`/options/${section}?${search}`);
  });
  const previousButton=document.querySelector<HTMLButtonElement>('#previous');
  if(previousButton && search.has('cursor') && !auditCursors.has(auditScope(search)+'|'+search.get('cursor')))previousButton.textContent='返回首页';
  previousButton?.addEventListener('click',()=>{
    const cursor=auditCursors.get(auditScope(search)+'|'+search.get('cursor'));
    if(cursor)search.set('cursor',cursor);else search.delete('cursor');
    navigate(`/options/audit?${search}`);
  });
}

function bindBasketUpdates(initial:Page){
  const host=document.querySelector<HTMLElement>('#content')!,signal=controller.signal;
  const query=new URLSearchParams(location.search);query.set('limit','50');
  let binding=new AbortController(),busy=false,requested=false,lastMarkup=libraryMarkup(initial);
  signal.addEventListener('abort',()=>binding.abort(),{once:true});
  bindBasketLibrary(binding.signal);
  const editing=()=>dirty||!!root.querySelector('dialog[open]');
  return async()=>{
    if(signal.aborted)return;
    requested=true;if(busy)return;busy=true;
    try{
      while(requested&&!signal.aborted){
        requested=false;
        if(editing()){notice('组合状态已更新，已保留当前操作；可关闭弹窗后刷新。');return;}
        const page=await request<Page>('/baskets?'+query,signal);
        if(signal.aborted||!host.isConnected)return;
        if(editing()){notice('组合状态已更新，已保留当前操作；可关闭弹窗后刷新。');return;}
        const markup=libraryMarkup(page);contentRevision=page.projection_revision;
        if(markup===lastMarkup)continue;
        const focused=document.activeElement,attrs=['href','data-detail','data-reselect-basket'];
        const identity=focused instanceof HTMLElement&&host.contains(focused)?attrs.map(name=>[name,focused.getAttribute(name)] as const).find(([,value])=>value!==null):undefined;
        const scroll=window.scrollY;
        binding.abort();binding=new AbortController();host.innerHTML=markup;lastMarkup=markup;
        bindBasketLibrary(binding.signal);
        host.querySelector('#next')?.addEventListener('click',()=>{const next=new URLSearchParams(query);next.set('cursor',String(page.next_cursor));navigate('/options/baskets?'+next);},{signal:binding.signal});
        if(identity)Array.from(host.querySelectorAll<HTMLElement>('a,button')).find(node=>node.getAttribute(identity[0])===identity[1])?.focus({preventScroll:true});
        window.scrollTo({top:scroll,behavior:'instant'});
      }
    }catch(error){if(!signal.aborted)notice(error instanceof Error?error.message:'组合列表暂时无法更新，已保留当前内容。',true);}
    finally{busy=false;}
  };
}
function bindDiagnostics(signal:AbortSignal,scope:ParentNode){
  scope.querySelectorAll<HTMLButtonElement>('[data-diagnostics]').forEach(button=>button.addEventListener('click',async()=>{
    button.disabled=true;try{await downloadDiagnostics(button.dataset.diagnostics || undefined,signal);}
    catch(error){if(!signal.aborted)notice(error instanceof Error?error.message:'诊断下载失败',true);}
    finally{if(button.isConnected)button.disabled=false;}
  },{signal}));
}
function bindInboxImport(){
  if(section==='inbox'){
    const dialog=document.querySelector<HTMLDialogElement>('#cloud-import-dialog')!,host=document.querySelector('#cloud-catalog-host')!;
    let catalogController=new AbortController();
    const close=document.querySelector<HTMLButtonElement>('#close-cloud-import')!;
    document.querySelector('#open-cloud-import')?.addEventListener('click',()=>{
      catalogController.abort();catalogController=new AbortController();
      controller.signal.addEventListener('abort',()=>catalogController.abort(),{once:true});
      const catalog=document.createElement('section');catalog.className='cloud-catalog';catalog.setAttribute('aria-label','云端研究组合');host.replaceChildren(catalog);
      dialog.showModal();
      void cloudSelectionCards(catalog,catalogController.signal,esc,id=>{dialog.close();selected=id;void load(true);},value=>{dirty=value;close.disabled=value;});
    });
    close.addEventListener('click',()=>dialog.close());
    dialog.addEventListener('cancel',event=>{if(dirty)event.preventDefault();});
    dialog.addEventListener('close',()=>catalogController.abort());
  }
}
async function details(id:string,path:string,tradeDate?:string){const revision=generation;selected=id;selectedDate=tradeDate;if(!document.querySelector<HTMLDialogElement>('#cloud-import-dialog')?.open)dirty=false;detailController.abort();detailController=new AbortController();const detailSignal=detailController.signal;
  const panel=document.querySelector<HTMLElement>('#detail')!,newDetail=panel.hidden || panel.dataset.object!==id;panel.hidden=false;delete panel.dataset.guideState;delete panel.dataset.guideConfirmed;panel.innerHTML=pendingPage();
  try{const endpoint=path==='calendar'?`/baskets/${encodeURIComponent(id)}/calendar${tradeDate?'?trade_date='+encodeURIComponent(tradeDate):''}`:`/${path}/${encodeURIComponent(id)}`;const item=await request<Row>(endpoint,detailSignal);if(revision!==generation || selected!==id)return;
    if(typeof item.projection_revision==='number')contentRevision=item.projection_revision;
    let body='';
    if(path==='research/batches'){body=researchBatchDetail(item,esc);
    }else if(path==='audit'){body=auditDetail(item,esc);
    }else if(path==='calendar'){body=calendarDetail(item,esc);
    }else if(path==='imports'){
      body=importReview(item,esc)+importActions(item,esc);
    }else if(path==='baskets' && new URLSearchParams(location.search).get('intent')==='archive'){
      setPageTitle(workspaceName(item),workspaceSpec(item).legs);
      body=archivePreview(item,esc);
    }else if(path==='baskets'){const plan=object(item.plan),draft=object(item.draft),spec=workspaceSpec(item),selection=object(object(item.origin).selection);
      const confirmed=!!plan.spec,unconfirmed=!!draft.spec && spec.plan_version!==plan.version,running=item.status==='RUNNING';
      const structures:Record<string,string>={LONG_CALL:'买入看涨',LONG_PUT:'买入看跌',CALL_DEBIT_VERTICAL:'看涨借记价差',PUT_DEBIT_VERTICAL:'看跌借记价差',CALL_CREDIT_VERTICAL:'看涨贷记价差',PUT_CREDIT_VERTICAL:'看跌贷记价差',STRADDLE:'跨式',STRANGLE:'宽跨式',BUTTERFLY:'蝶式',IRON_CONDOR:'铁鹰式',IRON_BUTTERFLY:'铁蝶式'};
      setPageTitle(workspaceName(item),spec.legs);
      body=`${spec.legs?'':`<div class="workspace-title"><div><div class="workspace-caption">${esc(structures[text(selection.structure)] ?? selection.structure)} · ${target(item.execution_target)}</div></div>${badge(running?'RUNNING':unconfirmed?'待确认新版本':confirmed?'已确认计划':item.status)}</div>`}
        ${spec.legs?'':`<div class="summary-grid"><div><dt>计划状态</dt><strong>${running?'运行中':unconfirmed?'下一版待确认':'草案'}</strong><small>确认后冻结本版参数</small></div><div><dt>计划版本</dt><strong>${esc(spec.plan_version ?? plan.version)}</strong><small>${confirmed?'当前确认 v'+esc(plan.version):'尚未确认'}</small></div><div><dt>本地交易组数</dt><strong>${esc(spec.groups)}</strong><small>${target(item.execution_target)}</small></div></div>`}
        `+planActions(item,esc);
    }else{const preparation=object(item.preparation),protection=object(item.protection ?? preparation.protection),session=object(protection.session);
      liveRound=item;
      body=`<div id="round-live-summary"><h2>交易轮次${optionLegIcons(object(object(item.entry_request).spec).legs)}</h2>${target(object(item.entry_request).context)}${stateBadge(item)}<dl>${fact('轮次 ID',item.round_id)}${fact('轮次',item.round_no)}${fact('保护状态',session.status)}${fact('有效止损',session.effective_stop_value)}${fact('关闭订单组',session.active_close_group_id)}${fact('资源版本',item.resource_version)}</dl>${reasons(item.reasons)}${reasons(protection.health_reasons)}</div>`;
      const requestSpec=object(object(item.entry_request).spec);
      body+=`<div id="round-live-positions">${array(session.actual_legs).length?`<h3>实际持仓</h3>${legs(array(session.actual_legs).map(value=>{const actual=object(value),frozen=array(requestSpec.legs).map(object).find(leg=>leg.leg_id===actual.leg_id);return {...actual,contract:frozen?.contract};}))}`:''}</div>`;
      body+=`<h3>本轮冻结计划${optionLegIcons(requestSpec.legs)}</h3><dl>${fact('计划版本',requestSpec.plan_version)}${fact('组数',requestSpec.groups)}${fact('入场截止',object(requestSpec.entry_policy).entry_deadline)}</dl>`;
      if(section==='orders'){
        const quantities=array(session.actual_legs).map(value=>esc(object(value).signed_contracts));
        body=`<div class="workspace-title"><div>${target(object(item.entry_request).context)}</div>${stateBadge(item)}</div>
          <div class="summary-grid"><div><dt>轮次</dt><strong>${esc(item.round_no)}${optionLegIcons(requestSpec.legs)}</strong><small>按冻结计划 v${esc(requestSpec.plan_version)} 查询</small></div><div><dt>最近保护观察张数</dt><strong>${quantities.length?quantities.join(' / '):'待观察'}</strong><small>当前精确数量见实际归属持仓标签</small></div><div><dt>有效止损值</dt><strong>${esc(session.effective_stop_value)}</strong><small>保护状态 ${esc(session.status)}</small></div></div>
          <details class="technical-details"><summary>轮次与计划信息</summary><dl>${fact('轮次 ID',item.round_id)}${fact('资源版本',item.resource_version)}${fact('冻结计划组数',requestSpec.groups)}${fact('入场截止',object(requestSpec.entry_policy).entry_deadline)}</dl></details>`;
      }
      if(typeof item.basket_id==='string' && item.basket_id)body+=`<p><a class="button" data-nav href="/options/baskets/${encodeURIComponent(item.basket_id)}?intent=archive">原组合归档（只读）${optionLegIcons(requestSpec.legs,{compact:true,focusable:false})} →</a></p>`;
      const performance=object(item.performance),noTrade=performance.outcome==='NO_TRADE';
      body+=`<section class="card pad"><h3>${noTrade?'本轮未成交 · 已结束':'本轮成交与损益'}</h3>${noTrade?'<p>成交 0 笔，没有产生持仓或交易损益。</p>':performance.round_id?`<div class="summary-grid"><div><dt>已实现毛收益 USD</dt><strong>${esc(performance.gross_pnl??'尚未平仓')}</strong></div><div><dt>费用 USD</dt><strong>${esc(performance.fees_cash??'待确认')}</strong></div><div><dt>已实现净收益 USD</dt><strong>${esc(performance.net_pnl??'待确认')}</strong></div></div><p>成交 ${esc(performance.fill_count)} 笔 · ${esc(performance.total_traded_contracts)} 张 · 开仓 ${esc(performance.opened_at)} · 平仓 ${esc(performance.closed_at??'尚未平仓')}</p><p>开仓现金流 ${esc(performance.entry_cashflow)} USD · 平仓现金流 ${esc(performance.exit_cashflow)} USD</p>${tradeSummary(performance.trade_legs as Row[],esc)}`:'<p>成交汇总正在更新；可在下方读取逐笔成交。</p>'}${performance.fee_basis==='ALPACA_PAPER_ZERO_FEES'?'<p class="section-note">Alpaca 模拟账户：佣金 0，不模拟监管费；模拟费用不代表实盘费用。</p>':''}</section>`;
      body+=(item.state==='CLOSED'?'':protectionObservation(item,esc))+executionPanel(requestSpec.legs);
      if(section!=='orders' && item.state!=='CLOSED')body+=roundActions();
    }
    panel.className=path==='imports'?'panel':'detail-workspace';
    document.querySelector<HTMLElement>('#content')!.hidden=path!=='imports';
    document.querySelectorAll<HTMLElement>('.received-packet').forEach(button=>button.classList.toggle('active',button.dataset.detail===id));
    if(path!=='imports')document.querySelector('#page-actions')!.innerHTML=`<button id="close-detail">${path==='baskets'?'返回组合库':'返回列表'}</button>`;
    panel.innerHTML=body;
    bindDiagnostics(detailSignal,panel);
    panel.dataset.object=id;
    panel.dataset.version=String(item.resource_version ?? 0);
    panel.dataset.roundId=String(object(item.current_round).round_id||'');
    panel.dataset.guideState=String(item.state??item.status??'UNKNOWN');panel.dataset.guideKind=path;panel.dataset.guideConfirmed=String(!!object(item.plan).spec);
    if(path==='baskets' && newDetail)window.scrollTo({top:0,behavior:'instant'});
    if(path==='imports')bindImportCharts(item,detailSignal,esc);
    if(path==='imports')void loadCloudReference(item,detailSignal,esc);
    if(path==='imports')bindImportActions(item,detailSignal,esc,()=>details(id,path),error=>notice(error instanceof Error?error.message:'操作未完成',true));
    const settingsOnly=path==='baskets' && new URLSearchParams(location.search).get('intent')==='settings';
    const archiveOnly=path==='baskets' && new URLSearchParams(location.search).get('intent')==='archive';
    if(archiveOnly)bindArchivePreview(panel,detailSignal);
    if(path==='baskets' && !archiveOnly)prepareWorkspaceExperience(panel,item,detailSignal,esc);
    if(path==='baskets' && !settingsOnly && !archiveOnly){bindWorkspaceFrame(item,detailSignal,esc);bindPositionStrip(panel,item,detailSignal,esc);}
    if(path==='baskets' && !archiveOnly)bindPlanActions(item,detailSignal,esc,()=>details(id,path),error=>notice(error instanceof Error?error.message:'操作未完成',true),()=>{dirty=true;},navigate);
    if(settingsOnly){
      (document.querySelector<HTMLButtonElement>('[data-open-plan]')||document.querySelector<HTMLButtonElement>('#workspace-settings'))?.click();
      const dialog=document.querySelector<HTMLDialogElement>('#trade-settings');
      dialog?.addEventListener('close',()=>navigate('/options/baskets'),{signal:detailSignal,once:true});
      dialog?.addEventListener('cancel',()=>{if(!dialog.open)navigate('/options/baskets');},{signal:detailSignal,once:true});
    }
    if(path==='baskets' && new URLSearchParams(location.search).get('intent')==='plan'){document.querySelector<HTMLButtonElement>('[data-open-plan]')?.click();consumeWorkspacePriceIntent(panel,item);}
    if(path==='rounds'){
      bindExecutionPanel(item,detailSignal,esc,section==='orders' || item.state==='CLOSED');
      if(section!=='orders' && item.state!=='CLOSED')bindRoundActions(item,detailSignal,esc,error=>notice(error instanceof Error?error.message:'操作未完成',true),()=>{dirty=true;});
    }
    document.querySelector('#close-detail')?.addEventListener('click',()=>{if(section==='baskets'){navigate(new URLSearchParams(location.search).get('intent')==='archive'?'/options/baskets?status=ARCHIVED':'/options/baskets');return;}if(auditSection() && location.pathname.split('/').filter(Boolean).length>2){navigate('/options/audit');return;}selected='';detailController.abort();panel.hidden=true;document.querySelector<HTMLElement>('#content')!.hidden=false;document.querySelector('#page-actions')!.innerHTML=pageActions();setPageTitle(labels[section]);});
  }catch(error){if(!detailSignal.aborted){
    const message=error instanceof Error?error.message:'读取失败';
    if(path==='baskets'){
      panel.hidden=false;document.querySelector<HTMLElement>('#content')!.hidden=true;
      panel.innerHTML=`<section class="empty"><h2>交易详情暂时无法读取</h2><p>${esc(message)}</p><button type="button" id="retry-workspace">重新读取交易详情</button><a class="button" data-nav href="/options/baskets">返回组合库</a></section>`;
      panel.querySelector('#retry-workspace')!.addEventListener('click',()=>void load(true),{signal:detailSignal});
    }else if(auditSection() && location.pathname.split('/').filter(Boolean).length>2){
      panel.hidden=false;document.querySelector<HTMLElement>('#content')!.hidden=true;
      panel.innerHTML=`<section class="empty"><h2>详情暂时无法读取</h2><p>${esc(message)}</p><button id="retry-audit-detail">重新读取详情</button><a class="button" data-nav href="/options/audit">返回交易审计</a></section>`;
      panel.querySelector('#retry-audit-detail')!.addEventListener('click',()=>void details(id,path,tradeDate),{signal:detailSignal});
    }else{panel.hidden=true;document.querySelector<HTMLElement>('#content')!.hidden=false;}
    notice(message,true);
  }}
}
async function load(preserveSelection=false){if(location.pathname.startsWith('/options/notifications'))history.replaceState(null,'','/options/baskets');const previous=preserveSelection?selected:'',previousDate=selectedDate;detailController.abort();controller.abort();controller=new AbortController();const revision=++generation;
  let match=location.pathname.match(/^\/options\/(inbox|baskets|rounds|orders|calendar|accounts|templates|health|audit|performance|analysis|settings)(?:\/([^/]+))?\/?$/);
  if(match && !match[2] && ['rounds','orders','calendar','health'].includes(match[1])){
    const search=new URLSearchParams(location.search);search.delete('cursor');search.delete('limit');
    if(match[1]==='health')search.set('view','health');
    else search.set('category',({rounds:'trading',orders:'orders',calendar:'calendar'} as Record<string,string>)[match[1]]);
    history.replaceState(null,'','/options/audit?'+search);match=['','audit'];
  }
  section=match?.[1] || 'inbox';selected='';dirty=false;contentRevision=undefined;refreshInbox=undefined;refreshBaskets=undefined;skeleton();bindInboxImport();
  try{await restoreSession(controller.signal);}catch(error){if(revision!==generation||controller.signal.aborted)return;
    document.querySelector('#content')!.innerHTML=(section==='audit'?auditTabs(auditView(),new URLSearchParams(location.search)):'')+readFailureMarkup(error,esc);
    document.querySelector('#retry-list-read')?.addEventListener('click',()=>void load(),{signal:controller.signal});return;}
  if(revision!==generation||controller.signal.aborted)return;
  bindWorkspaceChrome(root,controller.signal,esc);
  const unfilteredLibrary=section==='baskets' && !match?.[2] && !previous && !location.search;
  if(!unfilteredLibrary)void bindWorkspaceNavigation(controller.signal,esc);
  try{const path=section==='inbox'?'imports':section==='orders'?'rounds':section==='health'||section==='audit'&&!match?.[2]&&auditView()==='health'?'operations/health':section==='accounts'?'accounts/current':section==='templates'?'templates/installed':section==='settings'?'consent':section==='analysis'?'performance/funnel':section,search=new URLSearchParams(location.search);search.set('limit',section==='inbox'||section==='audit'?'10':'50');if(section==='audit'){search.delete('view');if(auditView()==='health'){for(const key of [...search.keys()])search.delete(key);search.set('include_rounds','false');}else{if(!search.has('sort'))search.set('sort','severity');if(!search.has('direction'))search.set('direction','desc');}}if(section==='inbox')search.delete('cursor');if(section==='analysis'){search.delete('environment');search.delete('scope_id');search.delete('limit');}if(section==='analysis'&&!search.has('trade_date'))search.set('trade_date',new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date()));if(section==='performance'){
      search.set('executed_only','true');
      const scopedRounds=search.get('view')==='rounds'&&!!search.get('basket_id');
      if(!['structures','baskets'].includes(search.get('view')||'')&&!scopedRounds)search.set('view','structures');
      if(scopedRounds)search.set('include_position_legs','true');
      for(const name of ['account_id','broker','plan_id','plan_version','status','template_version'])search.delete(name);
      const canonical='/options/performance?'+search;history.replaceState(null,'',canonical);
    }
    if(section==='accounts')search.set('include_permissions','false');
    // Capture the event head concurrently; slow feed reads never block visible content.
    const detailId=match?.[2]?decodeURIComponent(match[2]):previous;
    // Basket details carry the durable event cursor from their own SQL read.
    // A separate event-head request adds work without improving that snapshot.
    const detailCursor=section==='baskets'&&!!detailId;
    const feedTask=section==='analysis'||section==='audit'||detailCursor?null:request<{projection_revision:number}>('/events?limit=1',controller.signal).then(feed=>({feed}),error=>({error}));
    if(detailId && ['baskets','audit','rounds','orders','calendar'].includes(section)){
      document.querySelector<HTMLElement>('#content')!.hidden=true;
      await details(detailId,section==='orders'?'rounds':path,section==='calendar'?search.get('trade_date')||undefined:previousDate);
    }else{
      const page=await request<Page>(`/${path}${section==='settings'?'':'?'+search}`,controller.signal);if(revision!==generation)return;list(page);
      if(unfilteredLibrary)void bindWorkspaceNavigation(controller.signal,esc,page);
      if(detailId)await details(detailId,section==='health'?'rounds':section==='settings'?'research/batches':path,previousDate);
      else if(section==='inbox' && page.items.length)await details(String(page.items[0].import_id),'imports');
    }
    if(section==='analysis'||section==='audit')return; // Statistics have no reconnect-driven reload.
    const feedResult=feedTask?await feedTask:typeof contentRevision==='number'?{feed:{projection_revision:contentRevision}}:
      await request<{projection_revision:number}>('/events?limit=1',controller.signal).then(feed=>({feed}),error=>({error}));
    if(revision!==generation)return;
    if('error' in feedResult){notice('实时状态暂不可用，请核对页面提示后重试。',true);return;}
    lastCursor=Math.min(feedResult.feed.projection_revision,contentRevision ?? feedResult.feed.projection_revision);
    const invalidation=createEventInvalidation();
    if(!['settings','archive'].includes(new URLSearchParams(location.search).get('intent')||''))void followVisibleEvents({signal:controller.signal,active:()=>revision===generation,
      cursor:()=>lastCursor,dirty:()=>dirty||!!root.querySelector('dialog[open]'),resetCursor:sequence=>{lastCursor=sequence;},reload:()=>{void load(true);},notice,
      recovered:message=>{document.dispatchEvent(new CustomEvent('options-stream-ready'));if(document.querySelector('#notice')?.textContent===message)notice('');},
      event:(event,sequence)=>{lastCursor=sequence;
        const update=object(event.payload),panel=document.querySelector<HTMLElement>('#detail');
        if(event.event_type==='control.state')document.dispatchEvent(new CustomEvent('options-control-state',{detail:update}));
        const changed=invalidation(event);
        if(changed.lifecycle)panel?.dispatchEvent(new window.Event('workspace-lifecycle-invalidated'));
        if(changed.positions)panel?.dispatchEvent(new CustomEvent('position-facts-updated',{detail:event}));
        if(changed.navigation){invalidateWorkspaceNavigation();void bindWorkspaceNavigation(controller.signal,esc);}
        if(section==='inbox' && ['import.state','basket.state'].includes(String(event.event_type)))void refreshInbox?.();
        if(event.event_type==='import.state' && section==='inbox'){
          const card=Array.from(document.querySelectorAll<HTMLElement>('.received-packet')).find(node=>node.dataset.detail===update.import_id);
          const label=card?.querySelector('.received-packet-state');if(label)label.textContent=importStateLabel(update.status);
          if(panel && !panel.hidden && panel.dataset.object===update.import_id && Number(update.resource_version)>Number(panel.dataset.version)){
            if(dirty||root.querySelector('dialog[open]'))notice('组合状态已更新，已保留当前操作。');
            else void details(String(update.import_id),'imports');
          }
          return;
        }
        // The inbox updates through its own list/detail observers. Unrelated
        // execution events must not ask users to refresh this automatic view.
        if(section==='inbox')return;
        if(event.event_type==='round.state' && liveRound && panel && panel.dataset.object===update.round_id && section==='rounds'){
          liveRound={...liveRound,...update};const state=object(update.protection),spec=object(object(liveRound.entry_request).spec);
          const summary=panel.querySelector('#round-live-summary');
          if(summary)summary.innerHTML=`<h2>交易轮次${optionLegIcons(spec.legs)}</h2>${target(object(liveRound.entry_request).context)}${stateBadge(liveRound)}<dl>${fact('轮次 ID',liveRound.round_id)}${fact('轮次',liveRound.round_no)}${fact('保护状态',state.status)}${fact('有效止损',state.effective_stop_value)}${fact('关闭订单组',state.active_close_group_id)}${fact('资源版本',update.resource_version)}</dl>${reasons(update.reasons)}${reasons(object(update.protection_observation).health_reasons)}`;
          const positions=panel.querySelector('#round-live-positions');
          if(positions)positions.innerHTML=`<h3>实际持仓</h3>${legs(array(state.actual_legs).map(value=>{const actual=object(value),frozen=array(spec.legs).map(object).find(leg=>leg.leg_id===actual.leg_id);return {...actual,contract:frozen?.contract};}))}`;
          const observation=panel.querySelector('.protection-observation');
          if(observation)observation.outerHTML=protectionObservation(liveRound,esc);
          return;
        }
        if(section==='baskets' && !selected && !dirty && changed.navigation){
          void refreshBaskets?.();return;
        }
        if(section==='baskets' && selected){
          const sameBasket=update.basket_id===selected || event.aggregate_type==='LocalBasket'&&event.aggregate_id===selected;
          const sameRound=update.round_id && update.round_id===panel?.dataset.roundId;
          if(sameBasket || sameRound)panel?.querySelector('#plan-actions')?.dispatchEvent(new CustomEvent('workspace-execution-state',{detail:update}));
          return;
        }
        if(dirty&&(changed.navigation||changed.positions))notice('交易状态已更新，已保留当前输入。');}});
  }catch(error){if(revision!==generation || controller.signal.aborted)return;if(section==='settings'&&error instanceof ApiError&&['EXCHANGE_UNCONFIGURED','RESEARCH_OWNER_REQUIRED'].includes(error.code)){document.querySelector('#content')!.innerHTML=accountLimitsPanel()+settingsUnavailable(error,esc);bindAccountLimits(controller.signal,esc,error=>notice(error instanceof Error?error.message:'限额操作未完成',true),()=>{dirty=true;});return;}document.querySelector('#content')!.innerHTML=(section==='audit'?auditTabs(auditView(),new URLSearchParams(location.search)):'')+readFailureMarkup(error,esc);document.querySelector('#retry-list-read')?.addEventListener('click',()=>void load(true),{signal:controller.signal});if(error instanceof ApiError)notice(auditSection()?error.message:error.code,true);}
}
function navigate(path:string){if(path===location.pathname+location.search)return;history.pushState(null,'',path);void load();}
document.addEventListener('click',event=>{const element=(event.target as Element).closest<HTMLElement>('a[data-nav],button');if(!element)return;
  if(element.matches('a[data-nav]')){event.preventDefault();navigate((element as HTMLAnchorElement).getAttribute('href')!);}
  if(element.dataset.calendar)void details(element.dataset.calendar,'calendar',element.dataset.calendarDate);
  if(element.id==='refresh'){invalidateWorkspaceNavigation();void load();}if(element.dataset.detail){
    if(element.dataset.path==='baskets')navigate('/options/baskets/'+encodeURIComponent(element.dataset.detail));
    else void details(element.dataset.detail,element.dataset.path!);
  }
});
document.addEventListener('submit',event=>{if((event.target as HTMLElement).id!=='filters')return;event.preventDefault();const data=new FormData(event.target as HTMLFormElement),search=new URLSearchParams();for(const[key,value]of data)if(value)search.set(key,String(value));navigate(`/options/${section}?${search}`);});
window.addEventListener('popstate',()=>void load());
subscribeSession(()=>{invalidateWorkspaceNavigation(true);if(section==='analysis'){controller.abort();detailController.abort();generation++;document.querySelector('#content')!.innerHTML='会话已结束，请重新登录后进入分析页面。';return;}void load();});
void load();

