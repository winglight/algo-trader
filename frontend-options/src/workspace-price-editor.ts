import {ApiError,request,sessionSubject} from './api';
import {workspaceSpec} from './workspace-model';
import {optionLabel} from './contract-labels';
import type {PriceReference} from './workspace-chart-prices';
type Row=Record<string,any>;
const copy=(v:Row)=>JSON.parse(JSON.stringify(v));
const number=(v:unknown)=>v!==null && v!==undefined && String(v).trim()!=='' && Number.isFinite(Number(v));
const phases:Record<string,string>={PENDING:'已受理，等待服务处理',CANCEL_REQUESTED:'等待旧委托撤单与对账',REPLACEMENT_PREPARED:'后继委托已通过风控，等待发送',SUCCEEDED:'价格指令已处理；成交和持仓仍以实际回报为准',FAILED:'改价未完成；请核对最新委托与保护状态及拒绝原因'};
export function signedLegPrice(legs:Row[],prices:Record<string,string>):string{
  if(!legs.every(leg=>Number.isSafeInteger(leg.ratio)&&leg.ratio!==0&&/^(?:0|[1-9]\d*)(?:\.\d+)?$/.test(prices[leg.leg_id]||'')&&Number(prices[leg.leg_id])>0))throw new Error('请为每个固定合约填写正数十进制价格。');
  const scale=Math.max(2,...legs.map(leg=>(prices[leg.leg_id].split('.')[1]||'').length));
  const scaled=(value:string)=>{const [whole,fraction='']=value.split('.');return BigInt(whole+fraction.padEnd(scale,'0'));};
  const total=legs.reduce((sum,leg)=>sum+scaled(prices[leg.leg_id])*BigInt(leg.ratio),0n),absolute=(total<0n?-total:total).toString().padStart(scale+1,'0');
  return (total<0n?'-':'')+absolute.slice(0,-scale)+'.'+absolute.slice(-scale).replace(/0+$/,'').padEnd(2,'0');
}
export function bindPriceEditor(workspace:HTMLElement,item:Row,signal:AbortSignal,esc:(v:unknown)=>string){
  const spec=workspaceSpec(item),dialog=document.createElement('dialog');dialog.className='workspace-price-dialog';
  dialog.setAttribute('aria-label','逐腿图上改价');workspace.append(dialog);
  let facts:Row|null=null,current:Row|null=null,busy=false,receiptId:string|null=null,selected='',edit:Row|null=null,notice='',prices:Record<string,string>={},policy:Row={},netOverride:string|null=null;
  let algorithmResult:Row|null=null,algorithmGroups=new Set<string>(),unknownCommand:string|null=null,resolvingUnknown=false;
  const quotes=new Map<string,Row>();const path=()=>'/rounds/'+encodeURIComponent(String(facts?.round_id));
  const context=()=>current?.control_context||{};
  const key=(roundId=facts?.round_id)=>`ati.options.chart-control.${JSON.stringify([sessionSubject(),roundId])}`;
  let loadTask:Promise<void>|null=null,loadRound:string|undefined,readingReceipt=false,receiptEpoch=0,receiptInvalidated=false;
  const changed=()=>workspace.dispatchEvent(new CustomEvent('workspace-reference-changed'));
  const fail=(e:unknown)=>{notice=e instanceof Error?e.message:'价格操作失败';if(e instanceof ApiError&&e.status===409)notice+='；状态已变化，请刷新并重新核对。';render();};
  async function load(){
    const id=facts?.round_id;if(!id)return;
    if(loadTask&&loadRound===id)return loadTask;
    loadRound=id;
    const task=(async()=>{const result=await request<Row>('/rounds/'+encodeURIComponent(id)+'/control-context',signal);if(signal.aborted||facts?.round_id!==id)return;if(result.round_id!==id)throw new Error('服务返回了其他轮次，已停止改价。');current=result;changed();})();
    loadTask=task;try{await task;}finally{if(loadTask===task){loadTask=null;loadRound=undefined;}}
  }
  function references(legId?:string):PriceReference[]{
    const c=context();if(!current)return [];const result:PriceReference[]=[];
    for(const group of c.reprice_groups||[]){
      if(!legId){result.push({value:group.signed_limit,label:group.action==='OPEN'?'活动入场委托净限价':'活动平仓委托净限价',color:'#8b62c5',input:'order',kind:group.action,scope:'order',groupId:group.group_id});continue;}
      const leg=spec.legs.find((l:Row)=>l.leg_id===legId),q=leg&&quotes.get(leg.contract.contract_id),side=(leg?.ratio>0)===(group.action==='OPEN')?'ask':'bid';
      if(number(q?.[side]))result.push({value:q![side],label:(group.action==='OPEN'?'入场':'平仓')+'腿报价分配参考 · 整组 '+group.signed_limit,color:'#8b62c5',input:'order',kind:group.action,scope:'order',groupId:group.group_id,legId});
    }
    if(c.requests?.['revise-prices']){
      if(legId&&['any','trailLeg'].includes(c.exit_policy?.rule?.mode)){
        const ref=c.exit_policy?.rule?.leg_prices?.find((r:Row)=>r.leg_id===legId);
        if(ref){result.push({value:c.leg_stops?.[legId]??ref.stop,label:'本轮逐腿 SL（可改）',color:'#d45d64',input:'protection',kind:'stop',scope:'protection',legId});
          if(c.exit_policy.rule.mode==='any')result.push({value:ref.take_profit,label:'本轮逐腿 TP（可改）',color:'#16816c',input:'protection',kind:'take_profit',scope:'protection',legId});}
      }else if(!legId&&['net','trailNet'].includes(c.exit_policy?.rule?.mode||'net')){
        result.push({value:c.effective_stop_value,label:'本轮组合 SL（可改）',color:'#d45d64',input:'protection',kind:'stop',scope:'protection'});
        if(number(c.exit_policy?.take_profit_value)&&(!c.exit_policy?.rule||c.exit_policy.rule.mode==='net'||c.exit_policy.rule.keep_take_profit))result.push({value:c.exit_policy.take_profit_value,label:'本轮组合 TP（可改）',color:'#16816c',input:'protection',kind:'take_profit',scope:'protection'});
      }
    }
    for(const reference of result){if(reference.scope==='protection')reference.lineStyle='solid';if(receiptId||unknownCommand)reference.label+=' · 最后已知，待核验';}
    if(algorithmResult)for(const group of algorithmResult.advice.field_groups.filter((g:Row)=>algorithmGroups.has(g.group_id))){
      const value=legId?group.leg_prices.find((leg:Row)=>leg.leg_id===legId)?.price:group.signed_net_value;
      const perLeg=['any','trailLeg'].includes(c.exit_policy?.rule?.mode);
      if(legId&&!perLeg || !legId&&perLeg)continue;
      result.push({value,label:(receiptId||unknownCommand?'GEX 预设 · 待回执，是否生效未知 · ':'GEX 预设 · 未生效 · ')+(group.group_id==='sl_prices'?'SL':'TP'),color:group.group_id==='sl_prices'?'#d45d64':'#16816c',
        lineStyle:'dashed',kind:group.group_id==='sl_prices'?'stop':'take_profit',scope:'preset',legId});
    }
    return result;
  }
  function applyAlgorithmGroups(){
    initialize();
    if(!algorithmResult)return;
    for(const group of algorithmResult.advice.field_groups.filter((g:Row)=>algorithmGroups.has(g.group_id))){
      const field=group.group_id==='sl_prices'?'stop':'take_profit';
      policy[group.group_id==='sl_prices'?'initial_stop_value':'take_profit_value']=group.signed_net_value;
      for(const leg of policy.rule?.leg_prices||[])leg[field]=group.leg_prices.find((price:Row)=>price.leg_id===leg.leg_id)?.price;
    }
    changed();
  }
  workspace.addEventListener('workspace-algorithm-price-preview',event=>{
    const detail=(event as CustomEvent<Row>).detail;
    detail.promise=(async()=>{
      if(busy||receiptId||unknownCommand||sessionStorage.getItem(key())||sessionStorage.getItem(key()+'.uncertain'))throw new Error('当前价格操作仍待回执，请先核对原操作。');
      const round=facts?.round_id;if(!round)throw new Error('当前没有运行轮次，不能创建运行价格预设。');
      await load();if(signal.aborted||facts?.round_id!==round)throw new Error('当前轮次已改变。');
      const c=context();if(!c.requests?.['revise-prices']||!['net','any'].includes(c.exit_policy?.rule?.mode))throw new Error('当前本轮退出方式不支持 GEX 固定价格组；现有人工改价仍可使用。');
      if(Date.parse(detail.result.expires_at)<=Date.now())throw new Error('GEX 建议已过期，请重新生成。');
      selected='protection';edit=null;algorithmResult=detail.result;
      algorithmGroups=new Set(detail.result.advice.field_groups.filter((g:Row)=>g.available&&['sl_prices','tp_prices'].includes(g.group_id)).map((g:Row)=>g.group_id));
      if(!algorithmGroups.size){algorithmResult=null;throw new Error('当前链情景没有可采纳的 SL / TP 组。');}
      applyAlgorithmGroups();notice='虚线是未生效预设；勾选只改变预览，一次确认后提交本轮修改。';
      if(!dialog.open)dialog.showModal();render();
    })();
  },{signal});
  function targets(){const c=context();return [...(c.reprice_groups||[]).map((g:Row)=>({id:g.group_id,label:(g.action==='OPEN'?'入场':'平仓')+'委托 · '+g.group_id})),...(c.requests?.['revise-prices']?[{id:'protection',label:'本轮持仓退出保护 · SL / TP'}]:[])];}
  function initialize(){
    const c=context(),group=(c.reprice_groups||[]).find((g:Row)=>g.group_id===selected);
    policy=copy(c.exit_policy||{});if(policy.rule?.leg_prices)policy.rule.leg_prices=policy.rule.leg_prices.map((r:Row)=>({...r,stop:c.leg_stops?.[r.leg_id]??r.stop}));
    if(c.effective_stop_value!=null)policy.initial_stop_value=c.effective_stop_value;
    netOverride=edit?.scope==='order'&&!edit.legId?String(edit.value):null;prices={};for(const leg of spec.legs){const q=quotes.get(leg.contract.contract_id),opening=group?.action!=='CLOSE';const side=(leg.ratio>0)===opening?'ask':'bid';prices[leg.leg_id]=number(q?.[side])?String(q![side]):'';}
    if(edit){if(selected==='protection'){const r=policy.rule?.leg_prices?.find((l:Row)=>l.leg_id===edit!.legId);if(r)r[edit.kind]=edit.value;else if(!edit.legId)policy[edit.kind==='stop'?'initial_stop_value':'take_profit_value']=edit.value;}else if(edit.legId)prices[edit.legId]=edit.value;}
  }
  function render(){if(!dialog.open)return;const c=context(),options=targets(),group=(c.reprice_groups||[]).find((g:Row)=>g.group_id===selected),protection=selected==='protection';let net='待补齐全部腿';try{net=netOverride??signedLegPrice(spec.legs,prices);}catch{/* Missing prices are explicit. */}
    dialog.innerHTML=`<header><div><h2>逐腿图上改价</h2><small>本轮 ${esc(facts?.round_no??'')} · 版本 ${esc(current?.resource_version??'—')} · 成交均价和实际仓位只读</small></div><button type="button" data-price-close aria-label="关闭改价">×</button></header><p class="section-note">${protection?'修改 TP 或恢复固定止损时，服务端校验原确认风险底线；跟踪止损的已生效检查点不可回退。逐腿触发仍按原退出规则整组执行；修改后需重新审核隔夜授权。':'逐腿价格用于计算整组净限价，不会拆成单腿订单。撤单期间新增成交仍先对账，再决定可替换的剩余数量。'}</p><form data-price-form><div class="form-grid"><label>本次修改对象<select name="target" ${busy||receiptId||unknownCommand?'disabled':''}>${options.map(o=>`<option value="${esc(o.id)}" ${o.id===selected?'selected':''}>${esc(o.label)}</option>`).join('')}</select></label><label>改价原因<input name="reason" required maxlength="1000" value="图上调整价格" ${busy||receiptId||unknownCommand?'disabled':''}></label></div>${options.length?`<div class="form-grid">${protection?`<label>组合有效 SL<input name="net-stop" inputmode="decimal" value="${esc(policy.initial_stop_value)}"></label><label>组合 TP<input name="net-tp" inputmode="decimal" value="${esc(policy.take_profit_value??'')}" ${policy.take_profit_value==null?'disabled':''}></label>${(policy.rule?.leg_prices||[]).map((r:Row,i:number)=>`<label>L${i+1} ${esc(optionLabel(spec.legs.find((leg:Row)=>leg.leg_id===r.leg_id)?.contract||{}))} · SL<input name="stop:${esc(r.leg_id)}" inputmode="decimal" value="${esc(r.stop)}"></label><label>L${i+1} ${esc(optionLabel(spec.legs.find((leg:Row)=>leg.leg_id===r.leg_id)?.contract||{}))} · TP<input name="tp:${esc(r.leg_id)}" inputmode="decimal" value="${esc(r.take_profit)}"></label>`).join('')}`:spec.legs.map((leg:Row,i:number)=>`<label>L${i+1} ${group?.action==='CLOSE'?(leg.ratio>0?'卖出平多':'买入平空'):(leg.ratio>0?'买入开多':'卖出开空')} × ${Math.abs(leg.ratio)} · ${esc(optionLabel(leg.contract))}<input name="price:${esc(leg.leg_id)}" inputmode="decimal" ${netOverride===null?'required':''} value="${esc(prices[leg.leg_id]||'')}"></label><label>L${i+1} 参考报价时间 / 质量<input readonly value="${esc(quotes.get(leg.contract.contract_id)?.as_of||'未收到')} · ${esc(quotes.get(leg.contract.contract_id)?.quality||'新鲜度未确认')}"></label>`).join('')}</div>${!protection?`<div class="form-grid"><label>原活动委托净限价<input readonly value="${esc(group?.signed_limit)}"></label><label>新组合净限价<input data-net-preview readonly value="${esc(net)}"></label></div><p class="section-note">${netOverride!==null?'本次直接修改整组净限价；下列逐腿报价仅供参考，不作为单腿委托。':'各腿初值来自最近收到的买卖侧报价（可能已过期，仅作输入参考）；请核对全部腿。'}订单仅接收整组有符号净限价，支持贷记及非 1:1 比例。</p>`:''}<label class="check"><input name="confirmed" type="checkbox" required>我已核对逐腿价格、影响对象和原确认风险范围</label>`:'<p>当前无可改价的活动委托或可修订持仓保护。后续轮次价格请在交易计划中编辑。</p>'}<p role="status" data-price-status>${esc(notice)}</p><footer><button type="button" data-price-refresh ${busy?'disabled':''}>读取最新状态</button><button type="button" data-next-plan ${busy||receiptId||unknownCommand?'disabled':''}>编辑后续计划</button><button class="primary" ${!options.some(o=>o.id===selected)||busy||receiptId||unknownCommand?'disabled':''}>${receiptId||unknownCommand?'等待真实回执':'核对并提交改价'}</button></footer></form>`;
    if(algorithmResult){
      dialog.querySelector('h2')!.textContent='确认 GEX 价格修改 · 当前交易';
      const preview=document.createElement('section');preview.className='runtime-algorithm-preview';
      preview.innerHTML=`<p>GEX ${esc(algorithmResult.provider_version)} · 报价源 ${esc(algorithmResult.request.quote_source)} · 有效至 ${esc(algorithmResult.expires_at)}</p><p>价格轴：${esc(spec.legs.map((leg:Row)=>optionLabel(leg.contract)+' × '+leg.ratio).join(' / '))} · ${context().exit_policy?.rule?.mode==='any'?'每腿期权价格':'固定组合净值'} · USD / 单位</p>${algorithmResult.advice.field_groups.filter((g:Row)=>['sl_prices','tp_prices'].includes(g.group_id)).map((group:Row)=>`<label><input type="checkbox" data-runtime-algorithm-group="${esc(group.group_id)}" ${algorithmGroups.has(group.group_id)?'checked':''} ${!group.available?'disabled':''}>${esc(group.label)}：${esc(group.group_id==='sl_prices'?c.effective_stop_value:c.exit_policy?.take_profit_value)} → ${esc(group.signed_net_value??'不可用')}</label>`).join('')}`;
      dialog.querySelector('form')!.prepend(preview);
      dialog.querySelectorAll<HTMLInputElement>('[name^="net-"],[name^="stop:"],[name^="tp:"]').forEach(input=>input.readOnly=true);
      dialog.querySelector<HTMLSelectElement>('[name=target]')!.disabled=true;
      const submit=dialog.querySelector<HTMLButtonElement>('form footer .primary')!;submit.textContent=receiptId||unknownCommand?'等待真实回执':'确认，立即修改当前交易';
      submit.disabled ||= !algorithmGroups.size || Date.parse(algorithmResult.expires_at)<=Date.now();
    }
    if(busy||receiptId||unknownCommand)dialog.querySelectorAll<HTMLInputElement>('input').forEach(input=>input.disabled=true);
  }
  async function open(detail?:Row){const roundId=facts?.round_id;algorithmResult=null;algorithmGroups.clear();changed();edit=detail||null;notice='正在读取可操作委托与保护版本…';if(!dialog.open)dialog.showModal();render();
    try{await load();if(signal.aborted||!dialog.open||facts?.round_id!==roundId)return;const c=context(),groups=c.reprice_groups||[];
      if(detail?.groupId){const group=groups.find((g:Row)=>g.group_id===detail.groupId&&g.action===detail.kind);if(!group){selected='';throw new Error('拖动对应的委托已不可操作，请刷新状态后重新选择。');}selected=group.group_id;}
      else if(detail?.scope==='protection'){if(!c.requests?.['revise-prices']){selected='';throw new Error('本轮保护已不可修订，请读取最新状态。');}selected='protection';}
      else if(detail?.kind==='entry'){selected=groups.find((g:Row)=>g.action==='OPEN')?.group_id||'';if(!selected)throw new Error('入场委托已不可改价，请编辑后续计划。');}
      else selected=groups[0]?.group_id||targets()[0]?.id||'';
      initialize();notice='';receiptId=sessionStorage.getItem(key(roundId));unknownCommand=sessionStorage.getItem(key(roundId)+'.uncertain');if(receiptId||unknownCommand){const saved=sessionStorage.getItem(key(roundId)+'.preview');if(saved){try{const retained=JSON.parse(saved);algorithmResult=retained.result;algorithmGroups=new Set(retained.groups);selected='protection';applyAlgorithmGroups();}catch{/* A corrupt local preview never unlocks the native request. */}}}render();if(receiptId||unknownCommand)void readReceipt();
    }catch(e){fail(e);}}
  async function readReceipt(){
    if(signal.aborted)return;
    if(unknownCommand){if(resolvingUnknown)return;resolvingUnknown=true;const command=unknownCommand,round=facts?.round_id;try{const resolution=await request<Row>('/baskets/'+encodeURIComponent(item.basket_id)+'/control-commands/'+encodeURIComponent(command),signal);if(signal.aborted||unknownCommand!==command||round!==facts?.round_id)return;if(resolution.receipt){receiptId=String(resolution.receipt.resource_id);sessionStorage.setItem(key(round),receiptId);sessionStorage.removeItem(key(round)+'.uncertain');unknownCommand=null;}else{notice='原价格请求结果仍未知；保持锁定，请读取原回执，不能再次提交。';render();return;}}catch(error){notice='暂时无法核对原价格请求；是否生效未知，请勿重发。'+(error instanceof Error?error.message:'');render();return;}finally{resolvingUnknown=false;}}
    if(!receiptId)return;
    if(readingReceipt){receiptInvalidated=true;return;}
    readingReceipt=true;receiptInvalidated=false;
    const id=receiptId,roundId=facts?.round_id,epoch=receiptEpoch,storageKey=key(roundId);
    try{const receipt=await request<Row>('/controls/'+encodeURIComponent(id),signal);if(signal.aborted||receiptId!==id||facts?.round_id!==roundId||epoch!==receiptEpoch)return;notice=(phases[receipt.phase]||receipt.phase)+(receipt.reasons?.length?' · '+receipt.reasons.join('、'):'');
      if(['SUCCEEDED','FAILED'].includes(receipt.phase)){sessionStorage.removeItem(storageKey);sessionStorage.removeItem(storageKey+'.preview');receiptId=null;if(receipt.phase==='SUCCEEDED'){algorithmResult=null;algorithmGroups.clear();changed();}await load();workspace.dispatchEvent(new CustomEvent('workspace-price-settled',{detail:{receipt}}));}render();
    }catch(e){if(signal.aborted||epoch!==receiptEpoch)return;notice='暂时无法读取回执，等待状态推送或点击刷新；请勿重复提交。'+(e instanceof Error?e.message:'');render();}
    finally{if(epoch===receiptEpoch){readingReceipt=false;if(receiptInvalidated&&receiptId&&!signal.aborted)void readReceipt();}}
  }
  // Committed control.state notifications invalidate only this exact receipt.
  // Register before initial reads/submission so a concurrent completion is kept.
  document.addEventListener('options-control-state',event=>{
    if((event as CustomEvent<Row>).detail?.control_id===receiptId)void readReceipt();
  },{signal});
  document.addEventListener('options-stream-ready',()=>{if(receiptId||unknownCommand)void readReceipt();},{signal});
  dialog.addEventListener('click',event=>{const el=event.target as Element;if(el.closest('[data-price-close]'))dialog.close();if(el.closest('[data-price-refresh]')){if(receiptId||unknownCommand)void readReceipt();else void open(edit||undefined);}if(el.closest('[data-next-plan]')){dialog.close();workspace.dispatchEvent(new CustomEvent('workspace-edit-plan'));}},{signal});
  dialog.addEventListener('change',event=>{const input=event.target as HTMLInputElement;if(input.name==='target'){selected=input.value;edit=null;initialize();render();}},{signal});
  dialog.addEventListener('change',event=>{const input=event.target as HTMLInputElement;if(input.dataset.runtimeAlgorithmGroup){input.checked?algorithmGroups.add(input.dataset.runtimeAlgorithmGroup):algorithmGroups.delete(input.dataset.runtimeAlgorithmGroup);applyAlgorithmGroups();render();}},{signal});
  const clearPreview=()=>{if(!busy&&!receiptId&&!unknownCommand){algorithmResult=null;algorithmGroups.clear();changed();}};
  dialog.addEventListener('close',clearPreview,{signal});dialog.addEventListener('cancel',clearPreview,{signal});
  dialog.addEventListener('input',event=>{const input=event.target as HTMLInputElement;if(input.name.startsWith('price:')){netOverride=null;prices[input.name.slice(6)]=input.value;const out=dialog.querySelector<HTMLInputElement>('[data-net-preview]');if(out)try{out.value=signedLegPrice(spec.legs,prices);}catch{out.value='请补齐全部腿';}}},{signal});
  dialog.addEventListener('submit',event=>{event.preventDefault();if(busy||receiptId||unknownCommand)return;const form=dialog.querySelector<HTMLFormElement>('form')!,values=new FormData(form);if(!form.reportValidity()||!values.has('confirmed'))return;busy=true;const submittingRound=facts?.round_id,submittingPath=path(),storageKey=key(submittingRound);notice='正在提交；以当前委托和保护回报为准…';
    void(async()=>{try{const c=context(),isProtection=selected==='protection',group=(c.reprice_groups||[]).find((g:Row)=>g.group_id===selected);let body:Row,endpoint:string;
      if(isProtection){if(!c.requests?.['revise-prices'])throw new Error('本轮保护已不可修订，请读取最新状态。');const next=copy(policy);next.initial_stop_value=String(values.get('net-stop'));if(next.take_profit_value!=null)next.take_profit_value=String(values.get('net-tp'));for(const r of next.rule?.leg_prices||[]){r.stop=String(values.get('stop:'+r.leg_id));r.take_profit=String(values.get('tp:'+r.leg_id));}body={...c.requests['revise-prices'],exit_policy:next,new_stop_value:next.initial_stop_value,price_revision:true};endpoint='revise-prices';}
      else{if(!group)throw new Error('该委托已不可改价，请重新读取。');body={...group.request,new_signed_limit:netOverride??signedLegPrice(spec.legs,prices),...(netOverride===null?{leg_prices:spec.legs.map((l:Row)=>({leg_id:l.leg_id,price:prices[l.leg_id]}))}:{})};endpoint='reprice';}
      if(algorithmResult){if(Date.parse(algorithmResult.expires_at)<=Date.now())throw new Error('GEX 价格预设已过期，请重新生成。');body.price_algorithm_adoption={result_id:algorithmResult.result_id,snapshot_hash:algorithmResult.snapshot_hash,selected_group_ids:[...algorithmGroups],manual_conflicts_confirmed:true};}
      body.reason=String(values.get('reason'));if(algorithmResult)sessionStorage.setItem(storageKey+'.preview',JSON.stringify({result:algorithmResult,groups:[...algorithmGroups]}));render();const receipt=await request<Row>(submittingPath+'/'+endpoint,signal,body,false,command=>{unknownCommand=command;sessionStorage.setItem(storageKey+'.uncertain',command);});sessionStorage.removeItem(storageKey+'.uncertain');unknownCommand=null;sessionStorage.setItem(storageKey,String(receipt.resource_id));if(signal.aborted||facts?.round_id!==submittingRound)return;receiptId=String(receipt.resource_id);notice='已受理，等待真实服务回执';void readReceipt();
    }catch(e){if(e instanceof ApiError&&e.status<500){unknownCommand=null;sessionStorage.removeItem(storageKey+'.uncertain');}if(unknownCommand){notice='价格请求结果未知，已锁定。按原请求读取回执；当前线仅代表最后已知状态。';render();}else fail(e);}finally{busy=false;render();}})();
  },{signal});
  workspace.addEventListener('workspace-price-edit',event=>{if((event.target as Element).closest('[data-market-owner]')&& (event.target as Element).closest('[data-market-owner]')!==workspace)return;const detail=(event as CustomEvent<Row>).detail;
    const active=!!facts?.round_id&&facts.stage!=='archive'&&!['CANCELED','BLOCKED'].includes(facts.round_state);
    if(detail.scope==='plan'&&(!active || detail.kind==='entry'&&!(context().reprice_groups||[]).some((g:Row)=>g.action==='OPEN'))){const card=detail.legId?Array.from(workspace.querySelectorAll<HTMLElement>('[data-leg]')).find(c=>c.dataset.leg===detail.legId&&(!c.closest('[data-market-owner]')||c.closest('[data-market-owner]')===workspace)):workspace;const input=card?.querySelector<HTMLInputElement>(`[name="${detail.input}"]`);if(input){input.value=detail.value;input.dispatchEvent(new Event('input',{bubbles:true}));}workspace.dispatchEvent(new CustomEvent('workspace-edit-plan',{detail}));return;}
    if(detail.scope==='plan'&&active&&detail.kind!=='entry'){if(detail.legId&&!['any','trailLeg'].includes(context().exit_policy?.rule?.mode)){workspace.dispatchEvent(new CustomEvent('workspace-edit-plan',{detail}));return;}detail.scope='protection';}void open(detail);
  },{signal});
  workspace.addEventListener('workspace-observation',event=>{if((event.target as Element).closest('[data-market-owner]')&& (event.target as Element).closest('[data-market-owner]')!==workspace)return;const v=(event as CustomEvent<Row>).detail;for(const q of v.quotes||[])quotes.set(q.contract_id,q);if(v.workspace){const before=facts?.round_id,priorPhase=JSON.stringify([facts?.round_state,facts?.protection?.status,facts?.protection?.active_close_group_id]);facts=v.workspace;const phase=JSON.stringify([facts?.round_state,facts?.protection?.status,facts?.protection?.active_close_group_id]);if(before!==facts?.round_id){current=null;receiptId=null;unknownCommand=null;receiptEpoch++;readingReceipt=false;receiptInvalidated=false;if(dialog.open)dialog.close();if(facts?.round_id)void load().catch(()=>{});}else if(facts?.round_id&&phase!==priorPhase&&!dialog.open)void load().catch(()=>{});}},{signal});
  workspace.addEventListener('click',event=>{if((event.target as Element).closest('[data-market-owner]')&& (event.target as Element).closest('[data-market-owner]')!==workspace)return;if((event.target as Element).closest('[data-open-price-editor]'))void open();},{signal});
  // A keyboard and no-history entry point remains available when no bars have arrived.
  const toolbar=workspace.querySelector('.market-toolbar');if(toolbar){const button=document.createElement('button');button.type='button';button.dataset.openPriceEditor='';button.textContent='图上改价 / 价格管理';toolbar.append(button);}
  signal.addEventListener('abort',()=>{dialog.close();dialog.remove();},{once:true});
  return {references};
}

