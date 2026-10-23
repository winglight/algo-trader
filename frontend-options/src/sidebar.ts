const bound=new WeakSet<HTMLElement>();

/** Keep this UI-only control mounted across route changes. No trade state changes. */
export function bindSidebar(root:HTMLElement){
  const layout=root.querySelector<HTMLElement>('.layout');
  const button=layout?.querySelector<HTMLButtonElement>('[data-sidebar-toggle]');
  if(!layout || !button || bound.has(layout))return;
  bound.add(layout);
  const narrow=window.matchMedia?.('(max-width:760px)');
  let explicit:boolean|undefined;
  const render=()=>{
    const collapsed=explicit??narrow?.matches??false;
    layout.classList.toggle('sidebar-collapsed',collapsed);
    layout.classList.toggle('sidebar-expanded',!collapsed);
    button.setAttribute('aria-expanded',String(!collapsed));
    button.setAttribute('aria-label',collapsed?'展开菜单侧栏':'收起菜单侧栏');
    button.title=collapsed?'展开菜单侧栏':'收起菜单侧栏';
    button.textContent=collapsed?'›':'‹';
  };
  button.addEventListener('click',()=>{explicit=!layout.classList.contains('sidebar-collapsed');render();});
  narrow?.addEventListener('change',()=>{if(explicit===undefined)render();});
  render();
}
