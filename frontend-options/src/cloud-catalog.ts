import {optionLabel} from './contract-labels';
import {ApiError,request} from './api';
import './cloud-catalog.css';

type Item={selection_id:string;name:string;underlying:string;structure:string;expiry:string;expires_at:string;updated_at:string;
  entry_debit:string|null;max_expiry_loss_usd:string|null;max_expiry_profit_usd:string|null;imported:boolean;import_id:string|null;
  leg_summary:{ratio:number;strike:string;right:string;bid:string|null;ask:string|null}[]};
type Page={items:Item[];next_cursor:string|null};
export async function cloudSelectionCards(root:HTMLElement,signal:AbortSignal,esc:(v:unknown)=>string,open:(id:string)=>void,busy:(value:boolean)=>void) {
  let cursor:string|null=null,includeImported=false;
  const render=async()=>{
    root.innerHTML='<h2>云端研究组合</h2><p role="status">正在读取绑定账号未过期的组合…</p>';
    try {
      const query=new URLSearchParams({limit:'20',include_imported:String(includeImported),...(cursor?{cursor}:{})});
      const page=await request<Page>('/cloud-selections?'+query,signal);
      if(signal.aborted || !root.isConnected)return;
      root.innerHTML=`<div class="cloud-catalog-head"><div><h2>云端研究组合</h2><p>绑定账号创建 · 按更新时间倒序 · 到期后不再可导入</p></div><label class="cloud-import-filter"><input type="checkbox" data-cloud-imported ${includeImported?'checked':''}>显示已导入组合</label><button data-cloud-refresh>刷新云端组合</button></div>`+
        (page.items.length?`<div class="research-card-grid">${page.items.map(item=>`<article class="research-card"><header><div><b>${esc(item.underlying)} · ${esc(item.name || item.structure)}</b><small>${esc(item.structure)} · 到期 ${esc(item.expiry)}</small></div><span class="badge">${item.imported?'已导入':'可导入'}</span></header><div class="research-card-legs">${item.leg_summary.map(leg=>`<div><span>${leg.ratio>0?'买入':'卖出'} ${Math.abs(leg.ratio)} 张</span><b>${esc(optionLabel({...leg,underlying:item.underlying,expiry:item.expiry}))}</b><small>Bid ${esc(leg.bid)} / Ask ${esc(leg.ask)}</small></div>`).join('')}</div><dl><div><dt>净入场价 / 单位</dt><dd>${esc(item.entry_debit)}</dd></div><div><dt>最大亏损 / 组 USD</dt><dd>${esc(item.max_expiry_loss_usd)}</dd></div><div><dt>最大盈利 / 组 USD</dt><dd>${esc(item.max_expiry_profit_usd)}</dd></div></dl><footer><small>更新 ${esc(new Date(item.updated_at).toLocaleString('zh-CN'))}</small><button data-cloud-import="${esc(item.selection_id)}" ${item.imported?'disabled':''}>${item.imported?'已导入':'导入本地'}</button>${item.import_id?`<button data-cloud-open="${esc(item.import_id)}">查看本地</button>`:''}</footer><div data-card-error role="alert"></div></article>`).join('')}</div>`:`<p class="empty">${page.next_cursor?'本页没有未导入组合，可查看下一页。':includeImported?'绑定账号暂无未过期的研究组合。':'暂无未导入组合，可勾选“显示已导入组合”查看。'}</p>`)+
        `<div class="cloud-catalog-head"><button data-cloud-first ${cursor?'':'disabled'}>首页</button><button data-cloud-next ${page.next_cursor?'':'disabled'}>下一页云端组合</button></div>`;
      root.querySelector<HTMLInputElement>('[data-cloud-imported]')?.addEventListener('change',event=>{includeImported=(event.target as HTMLInputElement).checked;cursor=null;void render();});
      root.querySelector('[data-cloud-refresh]')?.addEventListener('click',()=>{cursor=null;void render();});
      root.querySelector('[data-cloud-first]')?.addEventListener('click',()=>{cursor=null;void render();});
      root.querySelector('[data-cloud-next]')?.addEventListener('click',()=>{cursor=page.next_cursor;void render();});
      root.querySelectorAll<HTMLButtonElement>('[data-cloud-open]').forEach(button=>button.addEventListener('click',()=>open(button.dataset.cloudOpen!)));
      root.querySelectorAll<HTMLButtonElement>('[data-cloud-import]').forEach(button=>button.addEventListener('click',async()=>{
        button.disabled=true;button.textContent='正在导入…';busy(true);
        try{const result=await request<{import_id:string}>('/cloud-selections/'+encodeURIComponent(button.dataset.cloudImport!)+'/import',signal,{});if(!signal.aborted){open(result.import_id);}}
        catch(error){if(!signal.aborted && button.isConnected){button.disabled=false;button.textContent='导入本地';button.closest('article')!.querySelector('[data-card-error]')!.textContent=
          error instanceof ApiError && error.code==='DATA_ENTITLEMENT_DENIED'
            ?'该组合的数据源尚未授权本地研究导出。请在云平台确认数据源授权后，重新生成研究组合。'
            :error instanceof Error?error.message:'导入失败';}}
        finally{busy(false);}
      }));
    }catch(error){if(!signal.aborted && root.isConnected)root.innerHTML=`<h2>云端研究组合</h2><p role="alert">${esc(error instanceof Error?error.message:'查询云端组合失败')}</p><button data-cloud-retry>重新查询云端组合</button>`;root.querySelector('[data-cloud-retry]')?.addEventListener('click',()=>void render());}
  };
  await render();
}
