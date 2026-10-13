type PaneState={id:string,span:number,height:number|null,collapsed:boolean};
const widths=[4,6,8,12];
const defaults=(stage='waiting'):PaneState[]=>stage==='analysis'?[
  {id:'workspace-analysis',span:8,height:null,collapsed:false},
  {id:'workspace-plan',span:4,height:null,collapsed:false},
  {id:'workspace-market',span:12,height:null,collapsed:false},
  {id:'workspace-events',span:12,height:null,collapsed:false},
]:stage==='position'?[
  {id:'workspace-position',span:12,height:null,collapsed:false},
  {id:'workspace-market',span:8,height:null,collapsed:false},
  {id:'workspace-protection',span:4,height:null,collapsed:false},
  {id:'workspace-legs',span:12,height:null,collapsed:false},
  {id:'workspace-events',span:12,height:null,collapsed:false},
]:stage==='archive'?[
  {id:'workspace-results',span:8,height:null,collapsed:false},
  {id:'workspace-archive',span:4,height:null,collapsed:false},
  {id:'workspace-market',span:12,height:null,collapsed:false},
  {id:'workspace-events',span:12,height:null,collapsed:false},
]:[
  {id:'workspace-entry',span:8,height:null,collapsed:false},
  {id:'workspace-plan',span:4,height:null,collapsed:false},
  {id:'workspace-market',span:12,height:null,collapsed:false},
  {id:'workspace-events',span:12,height:null,collapsed:false},
];

/** Display preferences only. Moving a pane preserves its DOM, inputs and subscriptions. */
export function bindWorkspaceLayout(workspace:HTMLElement,item:Record<string,unknown>,signal:AbortSignal){
  const grid=workspace.querySelector<HTMLElement>('.workspace-grid')!;
  const editor=grid.querySelector<HTMLElement>('.plan-editor')!;
  const overview=workspace.querySelector<HTMLElement>('.workspace-overview')!;
  const editButton=workspace.querySelector<HTMLButtonElement>('#workspace-layout')!;
  const fullButton=workspace.querySelector<HTMLButtonElement>('#workspace-fullscreen')!;
  const narrow=matchMedia('(max-width:1120px)');
  let stage=workspace.classList.contains('analysis-workspace')?'analysis':'waiting';
  const toolbarNote=workspace.querySelector<HTMLElement>('.workspace-toolbar>small')!,waitingNote=toolbarNote.textContent;
  const panes=new Map([...defaults(),...defaults('analysis'),...defaults('position'),...defaults('archive')].filter(p=>workspace.querySelector('#'+p.id)).map(p=>[p.id,workspace.querySelector<HTMLElement>('#'+p.id)!]));
  // Match the prototype's four-panel grid; the original analysis stays collapsed below it.
  if(stage!=='analysis')workspace.insertBefore(editor,grid.nextSibling);
  panes.forEach(pane=>grid.append(pane));
  const key=()=>`ati-options-layout.v1:${item.basket_id}:${(item.plan as {version:number}|null)?.version ?? item.resource_version}:${stage}:${narrow.matches?'narrow':'wide'}`;
  let activeKey=key();
  let state=defaults(stage),editing=false,dragging:string|null=null,expanded:string|null=null,scrollBefore=0;
  const read=()=>{try{
    const value:unknown=JSON.parse(localStorage.getItem(activeKey) || 'null');
    if(Array.isArray(value) && value.length===defaults(stage).length && new Set(value.map(p=>p?.id)).size===defaults(stage).length && value.every(p=>
      p && defaults(stage).some(value=>value.id===p.id) && widths.includes(p.span) && typeof p.collapsed==='boolean' &&
      (p.height===null || Number.isInteger(p.height) && p.height>=140 && p.height<=1200)))return value as PaneState[];
  }catch{/* Storage may be unavailable; layout remains usable for this visit. */}return defaults(stage);};
  const save=()=>{try{localStorage.setItem(activeKey,JSON.stringify(state));}catch{/* No trading data depends on storage. */}};
  function render(){
    workspace.classList.toggle('holding-workspace',stage==='position');workspace.classList.toggle('archive-workspace',stage==='archive');workspace.dataset.stage=stage;toolbarNote.textContent=stage==='position'?'实际仓位优先 · 原分析只读 · 后台保护持续运行':stage==='archive'?'本轮已完成 · 成交与费用保留 · 下一轮须重新开始':waitingNote;
    workspace.classList.toggle('layout-editing',editing);editButton.textContent=editing?'完成调整':'调整布局';editButton.setAttribute('aria-pressed',String(editing));
    panes.forEach((pane,id)=>pane.hidden=!state.some(value=>value.id===id));
    state.forEach((value,index)=>{
      const pane=panes.get(value.id)!,title=pane.querySelector('h3')!.textContent!;
      const shown=Array.from(grid.children).filter(child=>!(child as HTMLElement).hidden);
      if(shown[index]!==pane)grid.insertBefore(pane,shown[index] ?? null);
      pane.style.setProperty('--pane-span',String(value.span));pane.classList.toggle('pane-collapsed',value.collapsed && expanded!==value.id);
      const body=pane.querySelector<HTMLElement>('.workspace-pane-body')!;
      body.style.height=value.height===null?'':value.height+'px';body.style.overflow=value.height===null?'':'auto';
      const collapse=pane.querySelector<HTMLButtonElement>('[data-pane-collapse]')!;
      const collapsed=pane.classList.contains('pane-collapsed');
      collapse.setAttribute('aria-expanded',String(!collapsed));collapse.textContent=collapsed?'+':'−';collapse.setAttribute('aria-label',(collapsed?'展开':'收起')+title);
      const grip=pane.querySelector<HTMLElement>('[data-pane-drag]')!;grip.draggable=editing;grip.title=editing?'拖动调整面板顺序':'调整布局后可拖动';
      const select=pane.querySelector<HTMLSelectElement>('[data-pane-width]')!;select.value=String(value.span);select.disabled=narrow.matches;
      pane.querySelector<HTMLButtonElement>('[data-pane-up]')!.disabled=index===0;
      pane.querySelector<HTMLButtonElement>('[data-pane-down]')!.disabled=index===state.length-1;
    });
  }
  function maximize(id:string|null){
    const wasExpanded=expanded!==null;
    if(!expanded && id)scrollBefore=window.scrollY;
    expanded=id;workspace.classList.toggle('has-expanded-pane',id!==null);
    if(id!=='workspace-market' && id!=='workspace-legs')clearChart();
    panes.forEach((pane,paneId)=>{
      pane.classList.toggle('pane-expanded',id===paneId);
      const button=pane.querySelector<HTMLButtonElement>('[data-pane-expand]')!;
      button.setAttribute('aria-pressed',String(id===paneId));button.setAttribute('aria-label',(id===paneId?'还原':'放大')+pane.querySelector('h3')!.textContent);
    });
    render();if(!id && wasExpanded)window.scrollTo({top:scrollBefore});
  }
  function clearChart(){
    panes.forEach(pane=>pane.classList.remove('chart-focus'));
    workspace.querySelectorAll('.chart-expanded').forEach(chart=>chart.classList.remove('chart-expanded'));
    workspace.querySelectorAll('[data-chart-expand]').forEach(button=>{button.setAttribute('aria-pressed','false');button.setAttribute('aria-label',button.getAttribute('aria-label')!.replace(/^还原/,'放大'));});
  }
  function fullscreen(value:boolean){
    document.body.classList.toggle('options-workspace-fullscreen',value);fullButton.setAttribute('aria-pressed',String(value));fullButton.textContent=value?'退出工作区全屏 / Esc':'工作区全屏 ⛶';
  }
  function move(id:string,to:number){const from=state.findIndex(p=>p.id===id);if(from<0 || to<0 || to>=state.length || to===from)return;state.splice(to,0,state.splice(from,1)[0]);render();save();}
  panes.forEach((pane,id)=>{
    const title=pane.querySelector('h3')!.textContent!;
    const controls=document.createElement('div');controls.className='pane-layout-controls';
    const select=document.createElement('select');select.dataset.paneWidth=id;select.setAttribute('aria-label',title+'宽度');
    widths.forEach(width=>select.add(new Option(`${width}/12 宽`,String(width))));
    controls.append(select);
    for(const [direction,text] of [['up','上移'],['down','下移']]){const button=document.createElement('button');button.type='button';button.dataset[direction==='up'?'paneUp':'paneDown']=id;button.textContent=text;button.setAttribute('aria-label',title+text);controls.append(button);}
    pane.querySelector('.pane-tools')!.prepend(controls);
    const resize=document.createElement('button');resize.type='button';resize.className='pane-resize';resize.dataset.paneResize=id;resize.setAttribute('aria-label','调整'+title+'宽高');resize.title='拖动调整宽高；方向键调整尺寸';resize.textContent='◢';pane.append(resize);
  });
  state=read();render();
  const summarySize=new ResizeObserver(()=>workspace.style.setProperty('--overview-height',overview.getBoundingClientRect().height+'px'));
  summarySize.observe(overview);
  workspace.addEventListener('click',event=>{
    const button=(event.target as Element).closest<HTMLButtonElement>('button');if(!button)return;
    if(button.id==='workspace-layout'){editing=!editing;render();}
    if(button.id==='workspace-reset'){maximize(null);state=defaults(stage);render();save();}
    if(button.id==='workspace-fullscreen')fullscreen(!document.body.classList.contains('options-workspace-fullscreen'));
    if(button.dataset.paneCollapse){const value=state.find(p=>p.id===button.dataset.paneCollapse)!;if(expanded===value.id)maximize(null);value.collapsed=!value.collapsed;render();save();}
    if(button.dataset.paneExpand)maximize(expanded===button.dataset.paneExpand?null:button.dataset.paneExpand);
    if(button.dataset.chartExpand){
      const chart=workspace.querySelector<HTMLElement>('#'+button.dataset.chartExpand)!;
      if(chart.classList.contains('chart-expanded'))maximize(null);
      else{clearChart();chart.classList.add('chart-expanded');const parent=chart.closest<HTMLElement>('.workspace-pane')!;parent.classList.add('chart-focus');button.setAttribute('aria-pressed','true');button.setAttribute('aria-label',button.getAttribute('aria-label')!.replace(/^放大/,'还原'));maximize(parent.id);}
    }
    if(button.dataset.paneUp)move(button.dataset.paneUp,state.findIndex(p=>p.id===button.dataset.paneUp)-1);
    if(button.dataset.paneDown)move(button.dataset.paneDown,state.findIndex(p=>p.id===button.dataset.paneDown)+1);
  },{signal});
  workspace.addEventListener('change',event=>{const select=(event.target as Element).closest<HTMLSelectElement>('[data-pane-width]');if(!select)return;state.find(p=>p.id===select.dataset.paneWidth)!.span=Number(select.value);render();save();},{signal});
  workspace.addEventListener('dragstart',event=>{
    const handle=(event.target as Element).closest<HTMLElement>('[data-pane-drag]');if(!handle || !editing){event.preventDefault();return;}
    dragging=handle.dataset.paneDrag!;event.dataTransfer!.setData('text/plain',dragging);event.dataTransfer!.effectAllowed='move';
  },{signal});
  workspace.addEventListener('dragover',event=>{const pane=(event.target as Element).closest<HTMLElement>('.workspace-pane');if(editing && dragging && pane && panes.has(pane.id)){event.preventDefault();pane.classList.add('pane-drop');}},{signal});
  workspace.addEventListener('dragleave',event=>(event.target as Element).closest('.workspace-pane')?.classList.remove('pane-drop'),{signal});
  const clearDrag=()=>{dragging=null;panes.forEach(p=>p.classList.remove('pane-drop'));};
  workspace.addEventListener('drop',event=>{const pane=(event.target as Element).closest<HTMLElement>('.workspace-pane');if(dragging && pane){event.preventDefault();move(dragging,state.findIndex(p=>p.id===pane.id));}clearDrag();},{signal});
  workspace.addEventListener('dragend',clearDrag,{signal});
  let sizing:{id:string,x:number,y:number,width:number,height:number,pointer:number,handle:HTMLElement}|null=null;
  workspace.addEventListener('pointerdown',event=>{
    const handle=(event.target as Element).closest<HTMLElement>('[data-pane-resize]');if(!editing || !handle)return;
    event.preventDefault();const pane=panes.get(handle.dataset.paneResize!)!,body=pane.querySelector('.workspace-pane-body')!;
    sizing={id:pane.id,x:event.clientX,y:event.clientY,width:pane.getBoundingClientRect().width,height:body.getBoundingClientRect().height,pointer:event.pointerId,handle};
    handle.setPointerCapture(event.pointerId);
  },{signal});
  workspace.addEventListener('pointermove',event=>{
    if(!sizing || event.pointerId!==sizing.pointer)return;
    const value=state.find(p=>p.id===sizing!.id)!;
    if(!narrow.matches){const requested=(sizing.width+event.clientX-sizing.x)/grid.getBoundingClientRect().width*12;value.span=widths.reduce((a,b)=>Math.abs(a-requested)<=Math.abs(b-requested)?a:b);}
    value.height=Math.min(1200,Math.max(140,Math.round(sizing.height+event.clientY-sizing.y)));render();
  },{signal});
  const endResize=()=>{if(sizing){if(sizing.handle.hasPointerCapture(sizing.pointer))sizing.handle.releasePointerCapture(sizing.pointer);sizing=null;save();}};
  workspace.addEventListener('pointerup',endResize,{signal});workspace.addEventListener('pointercancel',endResize,{signal});
  workspace.addEventListener('keydown',event=>{
    const handle=(event.target as Element).closest<HTMLElement>('[data-pane-resize]');if(!editing || !handle || !['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key))return;
    event.preventDefault();const value=state.find(p=>p.id===handle.dataset.paneResize)!;
    if(event.key==='ArrowUp' || event.key==='ArrowDown'){const body=panes.get(value.id)!.querySelector('.workspace-pane-body')!;value.height=Math.min(1200,Math.max(140,(value.height ?? body.getBoundingClientRect().height)+(event.key==='ArrowUp'?-20:20)));}
    else if(!narrow.matches)value.span=widths[Math.min(3,Math.max(0,widths.indexOf(value.span)+(event.key==='ArrowLeft'?-1:1)))];
    render();save();
  },{signal});
  document.addEventListener('keydown',event=>{if(event.key==='Escape'){if(expanded)maximize(null);else fullscreen(false);}},{signal});
  workspace.addEventListener('workspace-stage',event=>{
    const next=(event as CustomEvent<{stage:string}>).detail.stage;if(!['waiting','position','archive'].includes(next) || next===stage)return;
    maximize(null);stage=next;activeKey=key();state=read();
    const host=workspace.querySelector(stage==='position'?'[data-position-leg-charts]':'#workspace-market .workspace-charts')!;
    workspace.querySelectorAll<HTMLElement>('[data-market-leg]').forEach(chart=>{if(stage==='position')host.append(chart);else host.insertBefore(chart,workspace.querySelector('#market-net'));});
    const start=workspace.querySelector<HTMLButtonElement>('#start-plan');
    if(start){workspace.querySelector(stage==='archive'?'[data-archive-start]':'.plan-statusbar .plan-start-actions')!.prepend(start);start.textContent=stage==='archive'?'手动开始下一轮':'开始本次交易';}
    render();
  },{signal});
  narrow.addEventListener('change',()=>{endResize();maximize(null);activeKey=key();state=read();render();},{signal});
  signal.addEventListener('abort',()=>{endResize();summarySize.disconnect();fullscreen(false);},{once:true});
}
