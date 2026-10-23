import {bindWorkspaceGuide} from './workspace-guide';
const nyTime=(value:string)=>{const parts=new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).formatToParts(new Date(value)),get=(type:string)=>parts.find(part=>part.type===type)?.value;return `${get('month')}-${get('day')} ${get('hour')}:${get('minute')}:${get('second')} ET`;};

/** Global workspace entries. The wall clock is never an execution clock. */
export function bindWorkspaceChrome(workspace:HTMLElement,signal:AbortSignal,esc:(value:unknown)=>string){
  const topbar=document.querySelector('.topbar');if(!topbar)return;
  const controls=document.createElement('div');controls.className='workspace-top-controls';
  controls.innerHTML='<button type="button" data-top-guide aria-label="打开当前页面操作指南">操作指南 ?</button><time aria-label="纽约当前时间" title="设备当前时间；交易准入使用服务端及券商日历"></time><a class="button" href="/options/settings" data-nav aria-label="研究同步与设置">⚙</a>';
  topbar.querySelector('a[href="/"]')?.setAttribute('hidden','');topbar.append(controls);
  const clock=controls.querySelector('time')!;
  const tick=()=>{const now=new Date().toISOString();clock.dateTime=now;clock.textContent=nyTime(now);};tick();
  const timer=window.setInterval(tick,1000);
  const guide=workspace.querySelector<HTMLDialogElement>('#workspace-guide');
  bindWorkspaceGuide(workspace,signal,esc,controls.querySelector<HTMLElement>('[data-top-guide]')!);
  signal.addEventListener('abort',()=>{window.clearInterval(timer);guide?.close();controls.remove();topbar.querySelector('a[href="/"]')?.removeAttribute('hidden');},{once:true});
}
