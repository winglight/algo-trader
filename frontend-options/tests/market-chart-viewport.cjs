const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const fixture={streams:[],history:[],observers:[]};global.__chartFixture=fixture;
 const outfile=path.join(os.tmpdir(),'market-chart-viewport-'+process.pid+'.cjs');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/market-workspace.ts')],bundle:true,platform:'node',format:'cjs',outfile,plugins:[{name:'offline-boundaries',setup(build){
  build.onResolve({filter:/^\.\/(api|workspace-price-editor)$/},args=>({path:args.path,namespace:'test'}));
  build.onLoad({filter:/.*/,namespace:'test'},args=>({contents:args.path==='./api'?`export class ApiError extends Error{};export class StreamTransportError extends Error{};
  export function request(path,signal){if(path.includes('/workspace?'))return new Promise(()=>{});return new Promise(resolve=>globalThis.__chartFixture.history.push({path,signal,resolve}));}
  export function watchStream(path,signal,push){globalThis.__chartFixture.streams.push({path,signal,push});return new Promise(resolve=>signal.addEventListener('abort',resolve));}`:`export const bindPriceEditor=()=>({references:()=>[]});`}));
 }}]});
 const dom=new JSDOM('<main></main>',{url:'http://localhost',pretendToBeVisual:true});
 for(const k of ['window','document','HTMLElement','CustomEvent','AbortController','MutationObserver','localStorage'])global[k]=k==='window'?dom.window:dom.window[k];
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;this.dispatchEvent(new dom.window.Event('close'))};
 global.ResizeObserver=class{observe(){}disconnect(){}};global.IntersectionObserver=class{constructor(cb){this.cb=cb;fixture.observers.push(this)}observe(){}disconnect(){}};
 global.requestAnimationFrame=cb=>setImmediate(cb);global.cancelAnimationFrame=clearImmediate;
 const {marketMarkup,bindMarket}=require(outfile),settle=async()=>{for(let i=0;i<5;i++)await new Promise(r=>setImmediate(r));};
 const spec={legs:[{leg_id:'L1',ratio:1,contract:{contract_id:'C1',underlying:'QQQ',expiry:'2026-10-30'}},{leg_id:'L2',ratio:-1,contract:{contract_id:'C2',underlying:'QQQ',expiry:'2026-10-30'}}],entry_policy:{max_quote_age_ms:3000}};
 const item={basket_id:'chart',resource_version:1,plan:{plan_id:'P',version:1,spec}};
 const workspace=document.createElement('section');workspace.dataset.workspaceView='trade';document.querySelector('main').append(workspace);
 workspace.innerHTML='<div class="workspace-overview"><small data-underlying-summary></small><small data-underlying-summary-time></small></div><section id="workspace-market"><div class="workspace-pane-body">'+marketMarkup(item,String)+'</div></section>';
 const controller=new AbortController();bindMarket(workspace,item,controller.signal,String);
 const t=Date.parse('2026-10-29T13:30:00Z'),emit=(offset,plan_id='P')=>{const as_of=new Date(t+offset).toISOString();fixture.streams[0].push({plan_id,observed_at:as_of,underlying_quote:{as_of,bid:100,ask:101,last:100.5},quotes:[{contract_id:'C1',as_of,bid:5,ask:5.1,quality:'EXECUTABLE'},{contract_id:'C2',as_of,bid:4,ask:4.1,quality:'EXECUTABLE'}],quote_as_of:as_of,net_liquidation:1,quality_reasons:[],warnings:[]},'market_quote');};
 const plots=()=>[...workspace.querySelectorAll('svg.market-plot')],range=()=>plots().map(p=>[+p.dataset.timeFrom,+p.dataset.timeTo]);
 try{
  emit(1000);emit(2000);emit(3000);await settle();assert.equal(plots().length,4);
  assert.equal(workspace.querySelector('#market-timeframe').value,'1Min');assert.equal(plots()[0].querySelectorAll('circle').length,3,'One quote point per minute per series, not three ticks');
  assert.ok(range().every(r=>r.join()===range()[0].join()),'Every chart has the identical time domain');
  const xs=[...plots()[2].querySelectorAll('circle')].map(n=>+n.getAttribute('cx'));assert.ok(xs.every(x=>x>54&&x<200),'A fresh sparse leg is centered rather than right aligned behind a fabricated minute');
  emit(62000);await settle();const before=range()[0];
  plots()[2].dispatchEvent(new dom.window.WheelEvent('wheel',{bubbles:true,cancelable:true,deltaY:-200}));await settle();const zoom=range()[0];assert.ok(zoom[1]-zoom[0]<before[1]-before[0]);assert.ok(range().every(r=>r.join()===zoom.join()));
  emit(125000);await settle();assert.deepEqual(range()[0],zoom,'New quotes preserve a user zoom rather than resetting every frame');
  workspace.querySelector('[data-open-chart]').click();await settle();assert.equal(workspace.querySelector('dialog').open,true);assert.deepEqual(range()[0],zoom);workspace.querySelector('[data-close-contract-chart]').click();await settle();assert.equal(workspace.querySelector('dialog').open,false);assert.deepEqual(range()[0],zoom,'Close/reopen relocation retains synchronized viewport');
  workspace.querySelector('[data-open-contract]').click();await settle();emit(126000);await settle();assert.equal(workspace.querySelector('dialog').open,true);workspace.querySelector('[data-close-contract-chart]').click();await settle();
  workspace.querySelector('[data-chart-reset]').click();await settle();assert.ok(range()[0][1]>zoom[1]);
  const select=workspace.querySelector('#market-timeframe');select.value='tick';select.dispatchEvent(new dom.window.Event('change'));await settle();assert.equal(plots()[0].querySelectorAll('circle').length,18,'Tick restores distinct real observations');
  select.value='5Min';select.dispatchEvent(new dom.window.Event('change'));await settle();assert.equal(plots()[0].querySelectorAll('circle').length,3,'5m aggregates every plot, including quote overlays');assert.equal(plots()[3].querySelectorAll('circle').length,1);
  const stable=plots()[0].outerHTML;emit(500,'OTHER');emit(500);await settle();assert.equal(plots()[0].outerHTML,stable,'Wrong-plan and out-of-order events cannot roll chart data backwards');
  fixture.observers[0].cb([{target:workspace.querySelector('.workspace-pane-body'),isIntersecting:true}]);await settle();assert.ok(fixture.history.length);
  const old=fixture.history.at(-1);select.value='1Min';select.dispatchEvent(new dom.window.Event('change'));await settle();assert.ok(old.signal.aborted);old.resolve({bars:[{canonical_id:'C1',time:'2020-01-01',open:900,high:901,low:899,close:900}],underlying:{bars:[]}});await settle();assert.equal(workspace.querySelectorAll('.native-candle').length,0,'Late history after timeframe change is ignored');
  const latest=fixture.history.at(-1);latest.resolve({bars:[{canonical_id:'C1',time:new Date(t+120000).toISOString(),open:5,high:6,low:4,close:5.5}],underlying:{bars:[]},next_cursor:null,time_from:new Date(t).toISOString(),time_to:new Date(t+180000).toISOString(),coverage:'PARTIAL'});await settle();assert.equal(workspace.querySelectorAll('.native-candle').length,1);
  const date=workspace.querySelector('#market-history-date');date.value='2026-10-28';date.dispatchEvent(new dom.window.Event('change'));await settle();assert.equal(workspace.querySelectorAll('circle').length,0,'Historical date never overlays today’s live ticks or fabricates net history');
  controller.abort();assert.ok(fixture.history.at(-1).signal.aborted);assert.ok(fixture.streams[0].signal.aborted);
  console.log('PASS real marketMarkup/bindMarket/priceChart/bindChartWorkspace: default 1m, tick/5m aggregation, identical axes, sparse centering, wheel sync, live zoom persistence, dialog restore, reset, stale-plan/timestamp, canceled-history, historical isolation and cleanup. API and price mutation boundaries mocked; no orders or production interactions.');
 }finally{controller.abort();dom.window.close();fs.rmSync(outfile,{force:true});}
})().catch(e=>{console.error(e);process.exitCode=1});
