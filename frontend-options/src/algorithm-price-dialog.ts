import {request,ApiError} from './api';
import {workspaceSpec} from './workspace-model';
import {optionLabel} from './contract-labels';
import './algorithm-price-dialog.css';
import './plan-composer.css';

type Row=Record<string,any>;
type Hooks={read:()=>Row;apply:(result:Row,groups:string[])=>void;runtime?:()=>boolean};
const fields:Record<string,string>={entry_prices:'entry',sl_prices:'stop',tp_prices:'take_profit'};
const valid=(value:unknown)=>value!==null&&value!==undefined&&String(value).trim()!==''&&Number.isFinite(Number(value));

/** Common algorithm launcher. Conditions always live in a separate modal. */
export function bindAlgorithmPriceDialog(workspace:HTMLElement,item:Row,signal:AbortSignal,esc:(value:unknown)=>string,hooks:Hooks){
  const dialog=document.createElement('dialog');dialog.className='algorithm-price-dialog';dialog.setAttribute('aria-label','算法价格推荐');
  workspace.append(dialog);
  const spec=workspaceSpec(item),legs:Row[]=spec.legs||[];
  let result:Row|null=null,providers:Row[]=[],busy=false,unknown=false,error='',body:Row|null=null,baseContext='',selected=new Set<string>(),source='B',horizon='60',radius='10';
  const manualEntries:Record<string,string>={};
  let providerRead:AbortController|null=null;
  let expiryTimer:ReturnType<typeof setTimeout>|undefined;
  const inputs=()=>hooks.read();
  const current=(leg:Row,group:string)=>workspace.querySelector<HTMLInputElement>(`[data-leg="${leg.leg_id}"] [name="leg-${fields[group]}"]`)?.value??spec.exit_policy?.rule?.leg_prices?.find((r:Row)=>r.leg_id===leg.leg_id)?.[fields[group]]??'';
  const fingerprint=()=>JSON.stringify({request:inputs(),prices:legs.map(leg=>[leg.leg_id,...Object.keys(fields).map(group=>current(leg,group))])});
  const runtime=()=>hooks.runtime?.()??false;
  const stale=()=>!result||result.availability!=='AVAILABLE'||Date.parse(result.expires_at)<=Date.now()||fingerprint()!==baseContext;
  function render(){
    if(!dialog.open)return;
    clearTimeout(expiryTimer);
    if(result&&Date.parse(result.expires_at)>Date.now())expiryTimer=setTimeout(()=>{error='建议已过期，请重新生成；原输入和当前交易未因过期而修改。';render();},Math.min(Date.parse(result.expires_at)-Date.now()+1,2147483647));
    const focused=document.activeElement instanceof HTMLInputElement&&dialog.contains(document.activeElement)?document.activeElement:null;
    const focus=focused?{name:focused.name,value:focused.value,group:focused.dataset.gexGroup,manual:focused.dataset.gexManual}:null;
    const focusedSource=dialog.contains(document.activeElement)?(document.activeElement as HTMLElement)?.dataset.gexSource:undefined;
    const available=providers.find(provider=>provider.provider_id==='gex_rules'&&provider.capabilities.includes('plan_pricing'));
    dialog.innerHTML=`<header><div><h2>算法价格推荐</h2><p>固定 ${esc(legs.length)} 腿 · ${esc(legs[0]?.contract.underlying)} · USD / 单位</p></div><button type="button" data-algorithm-close aria-label="关闭算法价格推荐">×</button></header>
      <form data-algorithm-form><div class="algorithm-choice-row">
        <div class="algorithm-choice-group"><span class="algorithm-choice-label" id="gex-algorithm-label">算法</span><div class="composer-source-tags" role="group" aria-labelledby="gex-algorithm-label"><button type="button" data-gex-provider="gex_rules" aria-pressed="true" ${busy||unknown?'disabled':''}>GEX ${esc(available?.provider_version||'')}</button></div><button type="submit" class="primary" ${busy||!available?'disabled':''}>${busy?'生成中…':unknown?'核对原建议请求':'生成价格建议'}</button></div>
        <div class="algorithm-choice-group"><span class="algorithm-choice-label" id="gex-source-label">报价来源</span><div class="composer-source-tags" role="group" aria-labelledby="gex-source-label">${[['A','行情 A'],['B','模型 B'],['MANUAL','人工参考']].map(([value,label])=>`<button type="button" data-gex-source="${value}" aria-pressed="${source===value}" ${busy||unknown?'disabled':''}>${label}</button>`).join('')}</div></div>
      </div>
      <div class="form-grid"><label>情景期限 / 分钟<input name="gex-horizon" type="number" min="1" max="1440" step="1" required value="${esc(horizon)}" ${busy||unknown?'disabled':''}></label><label>链查询半径 / USD<input name="gex-radius" type="number" min="1" max="100" step="1" required value="${esc(radius)}" ${busy||unknown?'disabled':''}></label></div>
      ${source==='MANUAL'?`<div class="form-grid">${legs.map((leg,i)=>`<label>L${i+1} ${esc(optionLabel(leg.contract))} · 人工入场参考<input data-gex-manual="${esc(leg.leg_id)}" inputmode="decimal" required value="${esc(manualEntries[leg.leg_id]??current(leg,'entry_prices'))}" ${busy||unknown?'disabled':''}></label>`).join('')}</div>`:''}
      <p class="section-note">GEX 从原生期权链计算 OI 分布与无符号 Gamma 代理，再以已绑定的美式模型估计固定腿情景。期限和查询半径只用于此次建议。报价源与算法分开，不调用 AI；生成不修改价格或交易。采纳时使用 GEX 链情景替代原价格观点，保留其余计划设置。</p>
      <p role="status">${esc(error)}</p></form>
      ${result?`<section aria-label="冻结价格建议"><p>${esc(result.availability==='AVAILABLE'?'研究参考可用':'数据不足，暂不可评估')} · ${esc(result.chain_result?.normalized_context?.as_of)} · 参考有效至 ${esc(result.expires_at)}</p>
      <p>报价源 ${esc(result.request.quote_source)} · ${esc(result.chain_result?.normalized_context?.source)} · 链快照 ${esc(result.chain_result?.normalized_context?.snapshot_id)}</p>
      ${result.reason_codes?.length?`<p>${esc(result.reason_codes.join(' · '))}。数据未齐备，现有人工流程仍可使用。</p>`:''}
      ${!runtime()&&result.advice?result.advice.field_groups.map((group:Row)=>`<section class="algorithm-price-group"><label><input type="checkbox" data-gex-group="${esc(group.group_id)}" ${selected.has(group.group_id)?'checked':''} ${!group.available?'disabled':''}>${esc(group.label)} · ${esc(group.signed_net_value??'不可用')}</label>${group.reason_codes.length?`<small>${esc(group.reason_codes.join(' · '))}</small>`:''}${group.leg_prices.length?`<table><thead><tr><th>固定合约 / 比例</th><th>当前输入</th><th>建议</th></tr></thead><tbody>${group.leg_prices.map((price:Row)=>{const leg=legs.find(l=>l.leg_id===price.leg_id)!;return `<tr><td>${esc(optionLabel(leg.contract))} × ${esc(leg.ratio)}</td><td>${esc(current(leg,group.group_id))}</td><td>${esc(price.price)}</td></tr>`;}).join('')}</tbody></table>`:''}</section>`).join(''):''}
      ${result.advice?`<p class="section-note">${esc(result.advice.limitations.join(' '))}</p>`:''}
      <details><summary>冻结链、原生模型及完整价格证据</summary><pre>${esc(JSON.stringify(result,null,2))}</pre></details></section>`:''}
      <footer><button type="button" data-algorithm-close>返回原页面</button>${!runtime()&&result?.advice?`<label><input type="checkbox" data-gex-conflicts>我已核对差异，同意替换勾选组中的人工价格</label><button type="button" class="primary" data-gex-adopt ${stale()||!selected.size?'disabled':''}>采纳勾选组到草稿</button>`:''}</footer>`;
    if(focusedSource)dialog.querySelector<HTMLButtonElement>(`[data-gex-source="${focusedSource}"]`)?.focus();
    if(focus)Array.from(dialog.querySelectorAll<HTMLInputElement>('input')).find(input=>focus.name?input.name===focus.name&&input.value===focus.value:focus.group?input.dataset.gexGroup===focus.group:focus.manual?input.dataset.gexManual===focus.manual:false)?.focus();
  }
  async function open(){
    if(!dialog.open)dialog.showModal();error='';render();
    providerRead?.abort();providerRead=new AbortController();const child=providerRead;
    try{const value=await request<Row>('/algorithm-providers',child.signal);if(child.signal.aborted||!dialog.open)return;providers=value.items;render();}
    catch(reason){if(!child.signal.aborted){error=reason instanceof Error?reason.message:'算法目录读取失败';render();}}
  }
  function close(){providerRead?.abort();clearTimeout(expiryTimer);dialog.close();}
  async function generate(){
    if(busy)return;
    let received=false;
    try{
      if(!unknown){
        const base=inputs();
        body={...base,mode:runtime()?'RUNTIME':'PLAN',scenario:{...base.scenario,algorithm:'quote',opinion_enabled:false,target_at:null,entry_at:null},provider_id:'gex_rules',quote_source:source,horizon_minutes:Number(horizon),strike_radius_usd:radius,
          manual_entries:source==='MANUAL'?Object.fromEntries(legs.map(leg=>[leg.leg_id,dialog.querySelector<HTMLInputElement>(`[data-gex-manual="${leg.leg_id}"]`)!.value])):{}};
        baseContext=fingerprint();
      }
      busy=true;error='';render();
      const value=await request<Row>('/baskets/'+encodeURIComponent(item.basket_id)+'/algorithm-price-advice',signal,body,true);
      received=true;
      if(signal.aborted)return;
      result=value;unknown=false;selected=new Set(value.advice?.field_groups.filter((group:Row)=>group.available&&group.group_id!=='structural_exit').map((group:Row)=>group.group_id)||[]);
      if(dialog.open&&runtime()&&value.advice){
        if(stale())throw new Error('生成期间价格或条件已改变，请重新生成建议。');
        const detail:Row={result:value};workspace.dispatchEvent(new CustomEvent('workspace-algorithm-price-preview',{detail}));
        if(!detail.promise)throw new Error('当前运行价格确认尚未就绪，请先读取本轮状态。');
        await detail.promise;close();
      }
    }catch(reason){
      if(signal.aborted)return;
      unknown=!!body&&!received&&(!(reason instanceof ApiError)||reason.status>=500);
      error=(reason instanceof Error?reason.message:'建议未完成')+(unknown?'；再次点击只核对原请求，不能当作价格已应用。':'');
    }finally{busy=false;render();}
  }
  dialog.addEventListener('submit',event=>{event.preventDefault();void generate();},{signal});
  dialog.addEventListener('click',event=>{
    const target=event.target as Element;
    const sourceTag=target.closest<HTMLButtonElement>('[data-gex-source]');
    if(sourceTag&&!busy&&!unknown){source=sourceTag.dataset.gexSource!;result=null;selected.clear();render();}
    if(target.closest('[data-algorithm-close]'))close();
    if(target.closest('[data-gex-adopt]')&&result&&!stale()){
      if(!dialog.querySelector<HTMLInputElement>('[data-gex-conflicts]')?.checked){error='请明确确认勾选组的价格差异；未修改原输入。';render();return;}
      try{hooks.apply(result,[...selected]);close();}catch(reason){error=reason instanceof Error?reason.message:'采纳失败';render();}
    }
  },{signal});
  dialog.addEventListener('change',event=>{const input=event.target as HTMLInputElement;
    if(input.name==='gex-horizon'||input.name==='gex-radius')render();
    if(input.dataset.gexGroup){input.checked?selected.add(input.dataset.gexGroup):selected.delete(input.dataset.gexGroup);render();}
  },{signal});
  dialog.addEventListener('input',event=>{const input=event.target as HTMLInputElement;
    if(input.name==='gex-horizon')horizon=input.value;if(input.name==='gex-radius')radius=input.value;
    if(input.dataset.gexManual)manualEntries[input.dataset.gexManual]=input.value;
    if((['gex-horizon','gex-radius'].includes(input.name)||input.dataset.gexManual)&&result){result=null;selected.clear();}
  },{signal});
  dialog.addEventListener('cancel',()=>{providerRead?.abort();clearTimeout(expiryTimer);},{signal});
  const button=(label:string)=>{const node=document.createElement('button');node.type='button';node.textContent=label;node.setAttribute('aria-haspopup','dialog');node.addEventListener('click',()=>void open(),{signal});return node;};
  workspace.querySelector('.composer-price-actions')?.append(button('GEX 价格推荐'));
  workspace.querySelector('.market-toolbar')?.append(button('GEX 价格推荐'));
  workspace.addEventListener('workspace-open-algorithm-pricing',()=>void open(),{signal});
  signal.addEventListener('abort',()=>{providerRead?.abort();clearTimeout(expiryTimer);dialog.close();dialog.remove();},{once:true});
}
