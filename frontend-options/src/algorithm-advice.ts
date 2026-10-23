import {request} from './api';
type Row=Record<string,unknown>;
export function bindAlgorithmAdvice(root:ParentNode,path:string,proposalId:unknown,signal:AbortSignal,esc:(v:unknown)=>string,onChoose:(advice:Row)=>void){
 root.querySelector<HTMLButtonElement>('[data-ai-algorithm]')?.addEventListener('click',async event=>{
  const button=event.currentTarget as HTMLButtonElement,host=root.querySelector<HTMLElement>('[data-algorithm-advice]');
  if(button.disabled||!host)return;button.disabled=true;host.textContent='正在根据当前候选与交易条款请求 AI 推荐…';
  try{
   const packet=await request<Row>(path+'/algorithm-options'+(proposalId?'?proposal_id='+encodeURIComponent(String(proposalId)):''),signal);
   const advice=await request<Row>(path+'/algorithm-recommendation',signal,{expected_version:packet.resource_version,packet_hash:packet.packet_hash,proposal_id:proposalId??null,candidate_id:null,rationale:null},true);
   if(signal.aborted)return;
   host.innerHTML=`<p><b>AI 推荐 ${esc(advice.candidate_id)}</b> · ${esc(advice.source)}</p><p>${esc(advice.rationale)}</p><button type="button" data-use-algorithm>选择此算法</button><p class="section-note">推荐不会确认或开启交易；采用后仍须保存并复核计划。</p>`;
   host.querySelector('[data-use-algorithm]')?.addEventListener('click',()=>onChoose(advice),{signal});
  }catch(error){if(!signal.aborted)host.textContent=error instanceof Error?error.message:'AI 推荐未完成，未改变算法选择。';}
  finally{if(!signal.aborted)button.disabled=false;}
 },{signal});
}
