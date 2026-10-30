const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
const output=path.join(os.tmpdir(),'ati-experience-save-'+process.pid+'.cjs');
(async()=>{
 const dom=new JSDOM('<div id="detail"></div>',{url:'http://localhost/options/baskets/basket',pretendToBeVisual:true});
 for(const name of ['window','document','localStorage','sessionStorage','HTMLElement','HTMLSelectElement','HTMLInputElement','HTMLDetailsElement','HTMLDialogElement','MutationObserver','AbortController','CustomEvent','Event','FormData'])global[name]=dom.window[name];
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false};
 const api=`export const calls=[];export const sessionSubject=()=> 'test-owner';export class ApiError extends Error{};export class StreamTransportError extends Error{};export const watchStream=async()=>{};export const downloadCsv=()=>{};export const downloadDiagnostics=()=>{};export async function request(path,signal,body){calls.push({path,body});if(path.startsWith('/baskets?'))return {items:[]};return {resource_version:2};}`;
 await esbuild.build({stdin:{contents:`export {planActions,bindPlanActions} from './plan-actions';export {prepareWorkspaceExperience} from './workspace-experience';export {calls} from './api';`,resolveDir:path.resolve(__dirname,'../src'),loader:'ts'},bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile:output,plugins:[{name:'api-stub',setup(b){b.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'stub'}));b.onLoad({filter:/.*/,namespace:'stub'},()=>({contents:api}));}}]});
 const {planActions,bindPlanActions,prepareWorkspaceExperience,calls}=require(output);
 const legs=[{leg_id:'L1',ratio:1,contract:{contract_id:'CALL-600',underlying:'SPY',right:'C',strike:'600',expiry:'2026-12-18',multiplier:100}},{leg_id:'L2',ratio:-1,contract:{contract_id:'CALL-605',underlying:'SPY',right:'C',strike:'605',expiry:'2026-12-18',multiplier:100}}];
 const spec={plan_id:'plan',plan_version:1,groups:1,plan_profile:'T09',legs,template_pins:[],entry_policy:{mode:'MANUAL_START',trade_date:'2026-10-23',valid_from:'2026-10-23T13:30:00Z',entry_deadline:'2026-10-23T19:30:00Z',daily_round_limit:1,total_round_limit:3,max_quote_age_ms:3000,max_leg_skew_ms:1000},order_policy:{entry_signed_limit:'1.5',max_adverse_slippage:'.1',max_attempts:3,cancel_timeout_ms:10000},risk_policy:{max_loss_cash:'500',max_bp_claim:'1000',assignment_cash_bound:'10000',max_abs_net_delta_shares:'100',max_abs_gamma_shares_per_dollar:'100',max_abs_vega_cash_per_vol_point:'100',max_contracts:10,account_snapshot_max_age_ms:3000},exit_policy:{initial_stop_value:'.5',take_profit_value:'3',due_at:'2026-10-23T19:45:00Z',overnight:'DENY',max_exit_slippage:'.1',rule:{mode:'net',leg_prices:[{leg_id:'L1',entry:'3',stop:'2',take_profit:'4'},{leg_id:'L2',entry:'1.5',stop:'1.5',take_profit:'1'}]}}};
 const item={basket_id:'basket',resource_version:2,status:'DRAFT',execution_target:{broker:'ALPACA',environment:'PAPER'},origin:{selection:{legs,underlying:'SPY',structure:'CALL_DEBIT_VERTICAL'}},draft:{spec,adverse_buffer:'.01',total_fee_bound_cash:'0',price_inputs:legs.map(l=>({leg_id:l.leg_id,selected_source:'A'}))}};
 const esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
 const panel=document.querySelector('#detail');panel.dataset.object='basket';
 const controlSignature=()=>[...panel.querySelectorAll('input,select,textarea')].filter(el=>el.name).map(el=>[el.name,el.value,el.getAttribute('form')]).sort((a,b)=>JSON.stringify(a).localeCompare(JSON.stringify(b)));
 const settle=async()=>{for(let i=0;i<8;i++)await new Promise(resolve=>setImmediate(resolve));};
 async function save(model,modern){
   panel.innerHTML=planActions(model,esc);const controller=new AbortController();
   if(modern)prepareWorkspaceExperience(panel,model,controller.signal,esc);if(model.status==='RUNNING')assert.ok(panel.querySelector('#stop-plan'),'Stop new entries survives a next-version draft');
   let errors=[],refreshes=0;bindPlanActions(model,controller.signal,esc,async()=>{refreshes++},e=>errors.push(String(e)),()=>{},()=>{});
   const input=name=>panel.querySelector(`[name="${name}"]`);
   input('groups').value='2';input('risk_policy.max_loss_cash').value='750';input('schedule.valid_to').value='2026-10-26';panel.querySelector('#monitor-minutes').value='90';
   input('leg-entry').value='4.10';input('leg-entry').dispatchEvent(new Event('input',{bubbles:true}));input('override-reason').value='人工核对单腿报价';
   panel.querySelector('#exit-rule').value='trailSpot';panel.querySelector('#exit-rule').dispatchEvent(new Event('change'));input('underlying-direction').value='UP';input('underlying-stop').value='575';input('exit_policy.trailing_distance').value='0.75';input('keep-tp').checked=true;
   input('closed-breakout').checked=true;input('breakout-direction').value='AT_OR_ABOVE';input('breakout-level').value='605';input('breakout-timeframe').value='1Min';input('breakout-count').value='2';
   const before=calls.length;panel.querySelector('#preferences').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await settle();
   assert.deepEqual(errors,[]);const request=calls.slice(before).find(call=>call.path.endsWith('/plans/save'));assert.ok(request,'Save sends the existing preferences command');assert.equal(refreshes,1);
   assert.equal(request.body.groups,2);assert.equal(request.body.risk_policy.max_loss_cash,'750');assert.equal(request.body.entry_policy.schedule.valid_to,'2026-10-26');assert.equal(request.body.entry_policy.schedule.monitor_minutes,90);assert.equal(request.body.exit_policy.rule.mode,'trailSpot');assert.equal(request.body.exit_policy.rule.underlying_stop,'575');assert.equal(request.body.exit_policy.trailing_distance,'0.75');assert.equal(request.body.price_inputs[0].selected_source,'MANUAL');assert.equal(request.body.price_inputs[0].manual_price,'4.10');assert.equal(request.body.price_inputs[0].override_reason,'人工核对单腿报价');assert.equal(request.body.entry_policy.closed_bar_trigger.confirmation_bars,2);
   controller.abort();localStorage.clear();return request.body;
 }
 for(const mode of ['draft','confirmed','active-next']){
   const model=mode==='draft'?item:{...item,status:mode==='confirmed'?'READY':'RUNNING',plan:{plan_id:'plan',version:1,spec},plan_reference_snapshot:mode==='confirmed'?{saved_preferences:{...item.draft,workspace_estimate_id:'retained-estimate',workspace_estimate_hash:'a'.repeat(64)}}:undefined,draft:mode==='confirmed'?null:{...item.draft,spec:{...spec,plan_version:2}}};
   const legacy=await save(model,false),modern=await save(model,true);
   // These formerly empty required inputs now have explicit editable defaults.
   const expected={...legacy,adverse_buffer:legacy.adverse_buffer||'0',total_fee_bound_cash:legacy.total_fee_bound_cash||'0'};
   assert.deepEqual(modern,expected,'Dialog migration preserves the actual request payload apart from declared empty-field defaults: '+mode);
 }
 assert.equal(calls.some(c=>/\/(start|grants|confirm|orders)/.test(c.path)),false);dom.window.close();fs.rmSync(output,{force:true});console.log('PASS real preferences payload parity after dialog migration: draft, confirmed, active next-plan; multi-day dates, risk limits, T04, manual leg prices, trailing exits and quantity preserved.');
})().catch(e=>{console.error(e);process.exitCode=1;global.window?.close();});

