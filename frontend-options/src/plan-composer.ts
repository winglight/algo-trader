import {workspaceSpec} from './workspace-model';
import {optionLabel} from './contract-labels';
import {request} from './api';
import {applyPlanFieldDefaults,applyAccountPlanDefaults} from './plan-field-defaults';
import './plan-composer.css';

type Row=Record<string,any>;
type Escape=(value:unknown)=>string;
const names:Record<string,string>={net:'组合价格止损 / 止盈',any:'任一腿触价，整组退出',trailNet:'追踪组合净价',trailLeg:'追踪每腿价格',trailSpot:'追踪底层价格',profit:'盈利后保本 / 分段退出'};
const profileNames:Record<string,string>={T01:'报价定价方案',T02:'限价等待方案',T03:'标的阈值方案',T04:'突破确认方案',T05:'目标利润方案',T06:'压力情景方案',T07:'追踪保护方案',T08:'盈利保本方案',T09:'固定价格与截止退出',T10:'收入策略方案'};
const money=(value:unknown)=>value!==''&&value!==null&&value!==undefined&&Number.isFinite(Number(value))?Number(value).toLocaleString('en-US',{maximumFractionDigits:4}):'待计算';

/** Organize the actual form controls by user decisions, keeping the original form contract. */
export function preparePlanComposer(settings:HTMLDialogElement,workspace:HTMLElement,item:Row,signal:AbortSignal,esc:Escape){
  const body=settings.querySelector<HTMLElement>('.unified-plan-content')!,editor=settings.querySelector<HTMLElement>('.plan-editor')!,form=settings.querySelector<HTMLFormElement>('#preferences')!;
  if(!body||!editor||!form)return;
  // Controls moved outside the original form retain their submission owner.
  form.querySelectorAll<HTMLInputElement|HTMLSelectElement|HTMLTextAreaElement>('input,select,textarea').forEach(el=>el.setAttribute('form','preferences'));
  applyPlanFieldDefaults(workspace,item);
  const spec=workspaceSpec(item),savedModel=item.draft?.model_policy||item.plan_reference_snapshot?.model_policy||{},originalProfile=String(savedModel.kind||item.draft?.adopted_variant_id||spec.plan_profile||spec.template_pins?.find((pin:Row)=>['PRICING','TIMING'].includes(pin.kind))?.template_id||''),modelProfile=Boolean(savedModel.kind||spec.template_pins?.some((pin:Row)=>['PRICING','TIMING'].includes(pin.kind)))&&!['T07','T08','T09'].includes(originalProfile),legacyTrail=spec.plan_profile==='T07'&&!spec.exit_policy?.rule;
  const existingParameters=settings.querySelector<HTMLElement>('[data-plan-tab-panel=parameters]')!;
  const cards=Array.from(settings.querySelectorAll<HTMLElement>('.draft-price-card'));
  const shell=document.createElement('div');shell.className='plan-compose-layout';
  shell.innerHTML=`<div class="plan-compose-main"><section data-plan-tab-panel="intent"><div class="composer-section-heading"><span>01</span><div><h3>先确定交易方式与预算</h3><p>已有设置会保留。你可以手动调整，也可以一次生成整套建议。</p></div></div><div class="composer-basics form-grid"></div><div class="composer-exit-settings"></div><div class="composer-entry-settings"></div><section class="composer-recommend"><div><strong>让 AI 帮你选整套方案</strong><p>一次核对全部期权腿、开仓与退出价格、数量、时段及风险限额。</p></div><button type="button" class="primary" data-recommend-plan>生成并预览 AI 方案</button><p class="composer-recommend-source">根据当前输入生成候选供比较；采用建议后可继续修改，点击保存即可用于开始交易。</p><p data-plan-recommendation-status role="status"></p></section><details class="composer-explainer"><summary>这些设置分别控制什么？</summary><dl><div><dt>价格来源</dt><dd>行情参考 A 与模型估值 B，是同一套价格的不同依据。</dd></div><div><dt>入场条件</dt><dd>决定何时允许开仓，例如限价到达或已完成 K 线突破。</dd></div><div><dt>退出方式</dt><dd>决定看组合、期权腿还是底层价格触发保护；本页只选一次。</dd></div><div><dt>最终价格</dt><dd>所有设置落实到逐腿参考价、组合净限价与实际退出条件，在右侧持续预览。</dd></div></dl><p>T01 / T02 为定价；T03–T06 为模型或条件方案；T07 为追踪保护，T08 为盈利保本，T09 为固定保护与截止退出。编号仅用于追溯，不需要逐项选择。</p></details></section><section data-plan-tab-panel="prices" hidden><div class="composer-section-heading"><span>02</span><div><h3>看清开仓、止损和止盈价格</h3><p>编辑数字，价格位置与组合汇总同步变化。价格图表示计划，不预测行情。</p></div></div><div class="composer-price-actions"></div><div class="composer-leg-prices"></div><details class="composer-valuation"><summary>价格计算依据与可选观点</summary><div class="composer-valuation-fields"></div></details><details class="composer-research"><summary>高级方案：模型研究与模板</summary><p class="section-note">只有采用模型或条件入场方案时才需要这些证据。它们用于计算候选，不是另一套必须填写的退出规则。</p><div class="composer-research-fields"></div></details></section><section data-plan-tab-panel="parameters" hidden><div class="composer-section-heading"><span>03</span><div><h3>确认交易时段与执行限制</h3><p>常规参数已有默认；来源未声明的账户限额需要你补充。保存后由服务端预检。</p></div></div><div class="composer-execution"></div></section></div><aside class="composer-preview" aria-label="当前计划可视化预览"><div class="composer-preview-heading"><span class="badge">当前编辑</span><small>尚未保存本次修改</small></div><h3 data-composer-title></h3><p data-composer-rule></p><div data-composer-net></div><div data-composer-leg-summary></div><div data-composer-conditions></div><div data-composer-missing role="status"></div><p class="composer-execution-note"></p></aside>`;
  const area=(selector:string)=>shell.querySelector<HTMLElement>(selector)!;
  const field=(name:string)=>settings.querySelector<HTMLInputElement|HTMLSelectElement>(`[name="${name}"]`)?.closest('label');
  const move=(node:Element|null|undefined,target:Element|null)=>{if(node&&target)target.append(node);};
  const rename=(node:Element|null|undefined,text:string)=>{if(node?.firstChild?.nodeType===3)node.firstChild.textContent=text;};
  const basics=area('.composer-basics');
  rename(field('groups'),'交易组数');move(field('groups'),basics);
  rename(field('risk_policy.max_loss_cash'),'本组合最大损失预算 / USD');move(field('risk_policy.max_loss_cash'),basics);
  const behavior=document.createElement('label');behavior.innerHTML=`退出方式<select data-composer-exit aria-label="退出方式">${modelProfile?`<option value="model">保留已采用方案：${esc(profileNames[originalProfile]||originalProfile)}</option>`:''}${legacyTrail?'<option value="legacyTrail">保留原利润激活追踪</option>':''}${Object.entries(names).map(([value,label])=>`<option value="${value}">${label}</option>`).join('')}</select><small data-composer-profile></small>`;basics.append(behavior);
  rename(field('spot-trigger'),'入场触发');const trigger=settings.querySelector<HTMLSelectElement>('[name=spot-trigger]');move(field('spot-trigger'),basics);
  if(trigger){trigger.options[0].text='有效行情满足净限价';trigger.options[1].text='标的低于指定价格';trigger.options[2].text='标的高于指定价格';}
  const originalExit=settings.querySelector<HTMLSelectElement>('#exit-rule')!,profile=settings.querySelector<HTMLSelectElement>('[name=exit_profile]')!;
  profile.required=false;profile.closest('label')!.hidden=true;
  if(!Array.from(profile.options).some(o=>o.value==='T08')){const option=document.createElement('option');option.value='T08';option.textContent='T08 · 盈利保本';profile.append(option);}
  const selector=behavior.querySelector<HTMLSelectElement>('select')!;
  const profit=settings.querySelector<HTMLInputElement>('[name=profit-gate-enabled]')!,profitDetails=profit.closest('details')!;
  const originalExitMode=originalExit.value,originalProfit=profit.checked;
  selector.value=modelProfile?'model':legacyTrail?'legacyTrail':profit.checked?'profit':originalExit.value;
  originalExit.closest('label')!.hidden=true;
  const exitArea=area('.composer-exit-settings');move(settings.querySelector('.valuation-exit'),exitArea);move(profitDetails,exitArea);
  const income=field('apply_premium_income');let incomeDetails:HTMLDetailsElement|undefined;
  if(income){const option=document.createElement('option');option.value='income';option.textContent='沿用来源收入策略';selector.append(option);incomeDetails=document.createElement('details');incomeDetails.className='composer-income';incomeDetails.innerHTML='<summary>来源收入策略的退出目标</summary><p class="section-note">按来源权利金比例重算组合与逐腿 SL / TP、退出截止，并使用每日复核隔夜政策。先保存设置查看服务端计算后的实际价格；每次隔夜仍须单独批准。</p>';move(income,incomeDetails);income.hidden=true;exitArea.append(incomeDetails);}
  profitDetails.querySelector('summary')!.textContent='盈利后如何保护与减仓';
  profit.closest('label')!.hidden=true;
  const breakout=settings.querySelector<HTMLInputElement>('[name=closed-breakout]')?.closest('details');
  if(breakout){breakout.querySelector('summary')!.textContent='附加入场条件：完成 K 线确认';move(breakout,area('.composer-entry-settings'));}
  move(settings.querySelector('[data-primary-entry-host]'),area('.composer-entry-settings'));
  rename(field('algorithm_selection_reason'),'交易意图 / 选择理由（可选）');move(field('algorithm_selection_reason'),area('.composer-entry-settings'));
  const entrySettings=area('.composer-entry-settings'),extra=document.createElement('details');extra.className='composer-extra-conditions';extra.innerHTML='<summary>更多入场条件与交易意图（可选）</summary>';
  [...entrySettings.children].filter(node=>!node.hasAttribute('data-primary-entry-host')).forEach(node=>extra.append(node));entrySettings.append(extra);
  entrySettings.before(area('.composer-recommend'));
  settings.querySelectorAll('[data-exit-algorithm],.valuation-heading,.valuation-exit + .notice').forEach(el=>(el as HTMLElement).hidden=true);
  const pricing= settings.querySelector('#pricing-method');rename(pricing?.closest('label'),'价格计算方法');move(pricing?.closest('label'),area('.composer-valuation-fields'));
  if(pricing instanceof HTMLSelectElement){['期权报价 + 缓冲','模型当前估值','按入场条件估值','按目标利润反推'].forEach((v,i)=>pricing.options[i].text=v);}
  move(field('adverse_buffer'),area('.composer-valuation-fields'));move(field('total_fee_bound_cash'),area('.composer-valuation-fields'));
  move(settings.querySelector('.opinion-toggle'),area('.composer-valuation-fields'));move(settings.querySelector('#opinion-fields'),area('.composer-valuation-fields'));
  move(settings.querySelector('.workspace-estimate-actions'),area('.composer-price-actions'));
  const estimate=area('.composer-price-actions').querySelector('#estimate-workspace');if(estimate)estimate.textContent='按最新行情更新全部腿价格';
  const research=area('.composer-research-fields');
  move(settings.querySelector('.advanced-model-research'),research);
  const researchDetails=research.querySelector<HTMLDetailsElement>('#research-plan');if(researchDetails)researchDetails.querySelector('summary')!.textContent='模型输入与候选方案计算';const outerResearch=research.querySelector<HTMLDetailsElement>('.advanced-model-research');if(outerResearch)outerResearch.open=true;
  move(settings.querySelector('#show-installed-templates'),research);move(settings.querySelector('#draft-template-list'),research);
  const compare=settings.querySelector('#generate-plan');if(compare){compare.textContent='手动生成并比较候选';move(compare,research);}
  // Preserve frozen model terms and identity evidence without repeating them as primary steps.
  for(const node of editor.querySelectorAll(':scope > section, :scope > .workspace-pane-body > section'))if(node.querySelector('h4'))move(node,research);
  settings.querySelectorAll('.technical-details').forEach(node=>move(node,research));
  const execution=area('.composer-execution');
  [...existingParameters.children].forEach(node=>execution.append(node));
  move(field('monitor-minutes'),execution);const monitor=settings.querySelector('#monitor-minutes');if(monitor)move(monitor.closest('label'),execution.querySelector('.v9-schedule .form-grid'));
  const remaining=Array.from(settings.querySelectorAll('.constraint-inputs'));remaining.forEach(node=>form.append(node));
  const outcomes=document.createElement('div');outcomes.className='composer-reward-risk';outcomes.innerHTML='<dl class="composer-target-return"><div><dt>TP 目标收益</dt><dd data-composer-target-value>待计算</dd></div></dl><dl class="composer-payoff-risk"></dl>';
  area('[data-composer-net]').after(outcomes);
  const expiryLoss=settings.querySelector('[data-expiry-loss]')?.parentElement;
  if(expiryLoss){expiryLoss.querySelector('dt')!.textContent='理论最大损失';outcomes.querySelector('.composer-payoff-risk')!.append(expiryLoss);}
  const sources=cards.map(card=>card.querySelector<HTMLSelectElement>('[name=price-source]')!);
  const sourceTags=document.createElement('div');sourceTags.className='composer-source-tags';sourceTags.setAttribute('role','group');sourceTags.setAttribute('aria-label','全部期权腿的价格依据');
  for(const [value,title] of [['A','行情参考 A'],['B','模型估值 B'],['MANUAL','人工设定']]){const button=document.createElement('button');button.type='button';button.textContent=title;button.dataset.source=value;button.addEventListener('click',()=>{for(const source of sources){source.value=value;source.dispatchEvent(new Event('change',{bubbles:true}));source.dispatchEvent(new Event('input',{bubbles:true}));}},{signal});sourceTags.append(button);}
  estimate?.after(sourceTags);
  // Retain actual per-leg fields and source selectors, with one price map per leg.
  for(const card of cards){
    const inputs=card.querySelector('.priceinputs')!,source=card.querySelector<HTMLSelectElement>('[name=price-source]')!;
    const sourceLabel=document.createElement('label');sourceLabel.append('价格依据',source);source.hidden=false;
    Array.from(source.options).forEach(option=>option.text=option.value==='A'?'行情参考 A':option.value==='B'?'模型估值 B':'人工设定');inputs.append(sourceLabel);sourceLabel.hidden=true;
    const visual=document.createElement('div');visual.className='composer-price-visual';card.querySelector('header')!.after(visual);
    const details=document.createElement('details');details.className='composer-price-evidence';details.innerHTML='<summary>查看报价与模型参考</summary>';
    card.querySelectorAll('.draft-quote-grid:not(.priceinputs),.draft-quote-source,.recommend-row').forEach(node=>details.append(node));
    card.append(details);area('.composer-leg-prices').append(card);
  }
  // Keep the original form as the owner of moved controls; dormant technical fields remain available.
  const preserved=document.createElement('div');preserved.hidden=true;preserved.dataset.composerPreserved='';
  while(body.firstChild)preserved.append(body.firstChild);
  body.append(shell,preserved);
  const tabs=settings.querySelector<HTMLElement>('.plan-dialog-tabs')!;
  tabs.hidden=true;
  // One page: prices first, secondary parameters in an explicit disclosure.
  const main=area('.plan-compose-main'),prices=area('[data-plan-tab-panel=prices]'),intent=area('[data-plan-tab-panel=intent]'),parameters=area('[data-plan-tab-panel=parameters]');
  main.prepend(prices);prices.querySelector('.composer-section-heading')!.after(area('.composer-recommend'));prices.hidden=false;intent.hidden=false;parameters.hidden=false;
  const advanced=document.createElement('details');advanced.className='composer-advanced';advanced.innerHTML='<summary>高级设置：预算、算法、时段与风险限额</summary><p class="section-note">默认值可修改。组合限额是本计划允许占用的上限，不是预计损失或实际冻结资金；账户总限额仍由服务端独立检查。</p>';
  main.append(advanced);advanced.append(intent,parameters);
  const footer=settings.querySelector('footer')!;footer.querySelector('[data-plan-save-status]')!.textContent='核对开仓 / SL / TP 后保存，即可开始交易；交易中也可修改设置。';
  const saveButton=footer.querySelector('[data-save-review]');if(saveButton)saveButton.textContent='保存设置';
  settings.addEventListener('invalid',event=>{let node=(event.target as HTMLElement).parentElement;while(node&&node!==settings){if(node instanceof HTMLDetailsElement)node.open=true;node=node.parentElement;}},{signal,capture:true});
  const notice=area('[data-plan-recommendation-status]');
  area('[data-recommend-plan]').addEventListener('click',()=>workspace.dispatchEvent(new CustomEvent('workspace-recommend-plan')),{signal});
  workspace.addEventListener('workspace-recommendation-progress',event=>{notice.textContent=(event as CustomEvent).detail.message;},{signal});
  const controls=(name:string)=>workspace.querySelector<HTMLInputElement>(`[name="${name}"]`);
  const current=(name:string)=>controls(name)?.value??'';
  function updateExit(manual=false){
    const mode=selector.value;
    if(mode==='model'){profile.value='';profit.checked=originalProfit;originalExit.value=originalExitMode;}else if(mode==='legacyTrail'){profile.value='T07';profit.checked=false;originalExit.value='trailNet';}else{
      const nextProfile=mode==='profit'?'T08':mode.startsWith('trail')?'T07':'T09';
      profile.value=nextProfile;profit.checked=mode==='profit';originalExit.value=['profit','income'].includes(mode)?'net':mode;
    }
    const incomeInput=income?.querySelector<HTMLInputElement>('input');if(incomeInput)incomeInput.checked=mode==='income';
    if(incomeDetails){incomeDetails.hidden=mode!=='income';incomeDetails.open=mode==='income';}
    if(manual){originalExit.dispatchEvent(new Event('change',{bubbles:true}));profile.dispatchEvent(new Event('input',{bubbles:true}));}
    profitDetails.hidden=!profit.checked;profitDetails.open=profit.checked;
    const trailing=workspace.querySelector<HTMLElement>('#trailing-fields')!,underlying=workspace.querySelector<HTMLElement>('#underlying-trailing')!;
    trailing.hidden=!originalExit.value.startsWith('trail');underlying.hidden=originalExit.value!=='trailSpot';
    const keepTp=workspace.querySelector<HTMLInputElement>('[name=keep-tp]');if(keepTp)keepTp.closest('label')!.hidden=mode==='legacyTrail';
    behavior.querySelector('small')!.textContent=mode==='model'?`沿用 ${originalProfile} 的已采用条款`:`${profile.value} · ${manual?'当前编辑，保存后应用':'当前设置'}`;
    paint();
  }
  function priceMap(card:HTMLElement){
    const read=(name:string)=>card.querySelector<HTMLInputElement>(`[name="leg-${name}"]`)!.value;
    const values=[read('stop'),read('entry'),read('take_profit')],ratio=Number(card.dataset.ratio);
    const valid=values.every(v=>v!==''&&Number.isFinite(Number(v))&&Number(v)>0);
    const host=card.querySelector<HTMLElement>('.composer-price-visual')!;
    if(selector.value==='income'){host.innerHTML='<div class="composer-price-empty">来源收入策略将在保存后重算 SL / TP；下方显示当前参考输入。</div>';return;}
    if(!valid){host.innerHTML='<div class="composer-price-empty">等待真实报价计算价格 · 也可以在下方手动填写</div>';return;}
    const nums=values.map(Number),min=Math.min(...nums),max=Math.max(...nums),range=Math.max(max-min,.01);
    const x=(n:number)=>54+(n-min)/range*380;
    const labels=['SL 止损','开仓','TP 止盈'],colors=['#c56877','#4568df','#148c7d'];
    host.innerHTML=`<svg viewBox="0 0 490 86" role="group" aria-label="${esc(values.map((v,i)=>labels[i]+' '+v).join('，'))}"><line x1="30" x2="460" y1="42" y2="42" stroke="#dbe3ee" stroke-width="3"/>${nums.map((v,i)=>`<g data-price-handle="${i}" tabindex="0" role="slider" aria-label="${labels[i]}" aria-valuenow="${v}"><line x1="${x(v)}" x2="${x(v)}" y1="33" y2="51" stroke="${colors[i]}" stroke-width="2"/><circle cx="${x(v)}" cy="42" r="5" fill="${colors[i]}"/><text x="${x(v)}" y="19" text-anchor="middle" fill="${colors[i]}" font-size="11">${labels[i]}</text><text x="${x(v)}" y="72" text-anchor="middle" fill="#273b53" font-size="13" font-weight="600">${esc(money(v))}</text></g>`).join('')}</svg><small>${ratio>0?'买入腿：上涨有利':'卖出腿：下跌有利'} · ${selector.value==='any'||selector.value==='trailLeg'?'该腿达到退出条件时整组退出':'逐腿价格为组合分配参考'}</small>`;
  }
  function paint(){
    const mode=selector.value;
    area('[data-composer-title]').textContent='';

    area('[data-composer-rule]').textContent='';
    area('[data-composer-net]').innerHTML=`<h4>组合净价 · USD / 每组</h4><div class="composer-net-prices">${[['开仓限价','order_policy.entry_signed_limit','entry'],['SL 风险底线','exit_policy.initial_stop_value','stop'],['TP 目标','exit_policy.take_profit_value','profit']].map(([label,name,cls])=>`<div class="${cls}"><span>${label}</span><strong>${name==='exit_policy.take_profit_value'&&mode.startsWith('trail')&&!controls('keep-tp')?.checked?'未启用':mode==='income'&&name!=='order_policy.entry_signed_limit'?'保存后计算':money(current(name))}</strong></div>`).join('')}</div>`;
    const multipliers=(spec.legs||[]).map((leg:Row)=>Number(leg.contract?.multiplier)),multiplier=multipliers.length&&multipliers.every((n:number)=>n>0&&n===multipliers[0])?multipliers[0]:NaN;
    const entry=Number(current('order_policy.entry_signed_limit')),target=Number(current('exit_policy.take_profit_value')),groups=Number(current('groups')),fees=Number(current('total_fee_bound_cash')||0);
    const gain=current('order_policy.entry_signed_limit')!==''&&current('exit_policy.take_profit_value')!==''&&Number.isFinite(entry+target+groups+fees+multiplier)&&mode!=='income'&&!(mode.startsWith('trail')&&!controls('keep-tp')?.checked)?(target-entry)*multiplier*groups-fees:null;
    area('[data-composer-target-value]').textContent=gain===null?'待计算':money(gain)+' USD';
    const legs=spec.legs||[];
    area('[data-composer-leg-summary]').innerHTML=`<h4>逐腿价格参考</h4><table><thead><tr><th>期权腿</th><th>开仓</th><th>SL</th><th>TP</th></tr></thead><tbody>${cards.map((card,i)=>`<tr><td>${Number(card.dataset.ratio)>0?'买':'卖'} L${i+1}<small>${esc(optionLabel(legs[i]?.contract||{}))}</small></td>${['entry','stop','take_profit'].map(k=>`<td>${mode==='income'&&k!=='entry'?'待重算':money(card.querySelector<HTMLInputElement>(`[name="leg-${k}"]`)!.value)}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
    area('[data-composer-conditions]').innerHTML=`<dl><div><dt>交易数量</dt><dd>${esc(current('groups'))} 组</dd></div><div><dt>最大损失预算</dt><dd>${money(current('risk_policy.max_loss_cash'))} USD</dd></div><div><dt>开仓窗口 · 纽约</dt><dd>${esc(current('schedule.entry_start'))}–${esc(current('schedule.entry_end'))}</dd></div><div><dt>退出截止 · 纽约</dt><dd>${mode==='income'?'保存后计算':esc(current('exit_policy.due_at').replace('T',' ')||'待设置')}</dd></div></dl>`;
    const missing=Array.from(settings.querySelectorAll<HTMLInputElement|HTMLSelectElement>('[form=preferences][required]')).filter(c=>!c.disabled&&!c.value);
    area('[data-composer-missing]').textContent=missing.length?`还有 ${missing.length} 项待补齐：${Array.from(new Set(missing.map(c=>c.labels?.[0]?.textContent?.trim()||c.getAttribute('aria-label')||({leg_entry:'计划入场', 'leg-entry':'计划入场','leg-stop':'初始止损参考','leg-take_profit':'止盈参考','order_policy.entry_signed_limit':'参考组合净价','exit_policy.initial_stop_value':'组合止损','exit_policy.take_profit_value':'组合止盈'} as Record<string,string>)[c.name]||'待填写参数'))).slice(0,4).join('、')}${missing.length>4?'…':''}`:'';
    const review=footer.querySelector<HTMLElement>('[data-save-review]');if(review)review.hidden=true;
    sourceTags.querySelectorAll<HTMLElement>('button').forEach(button=>button.setAttribute('aria-pressed',String(sources.length>0&&sources.every(source=>source.value===button.dataset.source))));
    cards.forEach(priceMap);
  }
  let drag:{card:HTMLElement;index:number;left:number;width:number;min:number;range:number;id:number}|null=null;
  workspace.addEventListener('pointerdown',event=>{const handle=(event.target as Element).closest<SVGElement>('[data-price-handle]'),card=handle?.closest<HTMLElement>('[data-leg]'),svg=handle?.closest('svg');if(!handle||!card||!svg||event.button!==0)return;const nums=['stop','entry','take_profit'].map(k=>Number(card.querySelector<HTMLInputElement>(`[name="leg-${k}"]`)!.value)),rect=svg.getBoundingClientRect();if(!rect.width)return;drag={card,index:Number(handle.dataset.priceHandle),left:rect.left,width:rect.width,min:Math.min(...nums),range:Math.max(Math.max(...nums)-Math.min(...nums),.01),id:event.pointerId};event.preventDefault();},{signal});
  document.addEventListener('pointermove',event=>{if(!drag||drag.id!==event.pointerId)return;const pixel=(event.clientX-drag.left)/drag.width*490,value=Math.max(.01,drag.min+(pixel-54)/380*drag.range),input=drag.card.querySelector<HTMLInputElement>(`[name="leg-${['stop','entry','take_profit'][drag.index]}"]`)!;const source=drag.card.querySelector<HTMLSelectElement>('[name=price-source]')!;source.value='MANUAL';source.dispatchEvent(new Event('change',{bubbles:true}));input.value=value.toFixed(2);input.dispatchEvent(new Event('input',{bubbles:true}));},{signal});
  document.addEventListener('pointerup',()=>{drag=null;},{signal});document.addEventListener('pointercancel',()=>{drag=null;},{signal});
  workspace.addEventListener('keydown',event=>{const handle=(event.target as Element).closest<SVGElement>('[data-price-handle]');if(!handle||!['ArrowLeft','ArrowRight'].includes(event.key))return;event.preventDefault();const card=handle.closest<HTMLElement>('[data-leg]')!,input=card.querySelector<HTMLInputElement>(`[name="leg-${['stop','entry','take_profit'][Number(handle.dataset.priceHandle)]}"]`)!;input.value=Math.max(.01,Number(input.value)+(event.key==='ArrowRight'?.01:-.01)).toFixed(2);const source=card.querySelector<HTMLSelectElement>('[name=price-source]')!;source.value='MANUAL';source.dispatchEvent(new Event('change',{bubbles:true}));input.dispatchEvent(new Event('input',{bubbles:true}));},{signal});
  selector.addEventListener('change',()=>updateExit(true),{signal});
  for(const event of ['input','change','workspace-reference-changed','workspace-plan-values-updated'])workspace.addEventListener(event,()=>paint(),{signal});
  for(const control of workspace.querySelectorAll<HTMLInputElement>('[data-plan-default-source]'))control.title=control.dataset.planDefaultSource!;
  const budget=controls('risk_policy.max_loss_cash');if(budget&&!budget.value){budget.placeholder='输入本组合可承受的损失';const hint=document.createElement('small');hint.dataset.accountBudgetHint='';hint.textContent='正在读取账户已配置的风险预算；读取失败时可手动填写。';budget.closest('label')?.append(hint);}
  // Defaults are local suggestions; never submit, confirm or start on open.
  const explanations:Record<string,string>={
    max_loss_cash:'本组合最多允许损失多少现金；不会直接冻结这笔金额。',
    max_bp_claim:'本组合最多允许占用多少券商购买力；不是开仓权利金。',
    assignment_cash_bound:'到期或提前指派时，允许承担的交割资金需求上限。',
    max_abs_net_delta_shares:'组合对标的涨跌的敏感度上限，以等效股票股数计。',
    max_abs_gamma_shares_per_dollar:'标的每变动 1 USD，等效 Delta 股数最多允许变化多少。',
    max_abs_vega_cash_per_vol_point:'隐含波动率变动 1 个百分点时，组合价值最多允许变化多少 USD。',
    max_contracts:'本组合全部期权腿可交易的合约总张数。',
    account_snapshot_max_age_ms:'资金与持仓数据允许的最长延迟，单位毫秒。'};
  for(const [key,text] of Object.entries(explanations)){const label=controls('risk_policy.'+key)?.closest('label');if(label){const hint=document.createElement('small');hint.textContent=text+(controls('risk_policy.'+key)?.dataset.planDefaultSource?' 推荐依据：'+controls('risk_policy.'+key)!.dataset.planDefaultSource:'');label.append(hint);}}
  let limitsRequested=false;
  const loadMissingAccountDefaults=()=>{
    if(limitsRequested||signal.aborted||!settings.open)return;
    const needed=['risk_policy.max_loss_cash','risk_policy.max_bp_claim','risk_policy.assignment_cash_bound'].some(name=>{const field=controls(name);return !!field&&(!field.value||field.dataset.planDefaultEstimate==='true'&&field.value===field.dataset.planDefaultValue&&String(field.dataset.planDefaultSource).startsWith('起始建议'));});
    if(!needed)return;limitsRequested=true;
    void request<Row>('/accounts/current/limits',signal).then(limits=>{if(signal.aborted||!settings.isConnected)return;const result=applyAccountPlanDefaults(workspace,item,limits);const hint=settings.querySelector<HTMLElement>('[data-account-budget-hint]');if(hint)hint.textContent=budget?.value?(budget.dataset.planDefaultSource||'沿用当前输入，可修改'):'未取得可用的账户预算，请手动填写本组合预算。';if(result.applied.length)workspace.dispatchEvent(new Event('workspace-plan-values-updated',{bubbles:true}));}).catch(()=>{if(!signal.aborted){const hint=budget?.closest('label')?.querySelector('small');if(hint)hint.textContent='账户预算暂时读取失败；已保留输入，可手动填写本组合预算。';}});
  };
  const defaultsObserver=new MutationObserver(loadMissingAccountDefaults);defaultsObserver.observe(settings,{attributes:true,attributeFilter:['open']});
  signal.addEventListener('abort',()=>defaultsObserver.disconnect(),{once:true});
  queueMicrotask(loadMissingAccountDefaults);
  const submit=footer.querySelector<HTMLButtonElement>('[type=submit]');if(submit){submit.className='primary';submit.textContent='保存设置';}
  updateExit();
  const recalculateSuggestions=()=>{
    const count=Number(current('groups')||1),legs=spec.legs||[],contracts=legs.reduce((sum:number,leg:Row)=>sum+Math.abs(Number(leg.ratio)),0)*count,exposure=legs.reduce((sum:number,leg:Row)=>sum+Math.abs(Number(leg.ratio))*Number(leg.contract.multiplier),0)*count;
    for(const [name,value] of [['risk_policy.max_contracts',contracts],['risk_policy.max_abs_net_delta_shares',exposure],['risk_policy.max_abs_gamma_shares_per_dollar',exposure],['risk_policy.max_abs_vega_cash_per_vol_point',Number(current('risk_policy.max_loss_cash'))]] as const){const input=controls(name);if(input&&input.dataset.planDefaultValue===input.value&&Number.isFinite(value)&&value>0){input.value=String(value);input.dataset.planDefaultValue=input.value;}}
    paint();
  };
  controls('groups')?.addEventListener('input',recalculateSuggestions,{signal});controls('risk_policy.max_loss_cash')?.addEventListener('input',recalculateSuggestions,{signal});
  // Route mounting only paints. The editor initializes prices once on open.
  queueMicrotask(()=>{if(!signal.aborted)paint();});
}

