import {optionLegIcons} from './option-leg-icons';
import {request} from './api';
type Row=Record<string,unknown>;
type Page={items:Row[];next_cursor:string|null};

export function bindPreflight(signal:AbortSignal,esc:(value:unknown)=>string){
  const button=document.querySelector<HTMLButtonElement>('#run-preflight');
  const host=document.querySelector<HTMLElement>('#preflight-results');
  if(!button || !host)return;
  button.addEventListener('click',async()=>{
    button.disabled=true;
    const results:Row[]=[];
    const render=()=>{
      host.innerHTML=`<p>已检查 ${results.length} 个组合。结果仅为读取时的预检，开始交易仍须重新复核。</p><div class="table-wrap"><table><thead><tr><th>组合 / 结构</th><th>账户环境</th><th>到期日</th><th>检查结果</th><th>阻断原因</th></tr></thead><tbody>${results.map(item=>{
        const context=(item.execution_target || {}) as Row;
        return `<tr><td><a data-nav href="/options/baskets/${encodeURIComponent(String(item.basket_id))}">${esc(item.structure || item.basket_id)}${optionLegIcons(item.leg_summary,{compact:true,focusable:false})}</a></td><td>${esc(context.broker ?? '未知')} · ${esc(context.environment ?? '未知')}</td><td>${esc(Array.isArray(item.expiries)?item.expiries.join(' / '):'未知')}</td><td>${item.state==='BLOCKED'?'未就绪':item.state==='REVIEW_REQUIRED'?'需独立风控复核':'读取未完成'}</td><td>${esc(Array.isArray(item.reason_codes)?item.reason_codes.join('、'):'未知')}</td></tr>`;
      }).join('')}</tbody></table></div>`;
    };
    try{
      host.textContent='正在读取全部组合目录…';
      const baskets:Row[]=[],seen=new Set<string>();let cursor:string|null=null;
      do{
        const page:Page=await request<Page>('/baskets?limit=100'+(cursor?'&cursor='+encodeURIComponent(cursor):''),signal);
        baskets.push(...page.items);cursor=page.next_cursor;
        if(cursor && seen.has(cursor))throw new Error('组合分页游标重复，请重新检查。');
        if(cursor)seen.add(cursor);
      }while(cursor && !signal.aborted);
      for(const basket of baskets){
        if(signal.aborted)return;
        try{results.push({...await request<Row>('/baskets/'+encodeURIComponent(String(basket.basket_id))+'/preflight',signal),leg_summary:basket.leg_summary});}
        catch(error){if(signal.aborted)return;results.push({basket_id:basket.basket_id,leg_summary:basket.leg_summary,state:'UNKNOWN',reason_codes:[error instanceof Error?error.message:'PREFLIGHT_UNAVAILABLE']});}
        if(signal.aborted)return;render();
      }
      if(!signal.aborted)host.insertAdjacentHTML('afterbegin',`<p><b>目录 ${baskets.length} 个，已检查 ${results.length} 个。</b>全部结果均不授予执行权限。</p>`);
    }catch(error){if(!signal.aborted)host.textContent=error instanceof Error?error.message:'预检读取失败';}
    finally{if(button.isConnected)button.disabled=false;}
  },{signal});
}
