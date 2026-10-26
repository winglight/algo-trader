// Exercise the real main route and round event repaint; all service boundaries are isolated.
const assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules'),{JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="app"></div>',{url:'http://localhost:5173/options/rounds/frozen',pretendToBeVisual:true});
 Object.assign(global,{window:dom.window,document:dom.window.document,location:dom.window.location,history:dom.window.history,HTMLElement:dom.window.HTMLElement,AbortController:dom.window.AbortController});dom.window.scrollTo=()=>{};
 global.__legRoute={calls:[],feed:null};
 const mocks={
 './api':`export class ApiError extends Error{};export class StreamTransportError extends Error{};export const restoreSession=async()=>"fixture";export const sessionToken=()=>"fixture";export const sessionSubject=()=>"owner";export const subscribeSession=()=>()=>{};export const downloadCsv=()=>{};export const downloadPerformance=()=>{};export const downloadDiagnostics=()=>{};export const watchStream=()=>{};export const watch=()=>{};export async function request(path,signal,body){if(body!==undefined)throw Error('No writes');globalThis.__legRoute.calls.push(path);if(path.startsWith('/events'))return {projection_revision:1};if(path.startsWith('/rounds?'))return {items:[{round_id:'frozen',underlying:'SPY',groups:99,protection:{actual_legs:[{signed_contracts:2}]}}],projection_revision:1};if(path==='/rounds/frozen')return {round_id:'frozen',basket_id:'basket',round_no:2,state:'OPEN_ACCEPTED',resource_version:1,entry_request:{context:{},spec:{groups:99,legs:[{leg_id:'a',ratio:1},{leg_id:'b',ratio:-2},{leg_id:'c',ratio:1}]}},draft:{spec:{legs:[{}]}},protection:{session:{actual_legs:[]}}};if(path==='/baskets/basket')return {basket_id:'basket',status:'DRAFT',origin:{selection:{name:'Selected basket'}},draft:{spec:{plan_version:2,legs:[{leg_id:'one'},{leg_id:'two'}]}},plan:{version:1,spec:{legs:[{},{},{}]}},execution_target:{}};throw Error('Unexpected '+path)};`,
 './workspace-navigation':`export const bindWorkspaceNavigation=()=>{};export const invalidateWorkspaceNavigation=()=>{};`,
 './workspace-chrome':`export const bindWorkspaceChrome=()=>{};`,
 './event-sync':`export const followVisibleEvents=options=>{globalThis.__legRoute.feed=options;};`,
 './execution-panel':`export const executionPanel=()=>'<section id="execution-panel"></section>';export const bindExecutionPanel=()=>{};`,
 './round-actions':`export const roundActions=()=>'';export const bindRoundActions=()=>{};`,
 './workspace-frame':`export const workspaceGuide=()=>'<dialog id="workspace-guide"></dialog>';export const bindWorkspaceFrame=()=>{};export const panelHead=()=>'';export const workspaceSummary=()=>'';export const workspaceFooter=()=>'';export const workspaceOrigin=()=>'';`,
 './plan-actions':`export const planActions=()=>'';export const bindPlanActions=()=>{};`,
 };
 const outfile=path.join(os.tmpdir(),'ati-leg-live-'+process.pid+'.cjs');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/main.ts')],bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile,plugins:[{name:'isolated-boundaries',setup(build){build.onResolve({filter:/^\.\//},args=>mocks[args.path]?{path:args.path,namespace:'mock'}:undefined);build.onLoad({filter:/.*/,namespace:'mock'},args=>({contents:mocks[args.path]}));}}]});
 require(outfile);const settle=async()=>{for(let i=0;i<8;i++)await new Promise(r=>setImmediate(r));};await settle();
 const label=selector=>document.querySelector(selector+' .option-leg-icons')?.getAttribute('aria-label');
 assert.equal(label('#content'),'期权腿数待确认','List cannot derive structure from actual position quantities');
 assert.equal(label('#round-live-summary'),'3 条期权腿');
 global.__legRoute.feed.event({event_type:'round.state',payload:{round_id:'frozen',resource_version:2,state:'PROTECTED',protection:{status:'ARMED',actual_legs:[{leg_id:'b',signed_contracts:-1}]}}},2);
 assert.equal(label('#round-live-summary'),'3 条期权腿','Partial fills and live repaint must retain frozen entry legs');
 assert.equal(document.querySelectorAll('#round-live-summary .option-leg-icons').length,1);
 assert.equal(document.querySelectorAll('#round-live-positions .option-leg-icons').length,0,'Actual contract rows are not combination headers');
 assert.equal(global.__legRoute.calls.length,3,'Event icon repaint never reads details');
 document.querySelector('#close-detail').click();assert.equal(document.querySelector('#detail').hidden,true);assert.equal(label('#content'),'期权腿数待确认');
 document.querySelector('[data-detail="frozen"]').click();await settle();assert.equal(label('#round-live-summary'),'3 条期权腿');
 history.pushState(null,'','/options/baskets/basket');window.dispatchEvent(new dom.window.PopStateEvent('popstate'));await settle();
 assert.equal(document.querySelector('.workspace-pagehead'),null);assert.equal(label('#page-title'),'2 条期权腿');
 assert.equal(document.querySelector('#page-title').childNodes[0].textContent,'Selected basket');
 assert.equal(document.querySelectorAll('#page-title .option-leg-icons').length,1);
 assert.ok(document.querySelector('.topbar #close-detail'));assert.equal(document.querySelector('main h1'),null);assert.equal(global.__legRoute.calls.length,6,'Navigation only uses the established event-head and object reads');
 dom.window.close();require('node:fs').rmSync(outfile,{force:true});console.log('PASS real main round list/detail/repaint/close/reopen and basket title/breadcrumb; frozen legs stay intact with partial fills and no added requests.');
})().catch(error=>{console.error(error);process.exitCode=1;});
