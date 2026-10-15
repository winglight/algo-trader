import {workspaceSpec} from './workspace-model';
type Row=Record<string,any>;
const et=(value:unknown)=>value?new Date(String(value)).toLocaleString('zh-CN',{timeZone:'America/New_York',hour12:false})+' ET':'—';
/** Display server-calculated conditional values; never infer option paths from spot paths. */
export function bindModelReadouts(workspace:HTMLElement,item:Row,signal:AbortSignal){
  const spec=workspaceSpec(item),hosts=new Map<string,HTMLElement>();
  workspace.querySelectorAll<HTMLElement>('[data-market-leg]').forEach(chart=>{const note=document.createElement('p');note.className='chart-model-readout section-note';note.hidden=true;chart.append(note);hosts.set(chart.dataset.marketLeg!,note);});
  let layers:Row[]=item.draft?.price_layers||[],changed=false,inputs:Row|null=null;
  function paint(){
    const enabled=workspace.querySelector<HTMLInputElement>('#enable-opinion')?.checked??spec.valuation_scenario?.opinion_enabled;
    const target=workspace.querySelector<HTMLElement>('#opinion-clock')?.dataset.targetAt||spec.valuation_scenario?.target_at;
    for(const leg of spec.legs){const note=hosts.get(leg.contract.contract_id);if(!note)continue;note.hidden=!enabled;if(!enabled)continue;
      const scene=layers.find(layer=>layer.leg_id===leg.leg_id)?.scenario_values;
      note.textContent=`固定目标 ${et(target)} · `+(changed||!scene?.target?'情景估值待更新':`${Date.parse(scene.target_at)<=Date.now()?'已过期情景 · ':''}模型目标 ${scene.target} / 压力 ${scene.stress} · 拟入场 ${scene.entry} · 用户条件，非行情或成交保证`);
    }
    const methods:Row={quote:'原始报价 + 缓冲',current:'报价时点模型 + 缓冲',trigger:'用户入场条件估值',target:'用户目标利润反推'};
    const method=workspace.querySelector<HTMLSelectElement>('#pricing-method')?.value||'quote';
    workspace.querySelectorAll('[data-price-method-note]').forEach(note=>note.textContent=(methods[method]||method)+(changed?' · 待重算':''));
    if(inputs)for(const card of workspace.querySelectorAll<HTMLElement>('[data-leg]')){
      const leg=spec.legs.find((leg:Row)=>leg.leg_id===card.dataset.leg),base=inputs.valuations?.find((value:Row)=>value.contract.contract_id===leg?.contract.contract_id);
      if(base)card.querySelector('.recommend-row.b small')!.textContent=`底层 ${base.underlying_price} · 冻结 IV ${Number(base.sigma)*100}% · ${et(base.valuation_at)} · 模型参考`;
    }
  }
  workspace.addEventListener('workspace-model-estimate',event=>{const result=(event as CustomEvent<Row>).detail;layers=result.price_layers;inputs=result.model_inputs;changed=false;paint();},{signal});
  const edit=(event:Event)=>{const control=event.target as HTMLInputElement;if(control.name?.startsWith('scenario.')||['adverse_buffer','groups'].includes(control.name)||['enable-opinion','pricing-method'].includes(control.id)){changed=true;paint();}};
  workspace.addEventListener('input',edit,{signal});workspace.addEventListener('change',edit,{signal});paint();
}
