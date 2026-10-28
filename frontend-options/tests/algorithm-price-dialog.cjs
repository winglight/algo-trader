const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),os=require('node:os');
const {JSDOM}=require('jsdom'),esbuild=require('esbuild');
(async()=>{
 const dir=fs.mkdtempSync(path.join(os.tmpdir(),'req173-local-')),out=path.join(dir,'test.cjs');
 await esbuild.build({stdin:{contents:`export {bindAlgorithmPriceDialog} from '${path.resolve(__dirname,'../src/algorithm-price-dialog.ts')}';export {bindPriceEditor} from '${path.resolve(__dirname,'../src/workspace-price-editor.ts')}';`,resolveDir:process.cwd()},bundle:true,platform:'node',format:'cjs',outfile:out,loader:{'.css':'empty'},plugins:[{name:'native-fixture',setup(build){build.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'fixture'}));build.onLoad({filter:/.*/,namespace:'fixture'},()=>({contents:`export class ApiError extends Error{};export const sessionSubject=()=> 'test-owner';export const request=(...args)=>global.apiRequest(...args);`}));}}]});
 const dom=new JSDOM('<section id="w"><div class="composer-price-actions"></div><div class="market-toolbar"></div><div data-leg="long"><input name="leg-entry" value="3"><input name="leg-stop" value="2.75"><input name="leg-take_profit" value="3.1"></div><div data-leg="short"><input name="leg-entry" value="1.5"><input name="leg-stop" value="1.75"><input name="leg-take_profit" value="1.4"></div></section>',{url:'http://localhost/options/baskets/test',pretendToBeVisual:true});
 for(const name of ['window','document','HTMLElement','HTMLInputElement','HTMLSelectElement','CustomEvent','Event','FormData','sessionStorage'])global[name]=dom.window[name];
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;this.dispatchEvent(new Event('close'));};
 const {bindAlgorithmPriceDialog,bindPriceEditor}=require(out),workspace=document.querySelector('#w'),controller=new dom.window.AbortController();
 const legs=[{leg_id:'long',ratio:1,contract:{contract_id:'C1',underlying:'QQQ',expiry:'2026-11-20',right:'C',strike:'100'}},{leg_id:'short',ratio:-1,contract:{contract_id:'C2',underlying:'QQQ',expiry:'2026-11-20',right:'C',strike:'105'}}];
 const policy={initial_stop_value:'1',take_profit_value:'1.7',rule:{mode:'net',leg_prices:[{leg_id:'long',entry:'3',stop:'2.75',take_profit:'3.1'},{leg_id:'short',entry:'1.5',stop:'1.75',take_profit:'1.4'}]}};
 const item={basket_id:'basket',resource_version:7,status:'READY',plan:{spec:{legs,exit_policy:policy}}};let running=false,applied=[],calls=[],nativePosts=0,unknownNext=false,terminal=false;
 const advice={result_id:'advice',snapshot_hash:'f'.repeat(64),provider_version:'2.3.0',availability:'AVAILABLE',reason_codes:[],request:{quote_source:'B'},expires_at:new Date(Date.now()+120000).toISOString(),chain_result:{normalized_context:{snapshot_id:'chain',as_of:new Date().toISOString(),source:'NATIVE_TEST'}},
  advice:{limitations:['模型情景参考'],field_groups:[{group_id:'entry_prices',label:'开仓',available:true,reason_codes:[],signed_net_value:'1.6',leg_prices:[{leg_id:'long',price:'3.1'},{leg_id:'short',price:'1.5'}]},{group_id:'sl_prices',label:'SL',available:true,reason_codes:[],signed_net_value:'1.2',leg_prices:[{leg_id:'long',price:'2.85'},{leg_id:'short',price:'1.65'}]},{group_id:'tp_prices',label:'TP',available:true,reason_codes:[],signed_net_value:'1.8',leg_prices:[{leg_id:'long',price:'3.2'},{leg_id:'short',price:'1.4'}]},{group_id:'structural_exit',label:'结构退出',available:false,reason_codes:['CAPABILITY_UNSUPPORTED'],signed_net_value:null,leg_prices:[]}]}};
 const state={round_id:'r1',resource_version:5,control_context:{exit_policy:structuredClone(policy),effective_stop_value:'1',requests:{'revise-prices':{context:{account_id:'test'},expected_version:5,expected_protection_version:3}},reprice_groups:[]}};
 global.apiRequest=async(url,signal,body,refresh,onPrepared)=>{calls.push({url,body});
  if(url==='/algorithm-providers')return {items:[{provider_id:'gex_rules',provider_version:'2.3.0',capabilities:['plan_pricing']}]};
  if(url.endsWith('/algorithm-price-advice'))return structuredClone(advice);
  if(url.endsWith('/control-context'))return structuredClone(state);
  if(url.includes('/control-commands/'))return {state:'ACCEPTED',receipt:{resource_id:'control1'}};
  if(url.startsWith('/controls/'))return {phase:terminal?'SUCCEEDED':'PENDING',reasons:[]};
  if(url.endsWith('/revise-prices')){nativePosts++;onPrepared?.('original-key');if(unknownNext){unknownNext=false;throw new Error('connection lost after submission');}return {resource_id:'control1'};}
  throw new Error('Unexpected API '+url);
 };
 const prices=bindPriceEditor(workspace,item,controller.signal,String);
 const read=()=>({expected_version:7,scenario:{algorithm:'quote',opinion_enabled:false,path:'none'},groups:1,adverse_buffer:'0.03',total_fee_bound_cash:'4',risk_budget_cash:'100',purpose:'RESEARCH',include_model:true});
 bindAlgorithmPriceDialog(workspace,item,controller.signal,String,{read,apply:(result,groups)=>applied.push({result,groups}),runtime:()=>running});
 const flush=()=>new Promise(resolve=>setImmediate(resolve));
 assert.equal(calls.length,0);assert.equal(workspace.querySelector('.algorithm-price-dialog').open,false);
 workspace.querySelector('.composer-price-actions button').click();await flush();let modal=workspace.querySelector('.algorithm-price-dialog');
 assert.equal(modal.open,true);assert.equal(calls.length,1,'Open reads only capability catalog, not price computation');
 assert.equal(workspace.querySelectorAll('[name=gex-horizon]').length,1);assert.ok(modal.contains(workspace.querySelector('[name=gex-horizon]')));
 assert.equal(modal.querySelectorAll('input[type=radio]').length,0);
 assert.equal(modal.querySelectorAll('[data-gex-source][aria-pressed=true]').length,1);
 assert.equal(modal.querySelectorAll('.algorithm-choice-row .composer-source-tags').length,2);
 assert.equal(modal.querySelector('[data-gex-source][aria-pressed=true]').dataset.gexSource,'B');
 // Manual conditions survive source and condition rerenders without touching original leg prices.
 modal.querySelector('[data-gex-source=MANUAL]').click();
 const manual=modal.querySelector('[data-gex-manual=long]');manual.value='3.25';manual.dispatchEvent(new Event('input',{bubbles:true}));
 const horizon=modal.querySelector('[name=gex-horizon]');horizon.value='90';horizon.dispatchEvent(new Event('input',{bubbles:true}));horizon.dispatchEvent(new Event('change',{bubbles:true}));
 assert.equal(modal.querySelector('[data-gex-manual=long]').value,'3.25');assert.equal(workspace.querySelector('[name=leg-entry]').value,'3');
 modal.querySelector('[data-gex-source=B]').focus();modal.querySelector('[data-gex-source=B]').click();
 assert.equal(document.activeElement.dataset.gexSource,'B');
 assert.equal(modal.querySelectorAll('[data-gex-source][aria-pressed=true]').length,1);
 modal.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();await flush();
 assert.equal(workspace.querySelector('[name=leg-entry]').value,'3');assert.equal(applied.length,0);assert.equal(nativePosts,0);
 assert.equal(modal.querySelector('[data-gex-group=structural_exit]').checked,false);assert.equal(modal.querySelector('[data-gex-group=structural_exit]').disabled,true);
 modal.querySelector('[data-gex-adopt]').click();assert.match(modal.textContent,/请明确确认/);assert.equal(applied.length,0);
 for(const identity of ['entry_prices','tp_prices']){const checkbox=modal.querySelector(`[data-gex-group=${identity}]`);checkbox.checked=false;checkbox.dispatchEvent(new Event('change',{bubbles:true}));}
 modal.querySelector('[data-gex-conflicts]').checked=true;modal.querySelector('[data-gex-adopt]').click();
 assert.equal(modal.open,false);assert.deepEqual(applied[0].groups,['sl_prices']);assert.equal(nativePosts,0);
 // Same launcher in a running workspace produces virtual lines and one native confirmation.
 running=true;workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{workspace:{round_id:'r1',round_no:1,round_state:'ARMED',stage:'holding'}}}));await flush();
 workspace.querySelector('.market-toolbar button:not([data-open-price-editor])').click();await flush();
 modal.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();await flush();
 let confirm=workspace.querySelector('.workspace-price-dialog');assert.equal(modal.open,false);assert.equal(confirm.open,true);assert.match(confirm.textContent,/确认 GEX/);
 assert.equal(prices.references().filter(ref=>ref.scope==='preset').length,2);assert.equal(prices.references().find(ref=>ref.kind==='stop'&&ref.scope==='protection').value,'1');assert.equal(nativePosts,0);
 confirm.close();assert.equal(prices.references().filter(ref=>ref.scope==='preset').length,0);assert.equal(nativePosts,0,'Cancel clears uncommitted presets only');
 workspace.querySelector('.market-toolbar button:not([data-open-price-editor])').click();await flush();modal.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();await flush();
 const tp=confirm.querySelector('[data-runtime-algorithm-group=tp_prices]');tp.checked=false;tp.dispatchEvent(new Event('change',{bubbles:true}));
 assert.equal(prices.references().filter(ref=>ref.scope==='preset').length,1);confirm.querySelector('[name=confirmed]').checked=true;
 confirm.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));confirm.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();await flush();
 assert.equal(nativePosts,1);const control=calls.find(call=>call.url.endsWith('/revise-prices'));assert.deepEqual(control.body.price_algorithm_adoption.selected_group_ids,['sl_prices']);assert.equal(control.body.exit_policy.initial_stop_value,'1.2');assert.equal(control.body.exit_policy.take_profit_value,'1.7','Unchecked group remains exactly current');
 terminal=true;state.control_context.effective_stop_value='1.2';state.control_context.exit_policy.initial_stop_value='1.2';confirm.querySelector('[data-price-refresh]').click();await flush();await flush();assert.equal(prices.references().filter(ref=>ref.scope==='preset').length,0);assert.equal(prices.references().find(ref=>ref.kind==='stop').value,'1.2');
 // An ambiguous POST is stored before the network, survives closing, and resolves by GET only.
 confirm.close();terminal=false;workspace.querySelector('.market-toolbar button:not([data-open-price-editor])').click();await flush();modal.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();await flush();
 unknownNext=true;confirm.querySelector('[name=confirmed]').checked=true;confirm.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();await flush();
 assert.match(confirm.textContent,/结果未知/);assert.equal(confirm.querySelector('button.primary').disabled,true);assert.equal(nativePosts,2);assert.ok([...Array(sessionStorage.length)].some((_,i)=>sessionStorage.key(i).endsWith('.uncertain')));
 confirm.close();workspace.querySelector('[data-open-price-editor]').click();await flush();await flush();assert.equal(nativePosts,2,'Recovery reads original receipt, never resends control');assert.ok(calls.some(call=>call.url.includes('/control-commands/original-key')));
 controller.abort();dom.window.close();fs.rmSync(dir,{recursive:true,force:true});console.log('PASS REQ173 Local: independent conditions modal, compact shared source/algorithm button tags, full-group manual review, no generation side effects, running presets/cancel, one native confirmation, unchanged groups, receipt success, persisted unknown lock and read-only recovery.');
})().catch(error=>{console.error(error);process.exitCode=1});
