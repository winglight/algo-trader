export function contractChartDialog(){
 const dialog=document.createElement('dialog');dialog.className='contract-chart-dialog';dialog.setAttribute('aria-labelledby','contract-chart-title');
 dialog.innerHTML='<header><h2 id="contract-chart-title"></h2><button type="button" data-close-contract-chart aria-label="关闭合约图">×</button></header><div class="contract-chart-context"></div><div class="contract-chart-host"></div><footer><small data-chart-note>与工作区使用同一行情连接和价格参考；图表不产生交易指令。</small><button type="button" data-close-contract-chart>返回</button></footer>';
 return dialog;
}
/** Chart presentation only; the dialog keeps the original subscribed chart alive. */
export function bindChartWorkspace(workspace:HTMLElement,item:Record<string,any>,signal:AbortSignal,onDialog:(open:boolean)=>void){
  const grid=workspace.querySelector<HTMLElement>('#workspace-market .workspace-charts')!;
  const select=workspace.querySelector<HTMLSelectElement>('[data-chart-layout]')!;
  const key=`ati-options-chart-layout.v1:${item.basket_id}`;
  try{if(localStorage.getItem(key)==='stack')select.value='stack';}catch{/* Presentation remains usable without storage. */}
  const layout=()=>grid.classList.toggle('charts-stacked',select.value==='stack');layout();
  select.addEventListener('change',()=>{layout();try{localStorage.setItem(key,select.value);}catch{/* Display preference only. */}},{signal});
  const dialog=contractChartDialog();
  workspace.append(dialog);
  const context=()=>{dialog.querySelector('.contract-chart-context')!.textContent=[workspace.querySelector('.workspace-overview .card-title small')?.textContent,workspace.querySelector('[data-underlying-summary]')?.textContent,workspace.querySelector('[data-underlying-summary-time]')?.textContent,workspace.querySelector('#market-status')?.textContent].filter(Boolean).join(' · ');};
  const statusObserver=new MutationObserver(()=>{if(dialog.open)context();});
  for(const node of workspace.querySelectorAll('#market-status,[data-underlying-summary],[data-underlying-summary-time]'))statusObserver.observe(node,{childList:true,subtree:true,characterData:true});
  let placeholder:Comment|undefined,chart:HTMLElement|undefined,opener:HTMLButtonElement|undefined;
  const restore=()=>{if(!chart)return;if(placeholder?.parentNode)placeholder.replaceWith(chart);placeholder=undefined;chart=undefined;onDialog(false);opener?.focus();opener=undefined;};
  const close=()=>{if(dialog.open)dialog.close();restore();};
  dialog.addEventListener('close',restore,{signal});
  dialog.querySelectorAll('[data-close-contract-chart]').forEach(button=>button.addEventListener('click',close,{signal}));
  workspace.addEventListener('click',event=>{
    const button=(event.target as Element).closest<HTMLButtonElement>('[data-open-contract],[data-open-chart]');if(!button)return;
    const target=Array.from(workspace.querySelectorAll<HTMLElement>('.workspace-chart')).find(host=>button.dataset.openChart?host.id===button.dataset.openChart:host.dataset.marketLeg===button.dataset.openContract);if(!target)return;
    close();opener=button;chart=target;placeholder=document.createComment('contract chart location');chart.before(placeholder);
    dialog.querySelector('h2')!.textContent=chart.querySelector('h3')!.textContent+' · K 线';
    context();
    dialog.querySelector('.contract-chart-host')!.append(chart);dialog.showModal();onDialog(true);
  },{signal});
  // Restore before the stage layout moves leg charts into or out of the position pane.
  workspace.addEventListener('workspace-stage',close,{signal,capture:true});
  signal.addEventListener('abort',()=>{close();statusObserver.disconnect();dialog.remove();},{once:true});
}
