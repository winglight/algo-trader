// Exercise the real router: bounded summary queries, lazy detail/health reads and legacy deep links.
const assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os'),fs=require('node:fs');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="app"></div>',{url:'http://localhost/options/audit',pretendToBeVisual:true});
 Object.assign(global,{window:dom.window,document:dom.window.document,location:dom.window.location,history:dom.window.history,HTMLElement:dom.window.HTMLElement,FormData:dom.window.FormData,AbortController:dom.window.AbortController});
 dom.window.scrollTo=()=>{};
 global.__auditRoute={calls:[],pending:null,hold:false};
 const mocks={
 './api':`export class ApiError extends Error{};export class StreamTransportError extends Error{};export const restoreSession=async()=>"fixture";export const sessionToken=()=>"fixture";export const sessionSubject=()=>"owner";export const subscribeSession=()=>()=>{};export const downloadCsv=()=>{};export const downloadPerformance=()=>{};export const downloadDiagnostics=()=>{};export const watchStream=()=>{};export const watch=()=>{};export async function request(path,signal,body){
 const state=globalThis.__auditRoute;state.calls.push(path);if(body!==undefined)throw Error('Unexpected write '+path);
 if(path.startsWith('/events'))return {projection_revision:1};
 if(path.startsWith('/audit?')){const q=new URLSearchParams(path.split('?')[1]);const page={items:Array.from({length:10},(_,index)=>({sequence:index+1,event_type:'round.state',event_label:'轮次状态变化',event_time:'2026-10-24T02:00:00Z',severity:'ERROR',severity_label:'异常',summary:'保护状态需要核对',basket_id:'basket-hidden',basket_name:q.get('cursor')?'第二页组合':'SPY 日内价差',strategy_template_name:'看涨借记价差',round_id:'round-hidden',round_no:2})),next_cursor:q.get('cursor')?null:'page-two',as_of:'2026-10-24T02:00:00Z'};if(state.hold){state.hold=false;return new Promise(resolve=>state.pending=()=>resolve(page));}return page;}
 if(path.startsWith('/audit/'))return {sequence:1,summary:{event_label:'轮次状态变化',severity:'ERROR',basket_name:'SPY 日内价差',strategy_template_name:'看涨借记价差',basket_id:'basket-hidden',round_id:'round-hidden'},event:{event_type:'round.state',aggregate_type:'ExecutionRound',aggregate_id:'round-hidden',payload:{state:'BLOCKED'}},diagnostics:{stack_available:true,stack_traces:[{label:'交易执行异常',stack:'Traceback (most recent call last):\\nRuntimeError: fixture failure'}]}};
 if(path.startsWith('/operations/health'))return {workers:{trading:{state:'CYCLE_COMPLETED'}},controls:{pending_count:0},research_outbox:[],round_states:{CLOSED:2},dependencies:[],database_status:'READABLE'};
 if(path==='/rounds/round-hidden')return {round_id:'round-hidden',basket_id:'basket-hidden',state:'CLOSED',entry_request:{context:{},spec:{legs:[]}},performance:{outcome:'NO_TRADE'}};
 if(path==='/baskets/basket-hidden/calendar')return {items:[],calendar:{},basket_id:'basket-hidden'};
 throw Error('Unexpected read '+path);
 };`,
 './workspace-navigation':`export const bindWorkspaceNavigation=()=>{};export const invalidateWorkspaceNavigation=()=>{};`,
 './workspace-chrome':`export const bindWorkspaceChrome=()=>{};`,
 './event-sync':`export const followVisibleEvents=()=>{};`,
 './execution-panel':`export const executionPanel=()=>'<section>委托与成交</section>';export const bindExecutionPanel=()=>{};`,
 './workspace-frame':`export const workspaceGuide=()=>'<dialog id="workspace-guide"></dialog>';export const bindWorkspaceFrame=()=>{};export const panelHead=()=>'';export const workspaceSummary=()=>'';export const workspaceFooter=()=>'';export const workspaceOrigin=()=>'';`,
 };
 const outfile=path.join(os.tmpdir(),'ati-audit-route-'+process.pid+'.cjs');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/main.ts')],bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile,plugins:[{name:'isolated-boundaries',setup(build){build.onResolve({filter:/^\.\//},args=>mocks[args.path]?{path:args.path,namespace:'mock'}:undefined);build.onLoad({filter:/.*/,namespace:'mock'},args=>({contents:mocks[args.path]}));}}]});
 require(outfile);
 const settle=async()=>{for(let i=0;i<8;i++)await new Promise(r=>setImmediate(r));};
 const go=async url=>{history.pushState(null,'',url);window.dispatchEvent(new window.PopStateEvent('popstate'));await settle();};
 const state=global.__auditRoute,reads=()=>state.calls.filter(p=>p.startsWith('/audit?'));
 await settle();
 assert.equal(reads().length,1);assert.match(reads()[0],/limit=10/);assert.match(reads()[0],/sort=severity/);
 assert.equal(state.calls.length,1,'Initial Audit request is a summary only');
 assert.equal(document.querySelectorAll('#content tbody tr').length,10);
 for(const legacy of ['rounds','orders','calendar','health'])assert.equal(document.querySelector(`.sidebar nav > a[href="/options/${legacy}"]`),null);
 assert.ok(document.querySelector('.sidebar a[href="/options/audit"]'));
 assert.doesNotMatch(document.querySelector('#content').textContent,/basket-hidden|round-hidden|round\.state|对象|账户/);
 document.querySelector('#next').click();await settle();assert.match(reads().at(-1),/cursor=page-two/);assert.match(document.querySelector('#content').textContent,/第二页组合/);
 document.querySelector('#previous').click();await settle();assert.doesNotMatch(reads().at(-1),/cursor=/);
 document.querySelector('[data-detail][data-path="audit"]').click();await settle();assert.equal(state.calls.at(-1),'/audit/1');assert.match(document.querySelector('#detail').textContent,/Traceback/);
 document.querySelector('#close-detail').click();await settle();assert.equal(reads().length,3,'Returning uses the existing summary page');
 const beforeHealth=reads().length;await go('/options/audit?view=health');assert.equal(reads().length,beforeHealth);assert.equal(state.calls.at(-1),'/operations/health?include_rounds=false');assert.ok(document.querySelector('#run-preflight'));assert.ok(document.querySelector('[data-diagnostics]'));assert.equal(document.querySelector('.operations-rounds'),null);
 await go('/options/orders');assert.equal(location.pathname,'/options/audit');assert.match(reads().at(-1),/category=orders/);
 await go('/options/health');assert.equal(location.pathname,'/options/audit');assert.equal(new URLSearchParams(location.search).get('view'),'health');
 const beforeDetail=reads().length;await go('/options/audit/1?view=health');assert.equal(reads().length,beforeDetail,'Direct detail does not preload a list');assert.equal(state.calls.at(-1),'/audit/1');
 document.querySelector('#close-detail').click();await settle();assert.equal(location.pathname,'/options/audit');
 await go('/options/rounds/round-hidden');assert.equal(reads().length,beforeDetail+1);assert.equal(state.calls.at(-1),'/rounds/round-hidden');assert.ok(document.querySelector('.sidebar a[href="/options/audit"][aria-current="page"]'));
 await go('/options/calendar/basket-hidden');assert.equal(state.calls.at(-1),'/baskets/basket-hidden/calendar');
 // An old list response must never overwrite the later monitoring view.
 state.hold=true;await go('/options/audit');assert.ok(state.pending);await go('/options/audit?view=health');state.pending();await settle();assert.ok(document.querySelector('#run-preflight'));
 dom.window.close();fs.rmSync(outfile,{force:true});console.log('PASS Audit router: ten-row bounded reads, lazy detail and health, stable cursor navigation, legacy routes, direct details, stale response isolation.');
})().catch(error=>{console.error(error);process.exitCode=1;});
