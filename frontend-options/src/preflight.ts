import {optionLegIcons} from './option-leg-icons';
import {request} from './api';
import {auditBasketName,auditStructureLabel,auditReasonLabel} from './audit-page';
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
      host.innerHTML=`<p>已检查 ${results.length} 个组合。结果仅为读取时的预检，资金模型支持范围尚未评估，不代表可开始交易、已启动或已成交。</p><div class="table-wrap"><table><thead><tr><th>交易组合</th><th>策略模板</th><th>到期日</th><th>检查结果</th><th>需处理的事项</th></tr></thead><tbody>${results.map(item=>{
        return `<tr><td><a data-nav href="/options/baskets/${encodeURIComponent(String(item.basket_id))}">${esc(auditBasketName(item))}${optionLegIcons(item.leg_summary,{compact:true,focusable:false})}</a></td><td>${esc(auditStructureLabel(item.structure))}</td><td>${esc(Array.isArray(item.expiries)&&item.expiries.length?item.expiries.join(' / '):'未留存')}</td><td>${item.state==='BLOCKED'?'未就绪':item.state==='REVIEW_REQUIRED'?'资金模型与开始资格未评估':'读取未完成'}</td><td>${esc(Array.isArray(item.reason_codes)&&item.reason_codes.length?[...new Set(item.reason_codes.map(auditReasonLabel))].join('；'):'无已识别阻断事项')}</td></tr>`;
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
        const display={basket_name:basket.basket_name??basket.name,underlying:basket.underlying,structure:basket.structure,leg_summary:basket.leg_summary};
        try{results.push({...display,...await request<Row>('/baskets/'+encodeURIComponent(String(basket.basket_id))+'/preflight',signal)});}
        catch(error){if(signal.aborted)return;results.push({...display,basket_id:basket.basket_id,state:'UNKNOWN',reason_codes:[error instanceof Error?error.message:'PREFLIGHT_UNAVAILABLE']});}
        if(signal.aborted)return;render();
      }
      if(!signal.aborted)host.insertAdjacentHTML('afterbegin',`<p><b>目录 ${baskets.length} 个，已检查 ${results.length} 个。</b>全部结果均不授予执行权限。</p>`);
    }catch(error){if(!signal.aborted)host.textContent=error instanceof Error?error.message:'预检读取失败';}
    finally{if(button.isConnected)button.disabled=false;}
  },{signal});
}

