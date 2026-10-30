import {withCurrentPlanVersion} from './plan-version';
import {request} from './api';
type Row=Record<string,any>;
/** Settings are saved independently of live commands; each live result stays explicit. */
export async function saveExecutablePlan(path:string,signal:AbortSignal,values:Row,item?:Row):Promise<string>{
  const save=(version:number)=>request<Row>(path+'/plans/save',signal,{...values,expected_version:version});
  const saved=item?await withCurrentPlanVersion<Row>(path,item,signal,save):await save(values.expected_version);
  if(!saved.active_round_id)return '计划已保存，可以开始交易。';
  const base='/rounds/'+encodeURIComponent(saved.active_round_id),messages:string[]=[];
  try{
    let current=await request<Row>(base+'/control-context',signal),context=current.control_context||{};
    const exit=saved.plan.spec.exit_policy;
    if(JSON.stringify(context.exit_policy)!==JSON.stringify(exit)){
      const body=context.requests?.['revise-prices'];
      if(body){await request(base+'/revise-prices',signal,{...body,reason:'保存交易设置：修改本轮退出价格与算法',exit_policy:exit,new_stop_value:exit.initial_stop_value,price_revision:true});messages.push('本轮 SL / TP 修改已提交');}
      else messages.push('本轮当前没有可用的保护修改操作，退出设置尚未应用到本轮');
    }
    current=await request<Row>(base+'/control-context',signal);context=current.control_context||{};
    for(const group of context.reprice_groups||[]){
      if(group.action==='OPEN'&&group.signed_limit!==saved.plan.spec.order_policy.entry_signed_limit){
        await request(base+'/reprice',signal,{...group.request,reason:'保存交易设置：修改尚未成交的开仓委托',new_signed_limit:saved.plan.spec.order_policy.entry_signed_limit});messages.push('剩余开仓委托改价已提交');
      }
    }
  }catch(error){messages.push('本轮修改未完成：'+(error instanceof Error?error.message:'执行状态待核对'));}
  return '设置已保存。'+messages.join('；')+'。当前委托及持仓以实际执行回执为准。';
}

