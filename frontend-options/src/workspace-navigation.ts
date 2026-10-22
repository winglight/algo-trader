import {optionLegIcons,optionLegLabel} from './option-leg-icons';
import {request,sessionSubject} from './api';
import {workspaceName} from './workspace-model';
type Row=Record<string,any>;
type Page={items:Row[];next_cursor:string|null};
let retained:{subject:string;page:Page}|undefined;
let revision=0;
export function invalidateWorkspaceNavigation(){retained=undefined;}

/** This visible sidebar reads summaries only. Workspace details require a click. */
export async function bindWorkspaceNavigation(signal:AbortSignal,esc:(value:unknown)=>string,page?:Page){
  const host=document.querySelector<HTMLElement>('[data-workspace-navigation]');if(!host)return;
  const current=++revision;
  const subject=sessionSubject();
  if(page)retained={subject,page};
  try{
    const summary=retained?.subject===subject?retained.page:await request<Page>('/baskets?limit=20',signal);
    if(signal.aborted || current!==revision || subject!==sessionSubject() || !host.isConnected)return;
    retained={subject,page:summary};
    const selected=location.pathname.split('/')[3];
    const states:Record<string,string>={DRAFT:'草案',READY:'已确认',RUNNING:'运行中',RETIRED:'已归档'};
    host.innerHTML=summary.items.slice(0,20).map(item=>{
      const name=workspaceName({origin:{selection:{underlying:item.underlying,structure:item.structure}}});
      return `<a class="sideworkspace ${selected===item.basket_id?'active':''}" data-nav href="/options/baskets/${encodeURIComponent(item.basket_id)}" aria-label="${esc(name+' · '+optionLegLabel(item.leg_summary))}" title="${esc(name+' · '+optionLegLabel(item.leg_summary))}" ${selected===item.basket_id?'aria-current="page"':''}>${optionLegIcons(item.leg_summary,{compact:true,name,focusable:false})}<span class="navlabel">${esc(name)}<small>${esc(states[item.status]??item.status)} · ${esc(item.leg_summary?.[0]?.expiry??'待设置到期日')}</small></span></a>`;
    }).join('') || '<p class="section-note">暂无本地组合</p>';
    if(summary.next_cursor || summary.items.length>20)host.insertAdjacentHTML('beforeend','<a data-nav href="/options/baskets"><span class="navlabel">查看全部组合 →</span></a>');
  }catch(error){if(!signal.aborted && current===revision){host.textContent='组合目录暂不可用；可从本地交易组合重试。';}}
}
