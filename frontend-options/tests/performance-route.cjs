// Real route/navigation with isolated read-only service boundaries.
const assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules'),{JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="app"></div>',{url:'http://localhost/options/performance?view=templates&template_id=T01&account_id=obsolete',pretendToBeVisual:true});
 Object.assign(global,{window:dom.window,document:dom.window.document,location:dom.window.location,history:dom.window.history,HTMLElement:dom.window.HTMLElement,AbortController:dom.window.AbortController});dom.window.scrollTo=()=>{};
 global.__performanceRoute={calls:[],pending:null};
 const mocks={
 './api':`export class ApiError extends Error{};export class StreamTransportError extends Error{};export const restoreSession=async()=>"fixture";export const sessionToken=()=>"fixture";export const sessionSubject=()=>"owner";export const subscribeSession=()=>()=>{};export const downloadCsv=()=>{};export const downloadPerformance=()=>{};export const downloadDiagnostics=()=>{};export const watchStream=()=>{};export const watch=()=>{};export async function request(path,signal,body){if(body!==undefined)throw Error('No writes');globalThis.__performanceRoute.calls.push(path);if(path.startsWith('/events'))return {projection_revision:1};if(path.startsWith('/performance/funnel?')){const q=new URLSearchParams(path.split('?')[1]);return {trade_date:q.get('trade_date'),environment:'PAPER',scope_id:'daily',items:[],stages:[],categories:[]};}if(path.startsWith('/performance?')){const q=new URLSearchParams(path.split('?')[1]);const result={items:[{basket_id:'b',basket_name:q.get('underlying')||'SPY basket',strategy_template_id:'LONG_CALL',strategy_template_name:'买入看涨',closed_rounds:1,net_pnl:'2.345678',fees_cash:'0.1'}],summary:{closed_rounds:1},view:q.get('view'),filters:Object.fromEntries(q),environment:q.get('environment')||'PAPER',strategy_templates:[{id:'LONG_CALL',name:'买入看涨'}],trading_algorithms:[{id:'T01',name:'T01 · 定价'}]};if(q.get('underlying')==='QQQ')return new Promise(resolve=>globalThis.__performanceRoute.pending=()=>resolve(result));return result;}throw Error('Unexpected '+path)};`,
 './workspace-navigation':`export const bindWorkspaceNavigation=()=>{};export const invalidateWorkspaceNavigation=()=>{};`,
 './workspace-chrome':`export const bindWorkspaceChrome=()=>{};`,
 './event-sync':`export const followEvents=()=>{};`,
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
 document.querySelector('.performance-pages a[href="/options/analysis"]').click();await settle();
 const funnelRead=global.__performanceRoute.calls.find(path=>path.startsWith('/performance/funnel?'));
 assert.ok(funnelRead,'Performance navigation must retain the separate funnel route');
 const funnelQuery=new URLSearchParams(funnelRead.split('?')[1]);assert.match(funnelQuery.get('trade_date'),/^\d{4}-\d{2}-\d{2}$/);assert.equal(funnelQuery.has('executed_only'),false,'Grouped report defaults must not alter the funnel query');
 assert.equal(document.querySelector('.performance-pages [aria-current="page"]').getAttribute('href'),'/options/analysis');
 assert.equal(document.querySelector('#funnel-export')!==null,true);assert.equal(document.querySelector('[data-performance-group]'),null);
 document.querySelector('.performance-pages a[href="/options/performance"]').click();await settle();
 assert.equal(reads().length,5);assert.equal(document.querySelector('[data-performance-group="structures"]').getAttribute('aria-pressed'),'true');
 dom.window.close();require('node:fs').rmSync(outfile,{force:true});console.log('PASS real performance route defaults, algorithm preservation, groups, immediate filter query, no redundant query, stale-response guard, no polling.');
})().catch(error=>{console.error(error);process.exitCode=1;});
