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
 const spec={legs:[{leg_id:'L1',ratio:-2,contract:{contract_id:'C1',underlying:'QQQ',expiry:'2026-10-30'}}],entry_policy:{max_quote_age_ms:3000},order_policy:{entry_signed_limit:'-8'},exit_policy:{initial_stop_value:'-10',take_profit_value:'-4',rule:{mode:'net'}}};
 const item={basket_id:'chart',resource_version:1,plan:{plan_id:'P',version:1,spec}};
 const workspace=document.createElement('section');workspace.dataset.workspaceView='trade';document.querySelector('main').append(workspace);
 workspace.innerHTML='<div class="workspace-overview"><small data-underlying-summary></small><small data-underlying-summary-time></small></div><section id="workspace-market"><div class="workspace-pane-body">'+marketMarkup(item,String)+'</div></section>';
 const controller=new AbortController();bindMarket(workspace,item,controller.signal,String);
 const t=Date.parse('2026-10-29T13:30:00Z'),emit=(offset,plan_id='P')=>{const as_of=new Date(t+offset).toISOString();fixture.streams[0].push({plan_id,observed_at:as_of,underlying_quote:{as_of,bid:100,ask:101,last:100.5},quotes:[{contract_id:'C1',as_of,bid:5,ask:5.1,quality:'EXECUTABLE'},{contract_id:'C2',as_of,bid:4,ask:4.1,quality:'EXECUTABLE'}],quote_as_of:as_of,net_liquidation:1,quality_reasons:[],warnings:[]},'market_quote');};
 const plots=()=>[...workspace.querySelectorAll('svg.market-plot')],range=()=>plots().map(p=>[+p.dataset.timeFrom,+p.dataset.timeTo]);
 try{
  fixture.observers[0].cb([{target:workspace.querySelector('.workspace-pane-body'),isIntersecting:true}]);await settle();
  emit(600000);await settle();
  const history=Array.from({length:10},(_,i)=>({canonical_id:'C1',time:new Date(t+i*60000).toISOString(),open:4,high:5,low:3,close:4.5}));
  fixture.history.at(-1).resolve({bars:history,underlying:{bars:history},next_cursor:null,time_from:new Date(t).toISOString(),time_to:new Date(t+660000).toISOString(),coverage:'COMPLETE'});await settle();
  assert.equal(workspace.querySelectorAll('.native-candle').length,20,'A new single-point net series must not crop loaded historical candles');
  const leg=()=>workspace.querySelector('[data-leg-chart]');
  assert.equal(leg().querySelectorAll('.quote-price-level').length,2,'One bid and ask sample each still has a full-width horizontal price level');
  for(const line of leg().querySelectorAll('.quote-price-level')){assert.match(line.getAttribute('d'),/^M54 .*H/);assert.match(line.textContent,/最后观测/);}
  assert.match(leg().textContent,/确认入场参考（单腿折算） 4/);
  assert.match(leg().textContent,/初始 SL 参考（单腿折算） 5/);
  assert.match(leg().textContent,/TP 参考（单腿折算） 2/);
  assert.equal(leg().querySelectorAll('[data-price-input]').length,0,'Converted net levels must not submit leg-valued net edits');
  spec.legs[0].ratio=2;spec.order_policy.entry_signed_limit='8';spec.exit_policy.initial_stop_value='6';spec.exit_policy.take_profit_value='10';
  workspace.dispatchEvent(new CustomEvent('workspace-reference-changed'));await settle();
  assert.match(leg().textContent,/确认入场参考（单腿折算） 4/);assert.match(leg().textContent,/初始 SL 参考（单腿折算） 3/);assert.match(leg().textContent,/TP 参考（单腿折算） 5/);
  workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{workspace:{round_id:'R',stage:'holding',round_state:'OPEN',position:{positions:[{leg_id:'L1',signed_contracts:2,entry_average:'4.2'}]},protection:{active:true,effective_stop_value:'7',exit_policy:{take_profit_value:'12',rule:{mode:'net'}}}}}}));await settle();
  assert.match(leg().textContent,/本轮持仓入场均价/);assert.match(leg().textContent,/有效组合 SL（单腿折算） 3.5/);assert.match(leg().textContent,/有效组合 TP（单腿折算） 6/);assert.doesNotMatch(leg().textContent,/确认入场参考/);
  workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{error:'offline'}}));await settle();assert.doesNotMatch(leg().textContent,/有效组合 SL|有效组合 TP/,'Lost observation must not pretend retained protection is currently active');
  spec.legs.push({leg_id:'L2',ratio:-1,contract:{contract_id:'C2'}});workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{workspace:{stage:'archive'}}}));await settle();assert.doesNotMatch(leg().textContent,/单腿折算/,'Never invent per-leg allocation for a multi-leg net');
  console.log('PASS BUG493 real DOM: history retained alongside new net point; singleton quote levels; signed +/-2 net mapping; active/stale protection; no converted edit handles; multi-leg isolation.');
 }finally{controller.abort();dom.window.close();fs.rmSync(outfile,{force:true});}
})().catch(e=>{console.error(e);process.exitCode=1});
