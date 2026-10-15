import {request} from './api';
type Row=Record<string,any>;
const nyTime=(value:string)=>{const parts=new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).formatToParts(new Date(value)),get=(type:string)=>parts.find(part=>part.type===type)?.value;return `${get('month')}-${get('day')} ${get('hour')}:${get('minute')}:${get('second')} ET`;};

/** Global workspace entries. The wall clock is never an execution clock. */
export function bindWorkspaceChrome(workspace:HTMLElement,signal:AbortSignal,esc:(value:unknown)=>string){
  const topbar=document.querySelector('.topbar');if(!topbar)return;
  const controls=document.createElement('div');controls.className='workspace-top-controls';
  controls.innerHTML='<button type="button" data-top-guide>操作指南 ?</button><time aria-label="纽约当前时间" title="设备当前时间；交易准入使用服务端及券商日历"></time><button type="button" data-top-notifications>通知</button><a class="button" href="/options/settings" data-nav aria-label="研究同步与设置">⚙</a>';
  topbar.querySelector('a[href="/"]')?.setAttribute('hidden','');topbar.append(controls);
  const clock=controls.querySelector('time')!;
  const tick=()=>{const now=new Date().toISOString();clock.dateTime=now;clock.textContent=nyTime(now);};tick();
  const timer=setInterval(tick,1000);
  controls.querySelector('[data-top-guide]')!.addEventListener('click',()=>workspace.querySelector<HTMLDialogElement>('#workspace-guide')?.showModal(),{signal});
  const dialog=document.createElement('dialog');dialog.className='workspace-notifications proposal-dialog';dialog.setAttribute('aria-labelledby','workspace-notifications-title');
  dialog.innerHTML='<header><h2 id="workspace-notifications-title">交易通知</h2><button type="button" data-close-notifications aria-label="关闭交易通知">×</button></header><p class="section-note">当前用户全部组合的本地持久事件；请求受理和实际成交分别记录。</p><div data-notifications-list aria-live="polite"></div><footer><button type="button" data-refresh-notifications>刷新通知</button><button type="button" data-more-notifications hidden>更早通知</button><button type="button" data-close-notifications>返回工作区</button></footer>';
  workspace.append(dialog);
  let reading:AbortController|undefined,cursor:string|null=null,items:Row[]=[];
  const names:Row={'import.command.receive':'组合包已接收','import.command.review':'本地复核已请求','import.command.accept':'组合已接受为草案','import.state':'导入状态已更新','command.preferences':'交易参数已保存','command.draft':'交易草案已保存','command.confirm':'价格计划已确认','command.start':'本轮开始请求已受理','command.stop':'停止新开仓请求已受理','round.state':'交易轮次状态更新','grant.state':'入场许可状态更新','control.state':'交易操作状态更新','command.workspace_estimate':'逐腿估价已完成','command.proposal':'方案比较已生成','command.adopt':'价格方案已采用'};
  const list=dialog.querySelector<HTMLElement>('[data-notifications-list]')!,more=dialog.querySelector<HTMLButtonElement>('[data-more-notifications]')!,refresh=dialog.querySelector<HTMLButtonElement>('[data-refresh-notifications]')!;
  async function load(append=false){
    reading?.abort();const current=reading=new AbortController();more.disabled=refresh.disabled=true;list.setAttribute('aria-busy','true');
    try{
      const query=new URLSearchParams({limit:'20'});if(append && cursor)query.set('cursor',cursor);
      const page=await request<Row>('/audit?'+query,current.signal);if(current.signal.aborted || signal.aborted)return;
      items=append?[...items,...page.items]:page.items;cursor=page.next_cursor;more.hidden=!cursor;
      list.innerHTML=items.length?`<ol class="workspace-timeline">${items.map(event=>`<li><time>${esc(nyTime(event.event_time))}</time><div><strong>${esc(names[event.event_type]??event.event_type)}</strong><small>${esc(event.underlying??event.aggregate_type)} · ${esc(event.execution_target?.broker??'本地')} · ${esc(event.execution_target?.environment??'—')}</small></div><a data-nav href="/options/audit/${encodeURIComponent(event.sequence)}">详情 →</a></li>`).join('')}</ol>`:'<p class="section-note">暂无已保留的交易通知。</p>';
    }catch(error){if(!current.signal.aborted){const notice=document.createElement('p');notice.className='notice error';notice.textContent=error instanceof Error?error.message:'通知暂时无法读取';list.querySelector('.notice')?.remove();list.append(notice);}}
    finally{if(reading===current){more.disabled=refresh.disabled=false;list.setAttribute('aria-busy','false');}}
  }
  controls.querySelector('[data-top-notifications]')!.addEventListener('click',()=>{dialog.showModal();void load();},{signal});
  dialog.querySelectorAll('[data-close-notifications]').forEach(button=>button.addEventListener('click',()=>dialog.close(),{signal}));
  dialog.addEventListener('close',()=>reading?.abort(),{signal});
  refresh.addEventListener('click',()=>void load(),{signal});more.addEventListener('click',()=>void load(true),{signal});
  signal.addEventListener('abort',()=>{clearInterval(timer);reading?.abort();dialog.close();dialog.remove();controls.remove();topbar.querySelector('a[href="/"]')?.removeAttribute('hidden');},{once:true});
}
