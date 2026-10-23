import {request} from './api';
import {receivedCards} from './import-review';

type Row=Record<string,unknown>;
type Page={items:Row[];next_cursor:string|null};
export function bindInboxList(root:HTMLElement,initial:Page,signal:AbortSignal,esc:(value:unknown)=>string){
  const search=new URLSearchParams(location.search);search.delete('cursor');search.set('limit','10');
  root.innerHTML=`<div class="inbox-list-toolbar"><label class="inbox-archive-filter"><input type="checkbox" data-inbox-archived ${search.get('include_archived')==='true'?'checked':''}>显示已归档组合</label><span data-inbox-count aria-label="已加载组合包数量"></span></div><div class="received-list" aria-label="本地组合包列表"><div data-inbox-cards></div><div data-inbox-more role="status"></div></div>`;
  const viewport=root.querySelector<HTMLElement>('.received-list')!,cards=root.querySelector<HTMLElement>('[data-inbox-cards]')!,more=root.querySelector<HTMLElement>('[data-inbox-more]')!;
  let items=initial.items,cursor=initial.next_cursor,busy=false,refreshPending=false;
  const render=(append:Row[]|null=null)=>{
    if(append)cards.insertAdjacentHTML('beforeend',receivedCards(append,esc));else cards.innerHTML=receivedCards(items,esc) || '<p class="empty">暂无组合包，可导入云端组合或查看已归档组合。</p>';
    const selected=document.querySelector<HTMLElement>('#detail')?.dataset.object;
    cards.querySelectorAll<HTMLElement>('.received-packet').forEach(card=>card.classList.toggle('active',card.dataset.detail===selected));
    root.querySelector('[data-inbox-count]')!.textContent=String(items.length);
    more.textContent=cursor?'滚动到底部加载后续 10 个组合包':items.length?'已加载全部组合包':'';
  };
  const observer=new IntersectionObserver(entries=>{if(entries.some(entry=>entry.isIntersecting))void next();},{root:viewport});
  let observing=false;
  const observe=()=>{if(observing)observer.unobserve(more);observing=!!cursor;if(cursor)observer.observe(more);};
  async function next(){
    if(busy||!cursor||signal.aborted)return;
    busy=true;more.textContent='正在加载…';
    try{const query=new URLSearchParams(search);query.set('cursor',cursor);
      const page=await request<Page>('/imports?'+query,signal);if(signal.aborted)return;
      const seen=new Set(items.map(item=>item.import_id)),added=page.items.filter(item=>!seen.has(item.import_id));
      items.push(...added);cursor=page.next_cursor;render(added);observe();
    }catch(error){if(!signal.aborted){more.textContent=error instanceof Error?error.message:'加载失败';const retry=document.createElement('button');retry.textContent='重试加载';retry.onclick=()=>void next();more.append(retry);}}
    finally{busy=false;if(refreshPending){refreshPending=false;void refresh();}}
  }
  async function refresh(){
    if(signal.aborted)return;if(busy){refreshPending=true;return;}
    busy=true;const count=Math.max(10,items.length),top=viewport.scrollTop;
    try{const loaded:Row[]=[],seen=new Set();let after:string|null=null;
      do{const query=new URLSearchParams(search);if(after)query.set('cursor',after);
        const page=await request<Page>('/imports?'+query,signal);if(signal.aborted)return;
        for(const item of page.items)if(!seen.has(item.import_id)){seen.add(item.import_id);loaded.push(item);}
        after=page.next_cursor;
      }while(after&&loaded.length<count);
      items=loaded;cursor=after;render();viewport.scrollTop=top;observe();
    }catch(error){if(!signal.aborted)more.textContent=error instanceof Error?error.message:'组合包暂时无法更新';}
    finally{busy=false;if(refreshPending){refreshPending=false;void refresh();}}
  }
  root.querySelector('[data-inbox-archived]')!.addEventListener('change',event=>{
    const params=new URLSearchParams(location.search);params.delete('cursor');
    if((event.target as HTMLInputElement).checked)params.set('include_archived','true');else params.delete('include_archived');
    history.pushState(null,'',location.pathname+(params.size?'?'+params:''));window.dispatchEvent(new PopStateEvent('popstate'));
  },{signal});
  signal.addEventListener('abort',()=>observer.disconnect(),{once:true});render();observe();return refresh;
}
