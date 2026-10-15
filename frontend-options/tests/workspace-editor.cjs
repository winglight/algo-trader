const assert=require('node:assert/strict');
const {JSDOM}=require(require.resolve('jsdom',{paths:[process.env.ATI_NODE_MODULES||'/app/node_modules',require('node:path').resolve(__dirname,'../../frontend/node_modules')]}));
const esbuild=require(require.resolve('esbuild',{paths:[process.env.ATI_NODE_MODULES||'/app/node_modules',require('node:path').resolve(__dirname,'../node_modules')]}));
(async()=>{
 const dom=new JSDOM('<div id="detail" data-object="basket-test"></div>',{url:'http://localhost/options/baskets/basket-test'});
 for(const k of ['window','document','localStorage','sessionStorage','FormData','Event','HTMLElement','HTMLInputElement','HTMLSelectElement','HTMLFormElement','HTMLDialogElement','AbortController'])global[k]=dom.window[k];
 global.crypto=require('node:crypto').webcrypto;
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false};
 localStorage.setItem('algoTrader.accessToken','fixture');
 await esbuild.build({entryPoints:[require('node:path').resolve(__dirname,'../src/plan-actions.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-workspace-editor.cjs'});
 const {planActions,bindPlanActions}=require('/tmp/options-workspace-editor.cjs');
 const legs=[{leg_id:'L1',ratio:1,contract:{underlying:'SPY',strike:'600',right:'C',expiry:'2026-10-16',multiplier:100}},{leg_id:'L2',ratio:-1,contract:{underlying:'SPY',strike:'605',right:'C',expiry:'2026-10-16',multiplier:100}}];
 const policy={mode:'MANUAL_START',trigger:'IMMEDIATE_WHEN_ELIGIBLE',trade_date:'2026-10-14',valid_from:'2026-10-14T13:30:00Z',entry_deadline:'2026-10-16T14:30:00Z',daily_round_limit:1,total_round_limit:3,max_quote_age_ms:3000,max_leg_skew_ms:1000,schedule:{valid_from:'2026-10-14',valid_to:'2026-10-16',entry_start:'09:30',entry_end:'10:30',monitor_minutes:45}};
 const ref=[{leg_id:'L1',entry:'3',stop:'2',take_profit:'4'},{leg_id:'L2',entry:'1.5',stop:'2.5',take_profit:'1'}];
 const spec={legs,groups:1,entry_policy:policy,order_policy:{entry_signed_limit:'1.5',max_adverse_slippage:'0.1',max_attempts:3,cancel_timeout_ms:10000},risk_policy:{max_loss_cash:'2500',max_bp_claim:'5000',assignment_cash_bound:'100000',max_abs_net_delta_shares:'1000',max_abs_gamma_shares_per_dollar:'1000',max_abs_vega_cash_per_vol_point:'1000',max_contracts:10,account_snapshot_max_age_ms:3000},exit_policy:{initial_stop_value:'-0.5',take_profit_value:'3',trailing_enabled:false,trailing_distance:null,due_at:'2026-10-16T19:45:00Z',overnight:'DENY',max_exit_slippage:'0.1',rule:{mode:'net',leg_prices:ref,keep_take_profit:true,underlying_stop:null,underlying_direction:null}}};
 const layers=ref.map((r,i)=>({leg_id:r.leg_id,a:{bid:i?'1.4':'2.9',ask:i?'1.5':'3'},a_price:r.entry,b:{model_price:i?'1.6':'3.2'},reference:r}));
 const item={basket_id:'basket-test',resource_version:2,status:'DRAFT',execution_target:{broker:'IBKR',environment:'PAPER',account_id:'fixture'},origin:{selection:{legs,structure:'CALL_DEBIT_VERTICAL'}},draft:{spec,adverse_buffer:'0.03',total_fee_bound_cash:'4',price_inputs:ref.map(r=>({leg_id:r.leg_id,selected_source:'A',manual_price:null,override_reason:null})),price_layers:layers.map(l=>({...l,b:{model_price:null}}))},plan:null};
 const escape=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
 const panel=document.querySelector('#detail');panel.innerHTML=planActions(item,escape);
 const calls=[];global.fetch=async(url,options)=>{const body=options.body?JSON.parse(options.body):null;calls.push({url,body,key:options.headers['Idempotency-Key']});return new Response(JSON.stringify(url.endsWith('/workspace/estimate')?{estimate_id:'e',estimate_hash:'a'.repeat(64),estimated_at:'2026-10-14T13:31:00Z',price_layers:layers}:{}),{headers:{'Content-Type':'application/json'}})};
 let errors=[],refreshes=0;bindPlanActions(item,new AbortController().signal,escape,async()=>{refreshes++},e=>errors.push(String(e)),()=>{},()=>{});
 const input=n=>panel.querySelector(`[name="${n}"]`);
 assert.equal(panel.querySelector('#exit-rule').options.length,5);
 assert.equal([...panel.querySelector('#exit-rule').options].some(x=>x.disabled),false);
 assert.equal(panel.querySelector('#pricing-method').options.length,4);
 assert.equal(panel.querySelector('#opinion-fields').hidden,true);
 assert.equal(input('schedule.valid_to').value,'2026-10-16');
 assert.equal(input('exit_policy.due_at').value,'2026-10-16T15:45','All date-time editing uses New York, independent of browser time zone');
 for(const name of ['adverse_buffer','total_fee_bound_cash','risk_policy.max_loss_cash']){
  const before=input(name).value;input(name).value='';panel.querySelector('#estimate-workspace').click();
  for(let i=0;i<500 && panel.querySelector('#estimate-workspace').disabled;i++)await new Promise(r=>setTimeout(r,10));
  assert.equal(calls.length,0,'Incomplete financial parameters must not submit an estimate');
  assert.match(panel.querySelector('#workspace-estimate-status').textContent,/请先填写有效的/);input(name).value=before;
 }
 // First B selection must request model inputs even with opinion off and quote pricing.
 panel.querySelector('[data-pick-price="B"]').click();
 for(let i=0;i<500 && (!calls.length || panel.querySelector('#estimate-workspace').disabled);i++)await new Promise(r=>setTimeout(r,10));
 assert.equal(calls[0].body.include_model,true);
 assert.equal(panel.querySelector('[data-leg="L1"] [name="leg-entry"]').value,'3.2');
 for(const [n,v] of [['scenario.entry_spot','600'],['scenario.stop_spot','597'],['scenario.target_spot','604']])input(n).value=v;
 const pricing=panel.querySelector('#pricing-method');pricing.value='target';pricing.dispatchEvent(new Event('change'));
 assert.equal(panel.querySelector('#enable-opinion').checked,true);
 assert.ok(panel.querySelectorAll('[data-scenario-drag]').length===3);
 const target=panel.querySelector('#opinion-clock').dataset.targetAt;
 input('scenario.iv_shift_points').value='2';input('scenario.iv_shift_points').dispatchEvent(new Event('input',{bubbles:true}));
 assert.equal(panel.querySelector('#opinion-clock').dataset.targetAt,target,'Editing IV cannot roll the fixed target');
 for(const mode of ['any','trailNet','trailLeg','trailSpot']){const el=panel.querySelector('#exit-rule');el.value=mode;el.dispatchEvent(new Event('change'));assert.equal(panel.querySelector('#trailing-fields').hidden,!mode.startsWith('trail'));}
 input('underlying-direction').value='UP';input('underlying-stop').value='597';
 // Updating and selecting B is a local reference action; it must not submit an order or grant.
 panel.querySelector('#estimate-workspace').click();for(let i=0;i<500 && (!calls.length || panel.querySelector('#estimate-workspace').disabled);i++)await new Promise(r=>setTimeout(r,10));assert.equal(panel.querySelector('#estimate-workspace').disabled,false,errors.join('; '));
 const priorEstimate=calls.at(-1);panel.querySelector('#estimate-workspace').click();
 for(let i=0;i<500 && panel.querySelector('#estimate-workspace').disabled;i++)await new Promise(r=>setTimeout(r,10));
 assert.deepEqual(calls.at(-1).body,priorEstimate.body);assert.notEqual(calls.at(-1).key,priorEstimate.key,'An explicit refresh with unchanged inputs must calculate a new snapshot');
 panel.querySelector('[data-pick-price="B"]').click();
 assert.equal(panel.querySelector('[data-leg="L1"] [name="price-source"]').value,'B');
 assert.equal(panel.querySelector('[data-leg="L1"] [name="leg-entry"]').value,'3.2');
 assert.equal(panel.querySelector('#generate-plan').disabled,true,'New estimates must be saved before comparing or confirming');
 const manual=panel.querySelector('[data-leg="L2"] [name="leg-entry"]');manual.value='1.7';manual.dispatchEvent(new Event('input',{bubbles:true}));
 panel.querySelector('[data-leg="L2"] [name="override-reason"]').value='Manual price verified';
 panel.querySelector('#preferences').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
 for(let i=0;i<20&&!calls.some(x=>x.url.endsWith('/preferences'));i++)await new Promise(r=>setImmediate(r));
 assert.deepEqual(errors,[]);
 const saved=calls.find(x=>x.url.endsWith('/preferences')).body;
 assert.equal(saved.entry_policy.schedule.valid_to,'2026-10-16');assert.equal(saved.entry_policy.valid_from,'2026-10-14T13:30:00.000Z');
 assert.equal(saved.exit_policy.rule.mode,'trailSpot');assert.equal(saved.exit_policy.rule.underlying_direction,'UP');assert.equal(saved.exit_policy.trailing_activation_profit,'0');
 assert.equal(saved.valuation_scenario.target_at,target);assert.equal(saved.valuation_scenario.algorithm,'target');
 assert.equal(saved.price_inputs[0].selected_source,'B');assert.equal(saved.price_inputs[1].manual_price,'1.7');assert.equal(saved.workspace_estimate_id,'e');
 assert.ok(!calls.some(x=>/\/start|\/grants|\/confirm|\/orders/.test(x.url)));
 for(let i=0;i<500 && panel.querySelector('#estimate-workspace').disabled;i++)await new Promise(r=>setTimeout(r,10));
 global.fetch=async()=>new Response(JSON.stringify({detail:{code:'MODEL_SOURCE_UNCONFIGURED',message:'Missing server reference'}}),{status:409,headers:{'Content-Type':'application/json'}});
 panel.querySelector('#estimate-workspace').click();
 for(let i=0;i<500 && panel.querySelector('#estimate-workspace').disabled;i++)await new Promise(r=>setTimeout(r,10));
 assert.match(panel.querySelector('#workspace-estimate-status').textContent,/模型参考来源未配置/);
 assert.equal(panel.querySelector('[data-leg="L1"] [name="leg-entry"]').value,'3.2','A failed refresh preserves adopted prices');
 global.fetch=async()=>new Response(JSON.stringify({error:{code:'OPTION_CATALOG_BUSY',message:'Native read still in progress'}}),{status:503,headers:{'Content-Type':'application/json'}});
 panel.querySelector('#estimate-workspace').click();
 for(let i=0;i<500 && panel.querySelector('#estimate-workspace').disabled;i++)await new Promise(r=>setTimeout(r,10));
 assert.match(panel.querySelector('#workspace-estimate-status').textContent,/本地券商正在读取账户或行情/);
 for(const [code,message] of [['MODEL_INPUT_STALE',/模型计算期间报价已过期/],['QUOTE_MISSING',/期权合约报价不完整/]]){
  global.fetch=async()=>new Response(JSON.stringify({error:{code,message:code}}),{status:409,headers:{'Content-Type':'application/json'}});
  panel.querySelector('#estimate-workspace').click();
  for(let i=0;i<500 && panel.querySelector('#estimate-workspace').disabled;i++)await new Promise(r=>setTimeout(r,10));
  assert.match(panel.querySelector('#workspace-estimate-status').textContent,message);
  assert.equal(panel.querySelector('[data-leg="L1"] [name="leg-entry"]').value,'3.2');
 }
 dom.window.close();console.log('PASS: five exits, four pricing methods, NY multi-day dates, fixed target, A/B/manual, exact saved payload, no trading side effects.');
})().catch(e=>{console.error(e);process.exitCode=1});
