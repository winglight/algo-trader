const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules',{JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="app"></div>',{url:'http://localhost:5173/options/baskets/basket-1',pretendToBeVisual:true});
 Object.assign(global,{window:dom.window,document:dom.window.document,location:dom.window.location,history:dom.window.history,HTMLElement:dom.window.HTMLElement,AbortController:dom.window.AbortController});
 dom.window.scrollTo=()=>{};dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;};
 const state=global.__navigation={calls:[],subject:'owner',failSession:false,status:'DRAFT',pending:{},defer:new Set()};
 const mocks={
 './api':`export class ApiError extends Error{};export class StreamTransportError extends Error{};export const sessionToken=()=>"token";export const restoreSession=async()=>{if(globalThis.__navigation.failSession)throw Error('Session unavailable');return "token"};const sessionListeners=new Set();export const subscribeSession=fn=>{sessionListeners.add(fn);globalThis.__navigation.sessionChanged=()=>{for(const listener of [...sessionListeners])listener()};return ()=>sessionListeners.delete(fn)};export const sessionSubject=()=>globalThis.__navigation.subject;export async function request(url,signal,body){const s=globalThis.__navigation;s.calls.push({url,body,signal});if(url.startsWith('/events'))return {projection_revision:0};if(url.startsWith('/baskets?') && s.failList)throw Error('List unavailable');if(url.startsWith('/baskets?'))return {items:Array.from({length:20},(_,i)=>({basket_id:'basket-'+(i+1),underlying:'SPY',structure:'LONG_CALL',status:s.status,leg_summary:[]})),next_cursor:'more'};if(url.startsWith('/baskets/')){const id=url.split('/').pop(),item={basket_id:id,resource_version:1,status:'DRAFT',projection_revision:42};if(s.defer.has(id))return new Promise(resolve=>{s.pending[id]=()=>resolve(item)});return item}throw Error('Unexpected read '+url)};export const watchStream=()=>{throw Error('No market subscription')};export const watch=watchStream;export const downloadCsv=watchStream;export const downloadPerformance=watchStream;export const downloadDiagnostics=watchStream;`,
 './workspace-frame':`export {workspaceGuide} from '${path.resolve(__dirname,'../src/workspace-guide')}';export const bindWorkspaceFrame=()=>{};export const panelHead=()=>'';export const workspaceSummary=()=>'';export const workspaceFooter=()=>'';export const workspaceOrigin=()=>'';`,
 './plan-actions':`export const planActions=item=>'<p data-basket-detail>'+item.basket_id+'</p>';export const bindPlanActions=()=>{};`,
 './workspace-model':`export const workspaceExecutionTarget=()=>({});export const workspaceAccountLabel=()=>'';export const basketPerformanceQuery=()=>'';export const savedPlanInputs=()=>({});export const workspaceSpec=()=>({plan_version:1});export const workspaceName=()=>"SPY basket";`,
 './event-sync':`export const followVisibleEvents=options=>{globalThis.__navigation.events=options;};`
 };
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/main.ts')],bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile:'/tmp/options-workspace-navigation.cjs',plugins:[{name:'isolated-services',setup(build){build.onResolve({filter:/^\.\//},args=>mocks[args.path]?{path:args.path,namespace:'stub'}:undefined);build.onLoad({filter:/.*/,namespace:'stub'},args=>({contents:mocks[args.path],resolveDir:path.resolve(__dirname,'../src')}));}}]});
 const settle=async()=>{for(let i=0;i<8;i++)await new Promise(r=>setTimeout(r,0));};
 require('/tmp/options-workspace-navigation.cjs');await settle();
 const sidebar=document.querySelector('.sidebar'),nav=sidebar.querySelector('nav'),link=id=>sidebar.querySelector(`a[href="/options/baskets/${id}"]`),first=link('basket-1'),lower=link('basket-18');
 const toggle=sidebar.querySelector('[data-sidebar-toggle]');
 assert.doesNotMatch(sidebar.textContent,/第二阶段/);
 assert.equal(sidebar.querySelectorAll('a[href="/options/notifications"]').length,0,'Removed notification entry stays absent; unified audit remains available');
 assert.equal(toggle.getAttribute('aria-expanded'),'true');toggle.click();
 assert.equal(toggle.getAttribute('aria-expanded'),'false');assert.ok(document.querySelector('.layout').classList.contains('sidebar-collapsed'));
 assert.equal(toggle.getAttribute('aria-controls'),sidebar.id);
 assert.equal(document.querySelector('[data-basket-detail]').textContent,'basket-1');
 nav.scrollTop=640;sidebar.scrollTop=90;lower.focus({preventScroll:true});lower.click();await settle();
 assert.equal(toggle.getAttribute('aria-expanded'),'false','collapse survives navigation');
 assert.equal(document.querySelector('.sidebar'),sidebar,'switching a basket must retain the sidebar DOM');
 assert.equal(link('basket-18'),lower,'unchanged summaries must retain the original links');
 assert.equal(document.activeElement,lower);assert.equal(nav.scrollTop,640);assert.equal(sidebar.scrollTop,90);
 assert.equal(lower.getAttribute('aria-current'),'page');assert.equal(first.hasAttribute('aria-current'),false);
 assert.equal(document.querySelector('[data-basket-detail]').textContent,'basket-18');
 assert.equal(state.calls.filter(call=>call.url.startsWith('/baskets?')).length,1,'cached sidebar must not refetch on each selection');
 assert.equal(state.calls.filter(call=>call.url.startsWith('/events?')).length,0,'Detail navigation uses the cursor in each basket response without event-head reads');assert.equal(state.events.cursor(),42);
 // An older, slower detail may not replace the most recent selection.
 state.defer.add('basket-2');link('basket-2').click();await settle();link('basket-3').click();await settle();state.pending['basket-2']();await settle();
 assert.equal(document.querySelector('[data-basket-detail]').textContent,'basket-3');assert.equal(link('basket-3').getAttribute('aria-current'),'page');
 state.defer.clear();history.back();await settle();assert.equal(document.querySelector('[data-basket-detail]').textContent,'basket-2');history.forward();await settle();assert.equal(document.querySelector('[data-basket-detail]').textContent,'basket-3');
 assert.equal(document.querySelector('.sidebar'),sidebar);assert.equal(nav.scrollTop,640);
 // Updated summaries render real state without jumping either scroll owner.
 state.events.event({event_type:'basket.state',payload:{}},1);await settle();assert.equal(link('basket-18'),lower,'unchanged refreshed summaries retain their links');
 state.status='READY';link('basket-18').focus({preventScroll:true});state.events.event({event_type:'basket.state',payload:{basket_id:'basket-18',status:'READY'}},1);await settle();
 assert.match(sidebar.textContent,/已确认/);assert.equal(nav.scrollTop,640);assert.equal(sidebar.scrollTop,90);assert.equal(document.activeElement,link('basket-18'));assert.equal(link('basket-3').getAttribute('aria-current'),'page');
 assert.equal(document.querySelectorAll('.workspace-top-controls').length,1);assert.equal(document.querySelectorAll('#workspace-guide').length,1);assert.equal(document.querySelectorAll('.workspace-notifications').length,0);
 // Route selection changes immediately even when the library read fails.
 state.failList=true;sidebar.querySelector('nav > a[href="/options/baskets"]').click();assert.equal(sidebar.querySelectorAll('.sideworkspace[aria-current]').length,0);await settle();assert.equal(sidebar.querySelectorAll('.sideworkspace[aria-current]').length,0);assert.match(document.querySelector('#content').textContent,/List unavailable/);
 state.failList=false;link('basket-3').click();await settle();assert.equal(link('basket-3').getAttribute('aria-current'),'page');
 toggle.click();assert.equal(toggle.getAttribute('aria-expanded'),'true');toggle.click();toggle.click();assert.equal(toggle.getAttribute('aria-expanded'),'true','repeated route binds must not duplicate handlers');
 // A new principal must never retain the old owner's names after failed auth.
 state.subject='other-owner';state.failSession=true;state.sessionChanged();await settle();
 assert.equal(sidebar.querySelectorAll('.sideworkspace').length,0);assert.doesNotMatch(sidebar.textContent,/SPY basket/);
 assert.ok(state.calls.every(call=>call.body===undefined),'navigation may only read, never send trading commands');
 dom.window.close();console.log('PASS actual route preserves sidebar nodes, both scroll owners, focus, cache, history and latest detail; refresh and subject changes remain isolated.');
})().catch(error=>{console.error(error);global.window?.close();process.exitCode=1});

