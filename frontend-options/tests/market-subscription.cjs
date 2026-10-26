const assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os'),fs=require('node:fs');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const fixture={calls:[],streams:[],observers:[],timers:new Map(),nextTimer:0};global.__marketFixture=fixture;
 const mocks={
  './api':`export class ApiError extends Error{constructor(code,message,status){super(message);this.code=code;this.status=status;}};export class StreamTransportError extends ApiError{};
   export async function request(path,signal){globalThis.__marketFixture.calls.push(path);if(path.includes('/workspace?'))return new Promise(()=>{});const page={bars:[],next_cursor:null,time_from:'2026-10-23T14:00:00Z',time_to:'2026-10-23T15:00:00Z',coverage:'COMPLETE',acquisition_complete:true,underlying:{bars:[]}};if(path.includes('/history?')&&globalThis.__marketFixture.holdNextHistory){globalThis.__marketFixture.holdNextHistory=false;return new Promise(resolve=>globalThis.__marketFixture.historyPending={signal,resolve:()=>resolve(page)});}return page;}
   export function watchStream(path,signal,onEvent){return new Promise((resolve,reject)=>{globalThis.__marketFixture.streams.push({path,signal,resolve,reject,push(value,type='market_quote'){try{onEvent(value,type);}catch(e){reject(e)}}});signal.addEventListener('abort',resolve,{once:true});});}`,
  './workspace-chart-prices':`export const priceChart=()=>'<svg></svg>';export const bindReferenceDrag=()=>{};export const chartReferences=()=>[];export const actualChartReferences=()=>[];export const composeChartReferences=(plan)=>plan;`,
  './workspace-price-editor':`export const bindPriceEditor=()=>({references:()=>[]});`,
  './workspace-charts':`export const bindChartWorkspace=(workspace,item,signal,onDialog)=>{if(item.basket_id==='basket')globalThis.__marketFixture.chartDialog=onDialog;};`,
  './workspace-model':`export const workspaceSpec=item=>item.plan.spec;`,
  './contract-labels':`export const optionLabel=contract=>contract.contract_id;`,
  './option-leg-icons':`export const optionLegIcons=()=>'';`
 };
 const outfile=path.join(os.tmpdir(),'ati-market-subscription-'+process.pid+'.cjs');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/market-workspace.ts')],bundle:true,platform:'node',format:'cjs',outfile,plugins:[{name:'isolated-market',setup(build){build.onResolve({filter:/^\.\//},args=>mocks[args.path]?{path:args.path,namespace:'mock'}:undefined);build.onLoad({filter:/.*/,namespace:'mock'},args=>({contents:mocks[args.path]}));}}]});
 const dom=new JSDOM('<main></main>',{url:'http://localhost',pretendToBeVisual:true});
 for(const key of ['document','HTMLElement','CustomEvent','AbortController','MutationObserver'])global[key]=dom.window[key];
 global.ResizeObserver=class{observe(){}disconnect(){}};
 global.IntersectionObserver=class{constructor(callback){this.callback=callback;fixture.observers.push(this);}observe(){}disconnect(){this.disconnected=true}};
 global.requestAnimationFrame=callback=>setImmediate(callback);global.cancelAnimationFrame=clearImmediate;
 const nativeTimeout=global.setTimeout,nativeClearTimeout=global.clearTimeout;
 global.setTimeout=(callback,delay)=>{const id=++fixture.nextTimer;fixture.timers.set(id,{callback,delay});return id;};global.clearTimeout=id=>fixture.timers.delete(id);
 let hidden=false;Object.defineProperty(document,'hidden',{configurable:true,get:()=>hidden});
 const {bindMarket,marketMarkup}=require(outfile),spec={legs:[{leg_id:'L1',ratio:1,contract:{contract_id:'C1',underlying:'SPY',expiry:'2026-10-23'}}],entry_policy:{max_quote_age_ms:3000}};
 const item={basket_id:'basket',resource_version:1,plan:{plan_id:'plan',version:1,spec}};
 const workspace=document.createElement('section');workspace.dataset.workspaceView='prepare';document.querySelector('main').append(workspace);
 workspace.innerHTML='<dialog id="trade-settings"></dialog><div class="workspace-overview"><span data-underlying-summary>— / — / —</span><span data-underlying-summary-time></span></div><div id="workspace-plan"><div data-leg="L1"><b data-draft-mid-label></b><b data-draft-quote="bid">—</b><b data-draft-quote="ask">—</b><b data-draft-quote="mid">—</b><small data-draft-live-leg="C1"></small></div></div><section id="workspace-market"><div class="workspace-pane-body">'+marketMarkup(item,String)+'</div></section>';
 const controller=new AbortController(),status=()=>workspace.querySelector('#market-status'),settle=async()=>{for(let i=0;i<6;i++)await new Promise(resolve=>setImmediate(resolve));};
 const tick={plan_id:'plan',observed_at:'2026-10-23T14:00:00Z',quotes:[{contract_id:'C1',as_of:'2026-10-23T14:00:00Z',bid:'2',ask:'2.2',quality:'EXECUTABLE'}],underlying_quote:{bid:'500',ask:'501',last:'500.5',as_of:'2026-10-23T14:00:00Z'},net_liquidation:'2',quote_as_of:'2026-10-23T14:00:00Z',quality_reasons:[],warnings:[]};
 try{
  bindMarket(workspace,item,controller.signal,String);await settle();
  assert.equal(fixture.streams.length,0,'Preparation does not subscribe to market quotes');
  assert.equal(fixture.calls.length,0,'Preparation does not read market facts or history');
  workspace.dataset.workspaceView='records';workspace.dispatchEvent(new CustomEvent('workspace-view-change'));await settle();
  assert.equal(fixture.streams.length,0,'Records do not subscribe to market quotes');
  workspace.dataset.workspaceView='trade';workspace.dispatchEvent(new CustomEvent('workspace-view-change'));await settle();
  assert.equal(fixture.streams.length,1,'The trading desk acquires quotes when selected');
  assert.equal(fixture.calls.length,1,'Offscreen history remains lazy');
  fixture.streams[0].push(tick);await settle();
  assert.equal(status().dataset.state,'live');assert.equal(workspace.querySelector('[data-draft-quote="mid"]').textContent,'2.10');
  fixture.holdNextHistory=true;
  fixture.observers[0].callback([{target:workspace.querySelector('#workspace-market .workspace-pane-body'),isIntersecting:true}]);await settle();
  assert.equal(fixture.calls.filter(x=>x.includes('/history?')).length,1);
  fixture.observers[0].callback([{target:workspace.querySelector('#workspace-market .workspace-pane-body'),isIntersecting:false}]);await settle();
  assert.equal(fixture.streams[0].signal.aborted,false,'Scrolling never tears down a mounted quote lease');
  fixture.observers[0].callback([{target:workspace.querySelector('#workspace-market .workspace-pane-body'),isIntersecting:true}]);await settle();
  hidden=true;document.dispatchEvent(new dom.window.Event('visibilitychange'));await settle();
  assert.equal(fixture.historyPending.signal.aborted,false,'Tab hiding must not cancel a finite history read');
  assert.equal(fixture.streams[0].signal.aborted,true);assert.equal(status().dataset.state,'paused');
  assert.equal(workspace.querySelector('[data-draft-quote="mid"]').textContent,'2.10');
  assert.equal(workspace.querySelector('[data-draft-quote="mid"]').dataset.stale,'true');
  assert.equal(workspace.querySelector('[data-net-value]').textContent,'2');
  assert.match(workspace.querySelector('[data-underlying-summary]').textContent,/500/);
  assert.match(workspace.querySelector('[data-underlying-summary-time]').textContent,/已过期/);
  hidden=false;document.dispatchEvent(new dom.window.Event('visibilitychange'));await settle();assert.equal(fixture.streams.length,2);
  assert.equal(fixture.calls.filter(x=>x.includes('/history?')).length,1,'Returning while history is pending must not duplicate it');fixture.historyPending.resolve();await settle();
  const waiting=[...fixture.timers.entries()].find(([,t])=>t.delay===10000);fixture.timers.delete(waiting[0]);waiting[1].callback();
  assert.equal(status().dataset.state,'waiting');assert.match(status().textContent,/尚未收到首帧/);
  fixture.streams[1].push({...tick,underlying_quote:null,underlying_status:'STALE',net_liquidation:null,quality_reasons:['QUOTE_EXPIRED']});await settle();
  assert.match(workspace.querySelector('[data-underlying-summary]').textContent,/500/,'A stale heartbeat cannot erase the last underlying snapshot');
  assert.equal(workspace.querySelector('[data-net-value]').textContent,'2');
  fixture.streams[1].push({code:'EXECUTION_TARGET_CHANGED',message:'Account changed',retryable:false},'market_error');await settle();
  assert.equal(status().dataset.state,'error');assert.equal(fixture.streams[1].signal.aborted,true,'Terminal errors release their controller');
  document.dispatchEvent(new dom.window.Event('visibilitychange'));await settle();assert.equal(fixture.streams.length,2,'Identity failures do not retry automatically');
  workspace.querySelector('#market-refresh').click();await settle();assert.equal(fixture.streams.length,3,'Manual retry works after nontransport terminal failure');
  fixture.streams[2].push({code:'OPTION_STREAM_LEASE_LOST',message:'Lease lost',retryable:true},'market_error');await settle();
  assert.equal(status().dataset.state,'retrying');const retry=[...fixture.timers.entries()].find(([,t])=>t.delay===1000);assert.ok(retry);fixture.timers.delete(retry[0]);retry[1].callback();await settle();assert.equal(fixture.streams.length,4);
  fixture.streams[3].push(tick);await settle();assert.equal(status().dataset.state,'live');assert.equal(workspace.querySelector('[data-underlying-summary]').dataset.stale,'false');
  const factReads=fixture.calls.filter(x=>x.includes('/workspace?')).length;workspace.dispatchEvent(new CustomEvent('workspace-price-settled',{detail:{receipt:{phase:'SUCCEEDED'}}}));await settle();assert.equal(fixture.calls.filter(x=>x.includes('/workspace?')).length,factReads+1,'Price receipt refreshes actual workspace facts without waiting for another quote');
  const second=document.createElement('section');second.innerHTML=workspace.innerHTML.replaceAll('C1','C2');workspace.append(second);
  const secondSpec={...spec,legs:[{...spec.legs[0],contract:{...spec.legs[0].contract,contract_id:'C2'}}]};
  const secondControl=new AbortController();bindMarket(second,{...item,basket_id:'basket2',plan:{...item.plan,plan_id:'plan2',spec:secondSpec}},secondControl.signal,String);await settle();
  fixture.streams.at(-1).push({...tick,plan_id:'plan2',quotes:[{...tick.quotes[0],contract_id:'C2',bid:'3'}],underlying_quote:{...tick.underlying_quote,bid:'600'},net_liquidation:'3'});await settle();
  assert.match(second.querySelector('[data-underlying-summary]').textContent,/600/);assert.match(workspace.querySelector('[data-underlying-summary]').textContent,/500/,'Nested windows never cross-paint');
  fixture.streams[3].push(tick);await settle();assert.equal(second.querySelector('[data-net-value]').textContent,'3');assert.match(second.querySelector('[data-quote-label]').textContent,/Bid 3/,"Primary repaint cannot collect a nested window's different contracts");
  const primaryStreams=()=>fixture.streams.filter(stream=>stream.path.includes('/baskets/basket/'));
  const settings=workspace.querySelector('#trade-settings'),latest=primaryStreams().at(-1),count=primaryStreams().length;
  settings.open=true;
  // Mutation observers are isolated at this boundary; invoke all observers
  // after toggling the real dialog's open state.
  for(const observer of fixture.observers)if(!observer.disconnected)observer.callback([]);
  await settle();assert.equal(latest.signal.aborted,true,'A price dialog suspends the hidden chart quote lease');
  hidden=true;document.dispatchEvent(new dom.window.Event('visibilitychange'));hidden=false;document.dispatchEvent(new dom.window.Event('visibilitychange'));await settle();assert.equal(primaryStreams().length,count,'Returning to an open price editor cannot resume quote streaming');
  fixture.streams.filter(stream=>stream.path.includes('/baskets/basket2/')).at(-1).push({...tick,plan_id:'plan2',quotes:[{...tick.quotes[0],contract_id:'C2'}]});await settle();
  settings.open=false;for(const observer of fixture.observers)if(!observer.disconnected)observer.callback([]);
  await settle();assert.equal(primaryStreams().length,count+1,'Closing the editor resumes the chart subscription');
  const onDesk=primaryStreams().length;workspace.dataset.workspaceView='prepare';workspace.dispatchEvent(new CustomEvent('workspace-view-change'));await settle();assert.equal(primaryStreams().at(-1).signal.aborted,true,'Leaving the trading desk releases its quote stream');
  document.dispatchEvent(new dom.window.Event('visibilitychange'));await settle();assert.equal(primaryStreams().length,onDesk,'An unneeded page cannot acquire quotes on visibility changes');
  fixture.chartDialog(true);await settle();assert.equal(primaryStreams().length,onDesk+1,'An explicitly opened chart acquires its own demand outside the desk');
  fixture.chartDialog(false);await settle();assert.equal(primaryStreams().at(-1).signal.aborted,true,'Closing the last visible chart releases its stream');
  controller.abort();await settle();assert.equal(fixture.streams[3].signal.aborted,true);assert.equal(fixture.observers[0].disconnected,true);
  assert.equal(second.querySelector('#market-status').dataset.state,'idle','Comparison windows also release quotes when the trading desk is hidden');secondControl.abort();await settle();assert.equal(fixture.timers.size,0);
  console.log('PASS: demand-driven trading-desk/chart subscriptions, no preparation/records quotes, independent facts/history, scroll stability, stale snapshots, first-frame wait, terminal cleanup/manual retry, lease recovery, scoped multi-window paint and unmount cleanup.');
 }finally{controller.abort();global.setTimeout=nativeTimeout;global.clearTimeout=nativeClearTimeout;dom.window.close();fs.rmSync(outfile,{force:true});}
})().catch(error=>{console.error(error);process.exitCode=1});
