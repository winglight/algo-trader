const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
const output=path.join(os.tmpdir(),'ati-experience-save-'+process.pid+'.cjs');
(async()=>{
 const dom=new JSDOM('<div id="detail"></div>',{url:'http://localhost/options/baskets/basket',pretendToBeVisual:true});
 for(const name of ['window','document','localStorage','sessionStorage','HTMLElement','HTMLSelectElement','HTMLInputElement','HTMLDetailsElement','HTMLDialogElement','AbortController','CustomEvent','Event','FormData'])global[name]=dom.window[name];
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false};
 const api=`export const calls=[];export const sessionSubject=()=> 'test-owner';export class ApiError extends Error{};export class StreamTransportError extends Error{};export const watchStream=async()=>{};export const downloadCsv=()=>{};export const downloadDiagnostics=()=>{};export async function request(path,signal,body){calls.push({path,body});if(path.startsWith('/baskets?'))return {items:[]};if(path.endsWith('/plans/preview'))return {review_id:'review',review_hash:'hash',decision:{allowed:!globalThis.__inlineReviewBlock,reasons:globalThis.__inlineReviewBlock?['QUOTE_STALE']:[],evidence:{metrics:{}}}};return {resource_version:3};}`;
 await esbuild.build({stdin:{contents:`export {planActions,bindPlanActions} from './plan-actions';export {prepareWorkspaceExperience} from './workspace-experience';export {calls} from './api';`,resolveDir:path.resolve(__dirname,'../src'),loader:'ts'},bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile:output,plugins:[{name:'api-stub',setup(b){b.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'stub'}));b.onLoad({filter:/.*/,namespace:'stub'},()=>({contents:api}));}}]});
 const {planActions,bindPlanActions,prepareWorkspaceExperience,calls}=require(output);
 const legs=[{leg_id:'L1',ratio:1,contract:{contract_id:'CALL-600',underlying:'SPY',right:'C',strike:'600',expiry:'2026-12-18',multiplier:100}},{leg_id:'L2',ratio:-1,contract:{contract_id:'CALL-605',underlying:'SPY',right:'C',strike:'605',expiry:'2026-12-18',multiplier:100}}];
 const spec={plan_id:'plan',plan_version:1,groups:1,plan_profile:'T09',legs,template_pins:[],entry_policy:{mode:'MANUAL_START',trade_date:'2026-10-23',valid_from:'2026-10-23T13:30:00Z',entry_deadline:'2026-10-23T19:30:00Z',daily_round_limit:1,total_round_limit:3,max_quote_age_ms:3000,max_leg_skew_ms:1000},order_policy:{entry_signed_limit:'1.5',max_adverse_slippage:'.1',max_attempts:3,cancel_timeout_ms:10000},risk_policy:{max_loss_cash:'500',max_bp_claim:'1000',assignment_cash_bound:'10000',max_abs_net_delta_shares:'100',max_abs_gamma_shares_per_dollar:'100',max_abs_vega_cash_per_vol_point:'100',max_contracts:10,account_snapshot_max_age_ms:3000},exit_policy:{initial_stop_value:'.5',take_profit_value:'3',due_at:'2026-10-23T19:45:00Z',overnight:'DENY',max_exit_slippage:'.1',rule:{mode:'net',leg_prices:[{leg_id:'L1',entry:'3',stop:'2',take_profit:'4'},{leg_id:'L2',entry:'1.5',stop:'1.5',take_profit:'1'}]}}};
 const item={basket_id:'basket',resource_version:2,status:'DRAFT',execution_target:{broker:'ALPACA',environment:'PAPER'},origin:{selection:{legs,underlying:'SPY',structure:'CALL_DEBIT_VERTICAL'}},draft:{spec,adverse_buffer:'.01',total_fee_bound_cash:'0',price_inputs:legs.map(l=>({leg_id:l.leg_id,selected_source:'A'}))}};
 const esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
 const panel=document.querySelector('#detail');panel.dataset.object='basket';

 const settle=async()=>{for(let i=0;i<12;i++)await new Promise(resolve=>setImmediate(resolve));};
 let current,errors=[],version=2;
 function mount(){if(current)current.abort();current=new AbortController();const model={...item,resource_version:version};panel.innerHTML=planActions(model,esc);prepareWorkspaceExperience(panel,model,current.signal,esc);bindPlanActions(model,current.signal,esc,async()=>{version++;mount();},error=>errors.push(error),()=>{},()=>{});}
 global.__inlineReviewBlock=true;mount();panel.querySelector('[data-open-plan]').click();
 // Validity is covered independently; this test exercises save -> versioned refresh -> preview -> explicit confirm.
 panel.querySelector('#preferences').reportValidity=()=>true;
 panel.querySelector('[data-save-review]').click();await settle();
 assert.deepEqual(errors,[]);assert.equal(calls.filter(c=>c.path.endsWith('/preferences')).length,1);assert.equal(calls.filter(c=>c.path.endsWith('/plans/preview')).length,1);
 assert.equal(panel.querySelector('#trade-settings').open,true);assert.equal(panel.querySelector('#price-review-dialog'),null);assert.equal(panel.querySelector('#price-review-inline').hidden,false);assert.equal(panel.querySelector('#confirm-plan'),null);assert.match(panel.querySelector('#plan-review').textContent,/报价已过期/);global.__inlineReviewBlock=false;panel.querySelector('#preview-plan').click();await settle();assert.ok(panel.querySelector('#confirm-plan'),'Failed review can recover in the same editor');
 assert.equal(calls.find(c=>c.path.endsWith('/plans/preview')).body.expected_version,3,'Checks the refreshed version');
 assert.equal(calls.some(c=>c.path.endsWith('/plans/confirm')),false,'Inspection never auto-confirms');
 panel.querySelector('#confirm-plan').click();await settle();assert.equal(calls.filter(c=>c.path.endsWith('/plans/confirm')).length,1);assert.equal(calls.some(c=>c.path.endsWith('/start')),false);
 assert.deepEqual(errors,[]);current.abort();dom.window.close();fs.rmSync(output,{force:true});console.log('PASS single-page save -> refresh -> inline preview -> explicit confirmation; current version and no automatic trading.');
})().catch(error=>{console.error(error);process.exitCode=1;global.window?.close();});
