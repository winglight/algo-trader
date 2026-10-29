const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
const output=path.join(os.tmpdir(),'ati-experience-'+process.pid+'.cjs');
(async()=>{
 const dom=new JSDOM('<div id="detail"></div>',{url:'http://localhost/options/baskets/basket',pretendToBeVisual:true});
 for(const name of ['window','document','localStorage','sessionStorage','HTMLElement','HTMLSelectElement','HTMLInputElement','HTMLDetailsElement','HTMLDialogElement','AbortController','CustomEvent','Event','FormData','MutationObserver'])global[name]=dom.window[name];
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false};
 const api=`export const calls=[];export const sessionSubject=()=> 'test-owner';export class ApiError extends Error{};export class StreamTransportError extends Error{};export const watchStream=async()=>{};export const downloadCsv=()=>{};export const downloadDiagnostics=()=>{};export async function request(path,signal,body){calls.push({path,body,signal});if(path.startsWith('/baskets?'))return {items:[]};return {resource_version:2};}`;
 await esbuild.build({stdin:{contents:`export {planActions,bindPlanActions} from './plan-actions';export {prepareWorkspaceExperience,consumeWorkspacePriceIntent} from './workspace-experience';export {calls} from './api';`,resolveDir:path.resolve(__dirname,'../src'),loader:'ts'},bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile:output,plugins:[{name:'api-stub',setup(b){b.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'stub'}));b.onLoad({filter:/.*/,namespace:'stub'},()=>({contents:api}));}}]});
 const {planActions,bindPlanActions,prepareWorkspaceExperience,consumeWorkspacePriceIntent,calls}=require(output);
 const legs=[{leg_id:'L1',ratio:1,contract:{contract_id:'CALL-600',underlying:'SPY',right:'C',strike:'600',expiry:'2026-12-18',multiplier:100}},{leg_id:'L2',ratio:-1,contract:{contract_id:'CALL-605',underlying:'SPY',right:'C',strike:'605',expiry:'2026-12-18',multiplier:100}}];
 const spec={plan_id:'plan',plan_version:1,groups:1,plan_profile:'T09',legs,template_pins:[],entry_policy:{mode:'MANUAL_START',trade_date:'2026-10-23',valid_from:'2026-10-23T13:30:00Z',entry_deadline:'2026-10-23T19:30:00Z',daily_round_limit:1,total_round_limit:3,max_quote_age_ms:3000,max_leg_skew_ms:1000},order_policy:{entry_signed_limit:'1.5',max_adverse_slippage:'.1',max_attempts:3,cancel_timeout_ms:10000},risk_policy:{max_loss_cash:'500',max_bp_claim:'1000',assignment_cash_bound:'10000',max_abs_net_delta_shares:'100',max_abs_gamma_shares_per_dollar:'100',max_abs_vega_cash_per_vol_point:'100',max_contracts:10,account_snapshot_max_age_ms:3000},exit_policy:{initial_stop_value:'.5',take_profit_value:'3',due_at:'2026-10-23T19:45:00Z',overnight:'DENY',max_exit_slippage:'.1',rule:{mode:'net',leg_prices:[{leg_id:'L1',entry:'3',stop:'2',take_profit:'4'},{leg_id:'L2',entry:'1.5',stop:'1.5',take_profit:'1'}]}}};
 const item={basket_id:'basket',resource_version:2,status:'DRAFT',execution_target:{broker:'ALPACA',environment:'PAPER'},origin:{selection:{legs,underlying:'SPY',structure:'CALL_DEBIT_VERTICAL'}},draft:{spec,adverse_buffer:'.01',total_fee_bound_cash:'0',price_inputs:legs.map(l=>({leg_id:l.leg_id,selected_source:'A'}))}};
 const esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
 const panel=document.querySelector('#detail');panel.dataset.object='basket';
 const controlSignature=()=>[...panel.querySelectorAll('input,select,textarea')].filter(el=>el.name).map(el=>({node:el,name:el.name,value:el.value,owner:el.form?.id}));
 for(const mode of ['draft','confirmed','active-next']){
   const model=mode==='draft'?item:{...item,status:mode==='confirmed'?'READY':'RUNNING',plan:{plan_id:'plan',version:1,spec},draft:mode==='confirmed'?null:{...item.draft,spec:{...spec,plan_version:2}}};
   panel.innerHTML=planActions(model,esc);const before=controlSignature();const controller=new AbortController();
   prepareWorkspaceExperience(panel,model,controller.signal,esc);
   assert.ok(panel.querySelector('#market-timeframe'),'Shared timeframe remains present');
   assert.equal(panel.querySelector('#market-timeframe').closest('.market-display-options'),null,'Shared timeframe stays visible, not buried in settings');
   assert.equal(panel.querySelector('[data-chart-reset]').closest('.market-display-options'),null,'Reset zoom stays visible beside shared timeframe');
   for(const prior of before){
     assert.ok(panel.contains(prior.node),'Moving controls preserves every actual field: '+mode+' '+prior.name);
     if(prior.value!=='')assert.equal(prior.node.value,prior.value,'Moving controls preserves saved values: '+mode+' '+prior.name);
     else if(prior.node.value!=='')assert.ok(prior.node.dataset.planDefaultSource,'New default values declare their source: '+prior.name);
     if(prior.owner)assert.equal(prior.node.form?.id,prior.owner,'Moving controls preserves the original payload owner: '+prior.name);
   }
   const form=panel.querySelector('#preferences'),dialog=panel.querySelector('#trade-settings');
   assert.ok(dialog.contains(form));assert.ok(dialog.contains(panel.querySelector('#exit-rule')));
   assert.equal(panel.querySelector('.workspace-stage-notice'),null);
   assert.equal(panel.querySelector('.plan-statusbar'),null);
   assert.ok(panel.querySelector('[data-workspace-page=trade]').contains(panel.querySelector('#workspace-market')));
   for(const field of panel.querySelectorAll('input,select,textarea'))assert.ok(field.closest('dialog')||field.closest('#workspace-market'),'All edit forms are in dialogs: '+field.name);
   panel.querySelector('[data-open-plan]').click();assert.equal(dialog.open,true);
   panel.querySelector('[data-plan-tab=parameters]').click();assert.equal(panel.querySelector('[data-plan-tab-panel=parameters]').hidden,false);
   assert.equal(panel.querySelector('[data-plan-tab-panel=prices]').hidden,false);
   panel.querySelector('#plan-actions').dispatchEvent(new CustomEvent('workspace-edit-plan'));assert.equal(panel.querySelector('[data-plan-tab-panel=prices]').hidden,false);
   panel.querySelector('[data-workspace-view=trade]').click();assert.equal(panel.querySelector('[data-workspace-page=trade]').hidden,false);
   panel.querySelector('[data-board-layout=two]').click();assert.equal(panel.querySelector('.workspace-market-board').dataset.layout,'two');assert.equal(panel.querySelectorAll('.workspace-board-secondary').length,1);
   panel.querySelector('[data-board-layout=four]').click();assert.equal(panel.querySelectorAll('.workspace-board-secondary').length,3);
   panel.querySelector('[data-board-layout=single]').click();assert.equal(panel.querySelectorAll('.workspace-board-secondary').length,0);
   if(mode==='active-next'){assert.equal(panel.querySelector('[data-save-review]'),null);assert.ok(panel.querySelector('[data-position-content]'));assert.match(dialog.textContent,/本轮可用的价格修改/);}
   controller.abort();assert.equal(dialog.open,false);localStorage.clear();
 }
 // Bind the real plan handlers after relocation and exercise explicit review routing.
 panel.innerHTML=planActions(item,esc);const controller=new AbortController();prepareWorkspaceExperience(panel,item,controller.signal,esc);
 let errors=[];bindPlanActions(item,controller.signal,esc,async()=>{},e=>errors.push(e),()=>{},()=>{});
 panel.querySelector('[data-open-plan]').click();assert.equal(panel.querySelector('#trade-settings').open,true);
 assert.equal(panel.querySelector('[data-save-review]'),null);assert.ok(panel.querySelector('#trade-settings footer [type=submit]'),'Saving is the only final editing action');
 panel.querySelector('[name=leg-entry]').value='3.20';panel.querySelector('[name=leg-entry]').dispatchEvent(new Event('input',{bubbles:true}));
 assert.equal(panel.querySelector('#preview-plan').disabled,true,'Dirty values cannot request preflight for the old saved draft');
 panel.querySelector('#preview-plan').click();assert.equal(panel.querySelector('#trade-settings').open,true);assert.equal(panel.querySelector('#price-review-inline').hidden,true,'Dirty values cannot confirm an old review');
 const intentKey='ati.options.plan-price-intent:'+JSON.stringify(['test-owner','basket']);
 sessionStorage.setItem(intentKey,JSON.stringify({resourceVersion:2,planVersion:1,at:Date.now(),edit:{scope:'plan',kind:'entry',legId:'L2',value:'1.75'}}));
 consumeWorkspacePriceIntent(panel,item);
 assert.equal(panel.querySelector('[data-leg=L1] [name=leg-entry]').value,'3.20','Cross-window intent never overwrites another leg');
 assert.equal(panel.querySelector('[data-leg=L2] [name=leg-entry]').value,'1.75');assert.equal(sessionStorage.getItem(intentKey),null);
 sessionStorage.setItem(intentKey,JSON.stringify({resourceVersion:1,planVersion:1,at:Date.now(),edit:{scope:'plan',kind:'entry',legId:'L2',value:'9'}}));
 consumeWorkspacePriceIntent(panel,item);assert.equal(panel.querySelector('[data-leg=L2] [name=leg-entry]').value,'1.75','Stale cross-window intents cannot overwrite the latest plan');
 assert.equal(calls.some(c=>c.body),false,'Opening, moving, or selecting views never issues trading commands');
 assert.deepEqual(errors,[]);controller.abort();
 // Restoring four panes on a preparation page must leave connections for preflight.
 localStorage.setItem('ati.options.board.v2:test-owner',JSON.stringify({layout:'four',selection:['second','third','fourth']}));
 panel.innerHTML=planActions(item,esc);const boardController=new AbortController(),beforeBoard=calls.length;
 prepareWorkspaceExperience(panel,item,boardController.signal,esc);
 assert.equal(calls.slice(beforeBoard).filter(c=>c.path!=='/accounts/current/limits').length,0,'Hidden secondary windows must not fetch or subscribe');
 panel.querySelector('[data-workspace-view=trade]').click();
 const boardCalls=calls.slice(beforeBoard).filter(c=>c.path!=='/accounts/current/limits');assert.equal(boardCalls.length,3);
 panel.querySelector('[data-workspace-view=prepare]').click();
 assert.ok(boardCalls.every(call=>call.signal.aborted),'Leaving the trading view releases all comparison streams');
 assert.equal(panel.querySelectorAll('.workspace-board-secondary').length,0);
 panel.querySelector('[data-workspace-view=trade]').click();assert.equal(calls.filter(c=>c.path!=='/accounts/current/limits').length,calls.slice(0,beforeBoard).filter(c=>c.path!=='/accounts/current/limits').length+6,'Returning to trading reconstructs selected windows');
 boardController.abort();dom.window.close();fs.rmSync(output,{force:true});console.log('PASS existing fields and values preserved in 3 states, dialog-only editing, 1/2/4 panes, active current-plan fact hosts, dirty review guard, no mutation on view actions, hidden comparison stream cleanup');
})().catch(e=>{console.error(e);process.exitCode=1});

