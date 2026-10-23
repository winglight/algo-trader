import {downloadPerformance} from './api';

/** Explicit readonly CSV export, scoped to the page that initiated it. */
export function bindPerformanceExport(signal:AbortSignal,notice:(message:string,error?:boolean)=>void){
  const button=document.querySelector<HTMLButtonElement>('#performance-export');if(!button)return;
  let busy=false;
  button.addEventListener('click',async()=>{
    if(busy||signal.aborted)return;
    const label=button.textContent;busy=true;button.disabled=true;button.setAttribute('aria-busy','true');button.textContent='正在导出…';
    notice('正在导出当前筛选的实际绩效 CSV…');
    const search=new URLSearchParams(location.search);search.delete('cursor');search.set('executed_only','true');
    try{await downloadPerformance(search,signal);if(!signal.aborted)notice('已导出当前筛选的实际绩效 CSV。');}
    catch(error){if(!signal.aborted)notice(error instanceof Error?error.message:'导出失败，请重试。',true);}
    finally{busy=false;button.disabled=false;button.removeAttribute('aria-busy');button.textContent=label;}
  },{signal});
}
