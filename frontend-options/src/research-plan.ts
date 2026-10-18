import {optionLabel} from './contract-labels';
import {request} from './api';

type Row=Record<string,unknown>;
const row=(value:unknown):Row=>value && typeof value==='object' && !Array.isArray(value)?value as Row:{};
const rows=(value:unknown):Row[]=>Array.isArray(value)?value.map(row):[];
function localTime(value:unknown){
  if(typeof value!=='string' || isNaN(Date.parse(value)))return '';
  const date=new Date(value);
  return new Date(date.valueOf()-date.getTimezoneOffset()*60000).toISOString().slice(0,23);
}
function fixedTarget(item:Row){const selection=row(row(item.origin).selection);return selection.target_at ?? row(selection.view).target_at ?? row(row(item.draft).model_policy).target_at;}

export function researchInputSummary(inputs:unknown,esc:(value:unknown)=>string){
  const parsed=row(inputs),quote=row(parsed.underlying_quote),valuations=rows(parsed.valuations);
  return `<p>标的 ${esc(quote.underlying)} · Bid / Ask ${esc(quote.bid)} / ${esc(quote.ask)} · ${esc(quote.as_of)} · ${esc(quote.source)}</p><div class="table-wrap"><table><thead><tr><th>合约</th><th>IV / 来源 / 时刻</th><th>利率 / 分红 / 日历版本</th><th>分红覆盖 / 最后交易时刻</th></tr></thead><tbody>${valuations.map(value=>{const contract=row(value.contract);return `<tr><td>${esc(optionLabel(contract))}<br>${esc(contract.expiry)}</td><td>${esc(value.sigma ?? '—')}<br>${esc(value.iv_source)}<br>${esc(value.iv_as_of)}</td><td>${esc(value.curve_version)} / ${esc(value.dividend_version)} / ${esc(value.calendar_version)}</td><td>${value.dividend_coverage_complete?'完整':'未知'}<br>${esc(value.dividend_coverage_from)} — ${esc(value.dividend_coverage_to)}<br>${esc(value.last_trade_at)}</td></tr>`;}).join('')}</tbody></table></div>`;
}

export function researchPlan(item:Row,esc:(value:unknown)=>string){
  const target=fixedTarget(item),view=row(row(row(item.origin).selection).view);
  const field=(name:string,label:string,value:unknown='',type='text',extra='')=>`<label>${label}<input name="${name}" type="${type}" value="${esc(value)}" ${extra}></label>`;
  return `<details id="research-plan" class="card pad"><summary>B 模型与 T03 / T04 / T05 / T06 研究估价</summary>
    <p class="section-note">可使用服务器参考来源和当前本地报价，或导入已有模型输入。保留各输入的时间与版本。研究估价不改变已保存交易参数。</p>
    <form id="research-inputs"><label>模型输入来源<select id="research-input-mode"><option value="file">导入研究输入文件</option><option value="server">服务器参考来源与本地报价</option></select></label><label>模型输入文件<input id="research-source" type="file" accept=".json,application/json" required></label>
    <div id="research-source-summary" role="status">尚未读取模型输入</div>
    <div class="form-grid">${field('target_at',target?'导入方案的固定目标时刻':'目标时刻',localTime(target),'datetime-local',`step="0.001" required ${target?'readonly':''}`)}</div>
    <fieldset><legend><label><input name="use_threshold" type="checkbox">计算 T03 标的阈值方案</label></legend><div class="form-grid" data-research-terms="threshold" hidden>
    ${field('level','标的触发价')}<label>触发方向<select name="direction"><option value="AT_OR_BELOW">不高于触发价</option><option value="AT_OR_ABOVE">不低于触发价</option></select></label>
    ${field('valid_from','触发有效期开始','','datetime-local','step="0.001"')}${field('valid_until','触发有效期结束','','datetime-local','step="0.001"')}</div></fieldset>
    <fieldset><legend><label><input name="use_profit_cap" type="checkbox">计算 T05 目标利润方案</label></legend><div class="form-grid" data-research-terms="profit_cap" hidden>
    ${field('target_prices','目标标的价格（区间填两个端点，逗号分隔）',view.target_price ?? [view.target_low,view.target_high].filter(Boolean).join(','))}
    ${field('iv_shift_decimal','目标 IV 移位（小数）',view.iv_shift_decimal ?? '')}
    ${field('minimum_profit_cash','最低目标净利润（全部组数，USD）')}${field('round_trip_fee_bound_cash','往返费用上界（全部组数，USD）')}${field('exit_spread_bound_cash','退出价差上界（全部组数，USD）')}</div></fieldset>
    <fieldset><legend><label><input name="use_stress_cap" type="checkbox">计算 T06 压力情景上限</label></legend><div class="form-grid" data-research-terms="stress_cap" hidden>
    ${field('stress_spot_min','采样标的最低价')}${field('stress_spot_max','采样标的最高价')}${field('stress_spot_step','价格步长（最多 20 段）')}
    ${field('stress_target_times','采样 UTC 时刻（ISO 格式，逗号分隔，最多 3 个）')}${field('stress_iv_shifts','IV 小数移位（逗号分隔，须包含零两侧）')}
    ${field('stress_maximum_loss_cash','采样损失预算（全部组数，USD）')}${field('stress_round_trip_fee_bound_cash','往返费用上界（全部组数，USD）')}${field('stress_liquidity_haircut_cash','退出流动性折价（全部组数，USD）')}
    <p>包含采样域内的所有内部行权价；最多 128 个价格、时间与 IV 组合。采样最低值不是全局最坏值或置信区间。</p></div></fieldset>
    <button class="primary" id="generate-research" disabled>计算研究方案</button><p class="section-note">缺失或过期输入会显示具体原因。研究计算不授权交易。</p></form></details>`;
}

export function bindResearchPlan(item:Row,signal:AbortSignal,esc:(value:unknown)=>string,
  run:(action:()=>Promise<void>)=>Promise<void>,active:()=>boolean,canGenerate:()=>boolean,show:(proposal:Row)=>void,onError:(error:unknown)=>void){
  const form=document.querySelector<HTMLFormElement>('#research-inputs');if(!form)return;
  const summary=document.querySelector<HTMLElement>('#research-source-summary')!;
  const fileInput=form.querySelector<HTMLInputElement>('#research-source')!;
  const button=form.querySelector<HTMLButtonElement>('#generate-research')!;
  let inputs:Row|null=null,loadVersion=0;
  const mode=form.querySelector<HTMLSelectElement>('#research-input-mode')!;
  const serverMode=()=>mode.value==='server';
  mode.addEventListener('change',()=>{
    loadVersion++;fileInput.disabled=serverMode();fileInput.required=!serverMode();
    summary.textContent=serverMode()?'计算时由服务器读取固定参考来源及当前本地报价。':'请选择研究输入文件。';
    button.disabled=!(serverMode() || inputs) || !canGenerate();
  },{signal});
  const input=(name:string)=>form.elements.namedItem(name) as HTMLInputElement;
  const value=(name:string)=>input(name).value.trim();
  const enabled=(name:string)=>input('use_'+name).checked;
  const saved=row(row(item.draft).model_policy);
  for(const name of ['threshold','profit_cap','stress_cap']){
    const terms=row(saved[name]);if(!Object.keys(terms).length)continue;
    input('use_'+name).checked=true;
    for(const [key,current] of Object.entries(terms)){
      const control=form.elements.namedItem(name==='stress_cap'?'stress_'+key:key) as HTMLInputElement|HTMLSelectElement|null;if(!control)continue;
      control.value=key==='valid_from' || key==='valid_until'?localTime(current):Array.isArray(current)?current.join(','):String(current);
    }
  }

  form.addEventListener('input',()=>{document.querySelector('#proposal-results')!.innerHTML='';},{signal});
  const updateTerms=(name:string)=>{
    const host=form.querySelector<HTMLElement>(`[data-research-terms="${name}"]`)!;
    host.hidden=!enabled(name);
    host.querySelectorAll<HTMLInputElement|HTMLSelectElement>('input,select').forEach(control=>{control.disabled=host.hidden;control.required=!host.hidden;});
  };
  for(const name of ['threshold','profit_cap','stress_cap']){
    updateTerms(name);input('use_'+name).addEventListener('change',()=>updateTerms(name),{signal});
  }
  fileInput.addEventListener('change',()=>{
    const version=++loadVersion;inputs=null;button.disabled=true;summary.textContent='读取模型输入…';
    void (async()=>{
      try{
        const file=fileInput.files?.[0];if(!file){summary.textContent='尚未读取模型输入';return;}
        if(file.size>1024*1024)throw new Error('模型输入文件不能超过 1 MB。');
        const parsed=row(JSON.parse(await file.text())),quote=row(parsed.underlying_quote),valuations=rows(parsed.valuations);
        if(!active() || version!==loadVersion)return;
        if(!quote.underlying || !quote.as_of || !quote.source || !valuations.length)throw new Error('文件需要包含标的报价与逐腿模型输入。');
        inputs=parsed;
        summary.innerHTML=researchInputSummary(parsed,esc);
        for(const name of ['threshold','profit_cap','stress_cap']){
          const terms=row(parsed[name]);input('use_'+name).checked=Object.keys(terms).length>0;
          for(const [key,value] of Object.entries(terms)){
            const control=form.elements.namedItem(name==='stress_cap'?'stress_'+key:key) as HTMLInputElement|null;if(!control)continue;
            control.value=control.type==='datetime-local'?localTime(value):Array.isArray(value)?value.join(','):String(value);
          }
          updateTerms(name);
        }
        button.disabled=!canGenerate();
      }catch(error){if(active() && version===loadVersion){inputs=null;summary.textContent='模型输入未读取';onError(error);}}
    })();
  },{signal});
  const time=(name:string)=>{
    const original=row(inputs?.threshold ?? saved.threshold)[name];
    if(typeof original==='string' && value(name)===localTime(original))return original;
    const at=new Date(value(name));if(isNaN(at.valueOf()))throw new Error('请填写有效的目标与触发时刻。');return at.toISOString();
  };
  form.addEventListener('submit',event=>{
    event.preventDefault();if((!inputs && !serverMode()) || !canGenerate() || !form.reportValidity())return;
    let modelInputs:Row,target:unknown;
    try{
      if(!enabled('threshold') && !enabled('profit_cap') && !enabled('stress_cap'))throw new Error('请至少选择一种模型方案。');
      target=fixedTarget(item) ?? time('target_at');
      modelInputs={...(inputs || {}),threshold:enabled('threshold')?{level:value('level'),direction:value('direction'),valid_from:time('valid_from'),valid_until:time('valid_until')}:null,
        profit_cap:enabled('profit_cap')?{target_prices:value('target_prices').split(/[,，]/).map(value=>value.trim()).filter(Boolean),iv_shift_decimal:value('iv_shift_decimal'),minimum_profit_cash:value('minimum_profit_cash'),round_trip_fee_bound_cash:value('round_trip_fee_bound_cash'),exit_spread_bound_cash:value('exit_spread_bound_cash'),cash_basis:'TOTAL_GROUPS'}:null,
        ...(enabled('stress_cap')?{stress_cap:{spot_min:value('stress_spot_min'),spot_max:value('stress_spot_max'),spot_step:value('stress_spot_step'),target_times:value('stress_target_times').split(/[,，]/).map(v=>v.trim()).filter(Boolean),iv_shifts:value('stress_iv_shifts').split(/[,，]/).map(v=>v.trim()).filter(Boolean),maximum_loss_cash:value('stress_maximum_loss_cash'),round_trip_fee_bound_cash:value('stress_round_trip_fee_bound_cash'),liquidity_haircut_cash:value('stress_liquidity_haircut_cash'),cash_basis:'TOTAL_GROUPS'}}:{})};
      if(!enabled('stress_cap'))delete modelInputs.stress_cap;
    }catch(error){onError(error);return;}
    void run(async()=>{
      const spec=row(row(item.draft).spec),proposalRequest={expected_version:item.resource_version,groups:spec.groups,template_pins:spec.template_pins || [],target_at:target};
      const body=serverMode()?{proposal:proposalRequest,threshold:modelInputs.threshold,profit_cap:modelInputs.profit_cap,...(modelInputs.stress_cap?{stress_cap:modelInputs.stress_cap}:{})}:{proposal:proposalRequest,model_inputs:modelInputs};
      const job=await request<Row>('/baskets/'+encodeURIComponent(String(item.basket_id))+(serverMode()?'/server-research-proposals':'/research-proposals'),signal,body,true);
      const proposal=await request<Row>('/proposals/'+encodeURIComponent(String(job.resource_id)),signal);if(active())show(proposal);
    });
  },{signal});
}
