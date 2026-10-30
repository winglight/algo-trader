import {ApiError,request} from './api';
type Row=Record<string,any>;
const canonical=(value:any):string=>JSON.stringify(value,(_key,v)=>v&&typeof v==='object'&&!Array.isArray(v)?Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])):v);
// Only status/round bookkeeping may be rebased. Never overwrite another editor's
// plan, draft, source contracts, or archived/deleted basket with a stale form.
const terms=(item:Row)=>canonical({status:item.status,current_round_id:item.current_round?.round_id??item.active_round_id??null,origin:item.origin,plan:item.plan,draft:item.draft,plan_reference_snapshot:item.plan_reference_snapshot,archived_at:item.archived_at});
export async function withCurrentPlanVersion<T>(path:string,item:Row,signal:AbortSignal,operation:(version:number)=>Promise<T>):Promise<T>{
  try{return await operation(item.resource_version);}
  catch(error){
    if(!(error instanceof ApiError)||error.status!==409||!['VERSION_CONFLICT','RESOURCE_VERSION_CONFLICT'].includes(error.code))throw error;
    const latest=await request<Row>(path,signal);signal.throwIfAborted();
    if(latest.basket_id!==item.basket_id||!Number.isSafeInteger(latest.resource_version)||latest.resource_version<=item.resource_version||terms(latest)!==terms(item))
      throw new ApiError('PLAN_EDIT_CONFLICT','其他操作已修改此组合的计划或合约；本页输入已保留，请核对最新计划后重新编辑，未覆盖任何设置。',409);
    item.resource_version=latest.resource_version;
    return operation(latest.resource_version);
  }
}
