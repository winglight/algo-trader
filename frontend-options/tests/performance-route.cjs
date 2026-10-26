// Real route/navigation with isolated read-only service boundaries.
const assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules'),{JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="app"></div>',{url:'http://localhost/options/performance?view=templates&template_id=T01&account_id=obsolete',pretendToBeVisual:true});
 Object.assign(global,{window:dom.window,document:dom.window.document,location:dom.window.location,history:dom.window.history,HTMLElement:dom.window.HTMLElement,AbortController:dom.window.AbortController});dom.window.scrollTo=()=>{};
 global.__performanceRoute={calls:[],follows:0,pending:null,archiveCalls:0,archivePending:null,aiPending:null,holdFunnel:false,funnelPending:null,downloads:[],blobs:[]};
 const originalCreate=URL.createObjectURL,originalRevoke=URL.revokeObjectURL;
 URL.createObjectURL=blob=>{global.__performanceRoute.blobs.push(blob);return 'blob:fixture';};URL.revokeObjectURL=()=>{};
 const anchorClick=dom.window.HTMLAnchorElement.prototype.click;
 dom.window.HTMLAnchorElement.prototype.click=function(){if(this.href==='blob:fixture'){global.__performanceRoute.downloads.push(this.download);return;}return anchorClick.call(this);};
 const mocks={
 './api':`export class ApiError extends Error{};export class StreamTransportError extends Error{};export const restoreSession=async()=>"fixture";export const sessionToken=()=>"fixture";export const sessionSubject=()=>"owner";export const subscribeSession=()=>()=>{};export const downloadCsv=()=>{};export const downloadPerformance=()=>{};export const downloadDiagnostics=()=>{};export const watchStream=()=>{};export const watch=()=>{};export async function request(path,signal,body){if(body!==undefined){if(path==='/performance/funnel/summarize')return new Promise((resolve,reject)=>globalThis.__performanceRoute.aiPending={resolve,reject,signal,body});if(path!=='/baskets/archive-expired')throw Error('Unexpected write '+path);globalThis.__performanceRoute.archiveCalls++;return new Promise((resolve,reject)=>globalThis.__performanceRoute.archivePending={resolve,reject,signal,body});}globalThis.__performanceRoute.calls.push(path);if(path.startsWith('/events'))return {projection_revision:1};if(path.startsWith('/performance/funnel?')){const q=new URLSearchParams(path.split('?')[1]);const result={trade_date:q.get('trade_date'),period:q.get('period')||'DAY',environment:'PAPER',scope_id:'daily',items:[],stages:[],categories:[]};if(globalThis.__performanceRoute.holdFunnel){globalThis.__performanceRoute.holdFunnel=false;return new Promise((resolve,reject)=>globalThis.__performanceRoute.funnelPending={resolve:()=>resolve(result),reject,signal});}return result;}if(path.startsWith('/performance?')){const q=new URLSearchParams(path.split('?')[1]);const result={items:[{basket_id:'b',basket_name:q.get('underlying')||'SPY basket',strategy_template_id:'LONG_CALL',strategy_template_name:'买入看涨',closed_rounds:1,net_pnl:'2.345678',fees_cash:'0.1'}],summary:{closed_rounds:1},view:q.get('view'),filters:Object.fromEntries(q),environment:q.get('environment')||'PAPER',strategy_templates:[{id:'LONG_CALL',name:'买入看涨'}],trading_algorithms:[{id:'T01',name:'T01 · 定价'}]};if(q.get('underlying')==='QQQ')return new Promise(resolve=>globalThis.__performanceRoute.pending=()=>resolve(result));return result;}throw Error('Unexpected '+path)};`,
 './workspace-navigation':`export const bindWorkspaceNavigation=()=>{};export const invalidateWorkspaceNavigation=()=>{};`,
 './workspace-chrome':`export const bindWorkspaceChrome=()=>{};`,
 './event-sync':`export const followVisibleEvents=()=>{globalThis.__performanceRoute.follows++;};`,
 './workspace-frame':`export const workspaceGuide=()=>'<dialog id="workspace-guide"></dialog>';export const bindWorkspaceFrame=()=>{};export const panelHead=()=>'';export const workspaceSummary=()=>'';export const workspaceFooter=()=>'';export const workspaceOrigin=()=>'';`,
 };
 const outfile=path.join(os.tmpdir(),'ati-performance-route-'+process.pid+'.cjs');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/main.ts')],bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile,plugins:[{name:'isolated-boundaries',setup(build){build.onResolve({filter:/^\.\//},args=>mocks[args.path]?{path:args.path,namespace:'mock'}:undefined);build.onLoad({filter:/.*/,namespace:'mock'},args=>({contents:mocks[args.path]}));}}]});
 require(outfile);const settle=async()=>{for(let i=0;i<10;i++)await new Promise(r=>setImmediate(r));};await settle();
 const reads=()=>global.__performanceRoute.calls.filter(p=>p.startsWith('/performance?'));
 assert.equal(reads().length,1);assert.match(reads()[0],/view=structures/);assert.match(reads()[0],/template_id=T01/);assert.match(reads()[0],/executed_only=true/);assert.doesNotMatch(reads()[0],/account_id/);
 assert.equal(document.querySelector('[data-performance-group="structures"]').getAttribute('aria-pressed'),'true');
 document.querySelector('[data-performance-group="baskets"]').click();await settle();assert.equal(reads().length,2);assert.match(document.querySelector('tbody').textContent,/SPY basket/);
 document.querySelector('[data-performance-group="baskets"]').click();await settle();assert.equal(reads().length,2,'Same group does not re-query');
 const symbol=document.querySelector('[name="underlying"]');symbol.value='QQQ';symbol.dispatchEvent(new window.Event('change',{bubbles:true}));await settle();assert.ok(global.__performanceRoute.pending);
 history.pushState(null,'','/options/performance?view=baskets&underlying=SPY');window.dispatchEvent(new window.PopStateEvent('popstate'));await settle();
 assert.match(document.querySelector('tbody').textContent,/SPY/);global.__performanceRoute.pending();await settle();assert.doesNotMatch(document.querySelector('tbody').textContent,/QQQ/,'Older response cannot repaint newer navigation');
 assert.equal(reads().length,4);await settle();assert.equal(reads().length,4,'No polling reads');
 const eventsBeforeAnalysis=global.__performanceRoute.calls.filter(p=>p.startsWith('/events')).length,followsBeforeAnalysis=global.__performanceRoute.follows;
 document.querySelector('.performance-pages a[href="/options/analysis"]').click();await settle();
 assert.equal(global.__performanceRoute.calls.filter(p=>p.startsWith('/events')).length,eventsBeforeAnalysis,'Analysis never requests the event head');assert.equal(global.__performanceRoute.follows,followsBeforeAnalysis,'Analysis never subscribes to live recovery');
 const funnelRead=global.__performanceRoute.calls.find(path=>path.startsWith('/performance/funnel?'));
 assert.ok(funnelRead,'Performance navigation must retain the separate funnel route');
 const funnelQuery=new URLSearchParams(funnelRead.split('?')[1]);assert.match(funnelQuery.get('trade_date'),/^\d{4}-\d{2}-\d{2}$/);assert.equal(funnelQuery.has('executed_only'),false,'Grouped report defaults must not alter the funnel query');
 assert.equal(document.querySelector('.performance-pages [aria-current="page"]').getAttribute('href'),'/options/analysis');
 assert.equal(document.querySelector('#funnel-export')!==null,true);assert.equal(document.querySelector('[data-performance-group]'),null);
 // Exercise actual main.ts route bindings, never real API writes or downloads.
 const state=global.__performanceRoute;
 document.querySelector('#funnel-export').click();await settle();
 assert.deepEqual(state.downloads,[`options-funnel-${funnelQuery.get('trade_date')}-PAPER.json`]);
 assert.equal(JSON.parse(await state.blobs[0].text()).trade_date,funnelQuery.get('trade_date'));
 const archive=document.querySelector('#archive-expired');archive.click();archive.click();await settle();
 assert.equal(state.archiveCalls,1,'Disabled button prevents repeat submissions');assert.equal(archive.disabled,true);
 assert.deepEqual(state.archivePending.body,{});assert.equal(state.archivePending.signal.aborted,false);
 state.archivePending.resolve({archived:[{}],pending:[{},{}]});await settle();
 assert.match(document.querySelector('#notice').textContent,/已归档 1 个组合，2 个等待/);
 assert.equal(state.calls.filter(p=>p.startsWith('/performance/funnel?')).length,1,'Archive completion leaves statistics and pagination mounted');assert.equal(document.querySelector('#archive-expired'),archive);
 const rebound=document.querySelector('#archive-expired');assert.equal(rebound.disabled,false);rebound.click();await settle();
 assert.equal(state.archiveCalls,2,'Reloaded route has exactly one binding');state.archivePending.reject(new Error('fixture archive unavailable'));await settle();
 assert.equal(rebound.disabled,false);assert.match(document.querySelector('#notice').textContent,/fixture archive unavailable/);
 const detachedExport=document.querySelector('#funnel-export');
 document.querySelector('.performance-pages a[href="/options/performance"]').click();await settle();
 detachedExport.click();await settle();assert.equal(state.downloads.length,1,'Navigation abort removes old route click listeners');
 assert.equal(reads().length,5);assert.equal(document.querySelector('[data-performance-group="structures"]').getAttribute('aria-pressed'),'true');
 history.pushState(null,'','/options/analysis?trade_date=2026-10-20');window.dispatchEvent(new window.PopStateEvent('popstate'));await settle();
 document.querySelector('#funnel-export').click();await settle();assert.equal(state.downloads.length,2);assert.equal(state.downloads[1],'options-funnel-2026-10-20-PAPER.json','Re-entry exports current page, not stale evidence');
 assert.equal(state.archiveCalls,2,'Navigation and export never submit archive');
 // Leaving the route cancels its listener and prevents late responses repainting another page.
 for(const outcome of ['resolve','reject']){
  document.querySelector('#archive-expired').click();await settle();const pending=state.archivePending;
  document.querySelector('.performance-pages a[href="/options/performance"]').click();await settle();
  assert.equal(pending.signal.aborted,true);const count=reads().length,notice=document.querySelector('#notice').textContent;
  if(outcome==='resolve')pending.resolve({archived:[{}],pending:[]});else pending.reject(new Error('late archive failure'));
  await settle();assert.equal(reads().length,count,'Aborted archive must not reload the new route');assert.equal(document.querySelector('#notice').textContent,notice,'Aborted archive must not overwrite the new route notice');
  history.pushState(null,'','/options/analysis?trade_date=2026-10-20');window.dispatchEvent(new window.PopStateEvent('popstate'));await settle();
 }
 // Tab visibility, focus and live reconnection cannot reload analysis data.
 const funnelReads=()=>state.calls.filter(p=>p.startsWith('/performance/funnel?')).length;
 assert.equal(document.querySelector('#refresh'),null);
 const unchanged=document.querySelector('#funnel-combinations'),before=funnelReads(),events=state.calls.filter(p=>p.startsWith('/events')).length,followers=state.follows;
 for(let i=0;i<3;i++){
  Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new window.Event('visibilitychange'));
  Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new window.Event('visibilitychange'));window.dispatchEvent(new window.Event('focus'));
  await settle();assert.equal(funnelReads(),before);assert.equal(document.querySelector('#funnel-combinations'),unchanged);
 }
 assert.equal(state.follows,followers);assert.equal(state.calls.filter(p=>p.startsWith('/events')).length,events);
 document.querySelector('[data-funnel-period="MONTH"]').click();await settle();assert.equal(funnelReads(),before+1,'Changed period reads data once');
 document.querySelector('[data-funnel-period="MONTH"]').click();await settle();assert.equal(funnelReads(),before+1,'Same period does not reload');
 // Pending initial load survives tab switching instead of being aborted/restarted.
 state.holdFunnel=true;document.querySelector('[data-funnel-shift="-1"]').click();await settle();const loading=state.funnelPending,count=funnelReads();
 Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new window.Event('visibilitychange'));
 Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new window.Event('visibilitychange'));await settle();assert.equal(loading.signal.aborted,false);assert.equal(funnelReads(),count);loading.resolve();await settle();
 // AI action updates only its own saved prose, never the financial statistics.
 const financial=document.querySelector('#funnel-combinations'),aiReads=funnelReads();
 document.querySelector('#funnel-ai-review').click();await settle();
 state.aiPending.resolve({payload:{status:'EXTERNAL_UNVERIFIED',hypotheses:[{dimension:'EXECUTION',conclusion:'已保存的新总结',recommendations:['检查发送时序']} ]}});await settle();
 assert.match(document.querySelector('#funnel-ai-content').textContent,/已保存的新总结/);assert.equal(document.querySelector('#funnel-combinations'),financial);assert.equal(funnelReads(),aiReads);assert.match(document.querySelector('#notice').textContent,/AI 复盘已生成/);
 // Late AI completion is owned by its original route, including same-URL reentry.
 for(const destination of ['/options/performance',location.pathname+location.search])for(const outcome of ['resolve','reject']){
  document.querySelector('#funnel-ai-review').click();await settle();const operation=state.aiPending;
  history.pushState(null,'',destination);window.dispatchEvent(new window.PopStateEvent('popstate'));await settle();assert.equal(operation.signal.aborted,true);const current=document.querySelector('#notice').textContent,n=funnelReads();
  if(outcome==='resolve')operation.resolve({payload:{status:'EXTERNAL_UNVERIFIED',hypotheses:[]}});else operation.reject(new Error('late AI failure'));
  await settle();assert.equal(document.querySelector('#notice').textContent,current);assert.equal(funnelReads(),n);
  history.pushState(null,'','/options/analysis?trade_date=2026-10-20');window.dispatchEvent(new window.PopStateEvent('popstate'));await settle();
 }
 // Direct workspace history links retain basket identity and LIVE/PAPER scope.
 history.pushState(null,'','/options/performance?view=rounds&basket_id=b&environment=LIVE');window.dispatchEvent(new window.PopStateEvent('popstate'));await settle();
 let scoped=new URLSearchParams(reads().at(-1).split('?')[1]);assert.equal(scoped.get('basket_id'),'b');assert.equal(scoped.get('view'),'rounds');assert.equal(scoped.get('environment'),'LIVE');assert.equal(scoped.get('include_position_legs'),'true');assert.ok(document.querySelector('[data-performance-scope]'));assert.match(document.querySelector('thead').textContent,/交易组合 \/ 轮次/);
 const from=document.querySelector('[name=from_date]');from.value='2026-10-10';from.dispatchEvent(new window.Event('change',{bubbles:true}));await settle();scoped=new URLSearchParams(reads().at(-1).split('?')[1]);assert.equal(scoped.get('basket_id'),'b');assert.equal(scoped.get('view'),'rounds');assert.equal(scoped.get('from_date'),'2026-10-10');
 document.querySelector('[data-performance-group=structures]').click();await settle();scoped=new URLSearchParams(reads().at(-1).split('?')[1]);assert.equal(scoped.get('basket_id'),'b','Grouping cannot silently widen the selected combination');assert.equal(scoped.get('environment'),'LIVE');
 document.querySelector('[data-performance-scope] a[href^="/options/performance"]').click();await settle();scoped=new URLSearchParams(reads().at(-1).split('?')[1]);assert.equal(scoped.has('basket_id'),false,'The explicit all-combinations link clears the basket scope');assert.equal(scoped.get('environment'),'LIVE');assert.equal(scoped.get('from_date'),'2026-10-10');
 URL.createObjectURL=originalCreate;URL.revokeObjectURL=originalRevoke;
 dom.window.close();require('node:fs').rmSync(outfile,{force:true});console.log('PASS real performance route defaults, algorithm preservation, groups, immediate filter query, no redundant query, stale-response guard, no polling; funnel export, archive success/failure/repeated clicks and navigation cleanup; no analysis focus/visibility/feed refresh, filter-only reads, pending load survives tab switching, AI section update and late-response ownership.');
})().catch(error=>{console.error(error);process.exitCode=1;});
