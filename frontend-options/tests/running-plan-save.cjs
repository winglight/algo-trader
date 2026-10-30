const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
const output=path.join(os.tmpdir(),'ati-running-save-'+process.pid+'.cjs');
(async()=>{
 const dom=new JSDOM('<div id="detail"></div>',{url:'http://localhost/options/baskets/basket',pretendToBeVisual:true});
 for(const name of ['window','document','localStorage','sessionStorage','HTMLElement','HTMLSelectElement','HTMLInputElement','HTMLDetailsElement','HTMLDialogElement','AbortController','CustomEvent','Event','FormData','MutationObserver'])global[name]=dom.window[name];
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false};
 global.__save={calls:[],pending:null};
 const api=`export const calls=globalThis.__save.calls;export const sessionSubject=()=> 'test-owner';export class ApiError extends Error{constructor(code,message,status){super(message);this.code=code;this.status=status;}};export class StreamTransportError extends Error{};export const watchStream=async()=>{};export const downloadCsv=()=>{};export const downloadDiagnostics=()=>{};export async function request(path,signal,body){calls.push({path,body,signal});if(path.endsWith('/plans/save'))return new Promise((resolve,reject)=>globalThis.__save.pending={resolve,reject});if(path.startsWith('/baskets?'))return {items:[]};if(path.endsWith('/control-context'))return {control_context:{exit_policy:globalThis.__save.exit,reprice_groups:[],requests:{}}};return {};}`;
 await esbuild.build({stdin:{contents:`export {planActions,bindPlanActions} from './plan-actions';export {prepareWorkspaceExperience} from './workspace-experience';export {calls,ApiError} from './api';`,resolveDir:path.resolve(__dirname,'../src'),loader:'ts'},bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile:output,plugins:[{name:'api-stub',setup(b){b.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'stub'}));b.onLoad({filter:/.*/,namespace:'stub'},()=>({contents:api}));}}]});
 const {planActions,bindPlanActions,prepareWorkspaceExperience,calls,ApiError}=require(output);
 const legs=[{leg_id:'L1',ratio:1,contract:{contract_id:'CALL-600',underlying:'SPY',right:'C',strike:'600',expiry:'2026-12-18',multiplier:100}},{leg_id:'L2',ratio:-1,contract:{contract_id:'CALL-605',underlying:'SPY',right:'C',strike:'605',expiry:'2026-12-18',multiplier:100}}];
 const spec={plan_id:'plan',plan_version:1,groups:1,plan_profile:'T09',legs,template_pins:[],entry_policy:{mode:'MANUAL_START',trade_date:'2026-10-23',valid_from:'2026-10-23T13:30:00Z',entry_deadline:'2026-10-23T19:30:00Z',daily_round_limit:1,total_round_limit:3,max_quote_age_ms:3000,max_leg_skew_ms:1000},order_policy:{entry_signed_limit:'1.5',max_adverse_slippage:'.1',max_attempts:3,cancel_timeout_ms:10000},risk_policy:{max_loss_cash:'500',max_bp_claim:'1000',assignment_cash_bound:'10000',max_abs_net_delta_shares:'100',max_abs_gamma_shares_per_dollar:'100',max_abs_vega_cash_per_vol_point:'100',max_contracts:10,account_snapshot_max_age_ms:3000},exit_policy:{initial_stop_value:'.5',take_profit_value:'3',due_at:'2026-10-23T19:45:00Z',overnight:'DENY',max_exit_slippage:'.1',rule:{mode:'net',leg_prices:[{leg_id:'L1',entry:'3',stop:'2',take_profit:'4'},{leg_id:'L2',entry:'1.5',stop:'1.5',take_profit:'1'}]}}};
 const item={basket_id:'basket',resource_version:2,status:'DRAFT',execution_target:{broker:'ALPACA',environment:'PAPER'},origin:{selection:{legs,underlying:'SPY',structure:'CALL_DEBIT_VERTICAL'}},draft:{spec,adverse_buffer:'.01',total_fee_bound_cash:'0',price_inputs:legs.map(l=>({leg_id:l.leg_id,selected_source:'A'}))}};
 const esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
 const panel=document.querySelector('#detail');panel.dataset.object='basket';

 // Observed QQQ 696C report: a saved net-exit plan retains a zero-valued
 // no-op valuation scenario. No account identity or production write is used.
 spec.valuation_scenario={algorithm:'quote',opinion_enabled:false,path:'none',entry_spot:'0',stop_spot:'0',target_spot:'0'};
 const model={...item,status:'RUNNING',plan:{spec,plan_id:'plan',version:1},draft:null};
 const settle=async()=>{for(let i=0;i<8;i++)await new Promise(r=>setImmediate(r));};
 let controller,refreshes=0,errors=[];
 function mount(){panel.innerHTML=planActions(model,esc);controller=new AbortController();prepareWorkspaceExperience(panel,model,controller.signal,esc);bindPlanActions(model,controller.signal,esc,async()=>{refreshes++;},e=>errors.push(e),()=>{},()=>{});panel.querySelector('[data-open-plan]').click();}
 const field=name=>panel.querySelector('[name="'+name+'"]'),button=()=>panel.querySelector('#trade-settings [type=submit]'),status=()=>panel.querySelector('[data-plan-save-status]').textContent;
 const edit=(name,value)=>{field(name).value=value;field(name).dispatchEvent(new Event('input',{bubbles:true}));};
 mount();
 assert.equal(field('underlying-stop').value,'0');
 assert.equal(field('underlying-stop').disabled,true,'Inactive underlying stop cannot block native submit');
 edit('leg-entry','1.90');edit('leg-stop','1.66');edit('leg-take_profit','2.20');
 button().click();button().click();
 assert.equal(calls.filter(c=>c.body).length,1,'Actual click submits once, duplicate click stays locked');
 assert.match(status(),/正在保存/);
 const saved=calls.find(c=>c.body).body;
 assert.equal(saved.expected_version,2);assert.equal(saved.exit_policy.rule.mode,'net');
 assert.equal(saved.exit_policy.rule.underlying_stop,null);assert.equal(saved.exit_policy.trailing_distance,null);
 assert.equal(saved.price_inputs[0].manual_price,'1.90');
 __save.exit=saved.exit_policy;__save.pending.resolve({active_round_id:'round',plan:{spec:{exit_policy:saved.exit_policy,order_policy:saved.order_policy}}});
 await settle();assert.equal(refreshes,1);assert.equal(calls.filter(c=>c.body).length,1,'No unnecessary live command');
 assert.equal(field('underlying-stop').disabled,true,'Busy unlock preserves inactive-mode validation state');
 assert.match(panel.querySelector('#plan-result').textContent,/实际执行回执/);
 // Switching to an applicable mode restores validation without discarding its input.
 const selector=panel.querySelector('[data-composer-exit]');
 selector.value='trailSpot';selector.dispatchEvent(new Event('change',{bubbles:true}));
 assert.equal(field('underlying-stop').disabled,false);assert.equal(field('underlying-stop').value,'0');
 button().click();await settle();assert.equal(calls.filter(c=>c.body).length,1);
 assert.match(status(),/底层初始 SL/);assert.equal(panel.querySelector('.composer-advanced').open,true);
 edit('underlying-stop','590');edit('exit_policy.trailing_distance','0.5');
 button().click();assert.equal(calls.filter(c=>c.body).length,2);
 assert.equal(calls.filter(c=>c.body).at(-1).body.exit_policy.rule.underlying_stop,'590');
 __save.pending.reject(new ApiError('VALIDATION_ERROR','服务器拒绝保存：请核对价格',422));await settle();
 assert.match(status(),/服务器拒绝/);assert.equal(field('underlying-stop').value,'590');assert.equal(refreshes,1);
 selector.value='net';selector.dispatchEvent(new Event('change',{bubbles:true}));
 assert.equal(field('underlying-stop').disabled,true);assert.equal(field('underlying-stop').value,'590');
 // Associated controls outside the form report native errors inline, not behind modal.
 edit('schedule.valid_to','2027-01-01');button().click();await settle();
 assert.equal(calls.filter(c=>c.body).length,2);assert.match(status(),/有效结束日/);
 edit('schedule.valid_to','2026-10-23');button().click();assert.equal(calls.filter(c=>c.body).length,3);
 controller.abort();__save.pending.resolve({});await settle();assert.equal(refreshes,1,'Late completion cannot repaint a departed editor');
 dom.window.close();fs.rmSync(output,{force:true});console.log('PASS real running-plan save DOM: inactive zero stop, edit/switch/native validation, pending/duplicate/error/input preservation, canceled lifetime.'); 
})().catch(e=>{console.error(e);process.exitCode=1;global.window?.close();});
