import {optionLegIcons,optionLegLabel} from './option-leg-icons';
import {request,sessionSubject} from './api';
import {workspaceName} from './workspace-model';
type Row=Record<string,any>;
type Page={items:Row[];next_cursor:string|null};
let retained:{subject:string;page:Page}|undefined;
const rendered=new WeakMap<HTMLElement,{subject:string;markup:string}>();
let revision=0;
export function invalidateWorkspaceNavigation(clearVisible=false){
  retained=undefined;++revision;
  if(clearVisible){
    const host=document.querySelector<HTMLElement>('[data-workspace-navigation]');
    if(host){host.textContent='正在读取组合目录…';rendered.delete(host);}
  }
}
function selectWorkspace(host:HTMLElement){
  const selectedPath=location.pathname.replace(/\/$/,'');
  host.querySelectorAll<HTMLAnchorElement>('a.sideworkspace').forEach(link=>{
    const active=link.pathname===selectedPath;
    link.classList.toggle('active',active);
    if(active)link.setAttribute('aria-current','page');else link.removeAttribute('aria-current');
  });
}

/** This visible sidebar reads summaries only. Workspace details require a click. */
export async function bindWorkspaceNavigation(signal:AbortSignal,esc:(value:unknown)=>string,page?:Page){
  const host=document.querySelector<HTMLElement>('[data-workspace-navigation]');if(!host)return;
  const current=++revision;
  const subject=sessionSubject();
  if(rendered.get(host)?.subject!==subject){host.textContent='正在读取组合目录…';rendered.delete(host);}
  selectWorkspace(host);
  if(page)retained={subject,page};
  try{
    const summary=retained?.subject===subject?retained.page:await request<Page>('/baskets?limit=20',signal);
    if(signal.aborted || current!==revision || subject!==sessionSubject() || !host.isConnected)return;
    retained={subject,page:summary};
    const states:Record<string,string>={DRAFT:'草案',READY:'已确认',RUNNING:'运行中',RETIRED:'已归档'};
    const markup=(summary.items.slice(0,20).map(item=>{
      const name=workspaceName({origin:{selection:{underlying:item.underlying,structure:item.structure}}});
      const execution=item.execution_summary;
      const reasons=Array.isArray(execution?.reasons)?execution.reasons:[];
      const status=execution?.state==='BLOCKED'?'启动受阻':execution?.state==='PREPARING'&&reasons.includes('FEE_ESTIMATE_UNAVAILABLE')?'等待费用估算':states[item.status]??item.status;
      const detail=reasons.includes('FEE_ESTIMATE_UNAVAILABLE')?'原生费用估算暂不可用；本次开仓未提交':reasons.join(' / ');
      return `<a class="sideworkspace" data-nav href="/options/baskets/${encodeURIComponent(item.basket_id)}" aria-label="${esc(name+' · '+optionLegLabel(item.leg_summary))}" title="${esc([name,optionLegLabel(item.leg_summary),status,detail].filter(Boolean).join(' · '))}">${optionLegIcons(item.leg_summary,{compact:true,name,focusable:false})}<span class="navlabel">${esc(name)}<small>${esc(status)} · ${esc(item.leg_summary?.[0]?.expiry??'待设置到期日')}</small></span></a>`;
    }).join('') || '<p class="section-note">暂无本地组合</p>')+
      (summary.next_cursor || summary.items.length>20?'<a data-nav href="/options/baskets"><span class="navlabel">查看全部组合 →</span></a>':'');
    if(rendered.get(host)?.markup!==markup){
      const sidebar=host.closest<HTMLElement>('.sidebar'),nav=host.closest<HTMLElement>('nav');
      const sidebarTop=sidebar?.scrollTop??0,navTop=nav?.scrollTop??0;
      const focusedHref=Array.from(host.querySelectorAll<HTMLAnchorElement>('a')).find(link=>link===document.activeElement)?.getAttribute('href');
      host.innerHTML=markup;rendered.set(host,{subject,markup});
      if(focusedHref)Array.from(host.querySelectorAll<HTMLAnchorElement>('a')).find(link=>link.getAttribute('href')===focusedHref)?.focus({preventScroll:true});
      if(sidebar)sidebar.scrollTop=sidebarTop;if(nav)nav.scrollTop=navTop;
    }
    selectWorkspace(host);
  }catch(error){if(!signal.aborted && current===revision && subject===sessionSubject() && host.isConnected){host.textContent='组合目录暂不可用；可从本地交易组合重试。';rendered.delete(host);}}
}

