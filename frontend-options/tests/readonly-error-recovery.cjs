const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules',{JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
const source=path.resolve(__dirname,'../src'),wait=()=>new Promise(resolve=>setTimeout(resolve,0));
const esc=value=>String(value??'—').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
function environment(url,html='<div id="app"></div>'){
 const dom=new JSDOM(html,{url,pretendToBeVisual:true});
 for(const key of ['window','document','location','history','HTMLElement','AbortController','FormData'])global[key]=key==='window'?dom.window:dom.window[key];
 dom.window.scrollTo=()=>{};dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;this.dispatchEvent(new dom.window.Event('close'));};return dom;
}
(async()=>{
 const mocks={
 './api':`export class ApiError extends Error{constructor(code,message,status){super(message);this.code=code;this.status=status}};export class StreamTransportError extends ApiError{};export const sessionToken=()=>"token";export const restoreSession=async()=>"token";export const subscribeSession=()=>()=>{};export const sessionSubject=()=>"owner";export async function request(url,signal,body){globalThis.__failure.calls.push({url,body});if(url.startsWith('/events'))return {projection_revision:0};if(globalThis.__failure.reject)throw new ApiError(globalThis.__failure.code,'<blocked>',globalThis.__failure.status);return {view:'templates',environment:'PAPER',summary:{},filters:{},items:[],projection_revision:0};};export function watchStream(){throw Error('No native subscription')};export const watch=watchStream;export const downloadCsv=watchStream;export const downloadPerformance=watchStream;export const downloadDiagnostics=watchStream;`,
 './workspace-frame':`export const workspaceGuide=()=>'';export const bindWorkspaceFrame=()=>{throw Error('No workspace')};export const panelHead=()=>'';export const workspaceSummary=()=>'';export const workspaceFooter=()=>'';export const workspaceOrigin=()=>'';`,
 './workspace-navigation':`export const bindWorkspaceNavigation=()=>{};export const invalidateWorkspaceNavigation=()=>{};`,
 './workspace-chrome':`export const bindWorkspaceChrome=()=>{};`,
 './event-sync':`export const followVisibleEvents=()=>{};`
 };
 await esbuild.build({entryPoints:[path.join(source,'main.ts')],bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile:'/tmp/options-error-main.cjs',plugins:[{name:'isolated',setup(build){build.onResolve({filter:/^\.\//},args=>mocks[args.path]?{path:args.path,namespace:'stub'}:undefined);build.onLoad({filter:/.*/,namespace:'stub'},args=>({contents:mocks[args.path]}));}}]});
 for(const [code,status] of [['AUTH_REQUIRED',401],['OWNED_VIEW_FORBIDDEN',403],['QUERY_CURSOR_INVALID',400],['PERFORMANCE_PAGE_CHANGED',409]]){
  const dom=environment('http://localhost/options/performance?environment=PAPER&from_date=2026-10-13&sort=net_pnl&direction=desc&cursor=bad');
  global.__failure={code,status,reject:true,calls:[]};delete require.cache[require.resolve('/tmp/options-error-main.cjs')];require('/tmp/options-error-main.cjs');for(let i=0;i<8;i++)await wait();
  const host=document.querySelector('#content');assert.match(host.textContent,new RegExp(code));assert.equal(host.querySelector('blocked'),null);
  const before=global.__failure.calls.length;await wait();assert.equal(global.__failure.calls.length,before,'Errors never auto-retry or modify credentials');
  if(status===401){assert.match(host.textContent,/登录会话需要更新/);assert.equal(host.querySelector('a').getAttribute('href'),'/');}
  else if(status===403){assert.match(host.textContent,/没有读取权限/);assert.equal(host.querySelector('a[data-nav]'),null);global.__failure.reject=false;host.querySelector('#retry-list-read').click();for(let i=0;i<8;i++)await wait();assert.match(document.querySelector('#content').textContent,/暂无有成交记录/);}
  else {const link=host.querySelector('a[data-nav]');assert.ok(link);global.__failure.reject=false;link.click();for(let i=0;i<8;i++)await wait();const q=new URLSearchParams(location.search);assert.equal(q.get('cursor'),null);assert.equal(q.get('from_date'),'2026-10-13');assert.equal(q.get('sort'),'net_pnl');assert.equal(q.get('direction'),'desc');assert.equal(q.get('environment'),'PAPER');assert.match(document.querySelector('#content').textContent,/暂无有成交记录/);}
  assert.ok(global.__failure.calls.every(call=>call.body===undefined),'Recovery issues only GETs');dom.window.close();
 }
 const dom=environment('http://localhost/options/performance?environment=PAPER','<section id="content"></section><section id="detail" data-object="import"></section>');
 global.__read=async()=>{throw Error('not configured')};
 await esbuild.build({stdin:{contents:"export {ApiError} from './api';export * from './import-review';export * from './performance-page';",resolveDir:source},bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-error-controls.cjs',plugins:[{name:'read',setup(build){build.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'stub'}));build.onLoad({filter:/.*/,namespace:'stub'},()=>({contents:`export class ApiError extends Error{constructor(code,message,status){super(message);this.code=code;this.status=status}};export const request=(...args)=>globalThis.__read(...args);export function downloadCsv(){throw Error('No export')};`}));}}]});
 const ui=require('/tmp/options-error-controls.cjs'),calls=[],host=document.querySelector('#content');
 const summary={closed_rounds:1,known_net_rounds:1,winning_rounds:null,net_pnl:null,fees_cash:null,pending_closed_rounds:1,summary_complete:false};
 host.innerHTML=ui.performancePage({view:'templates',summary,environment:'PAPER',filters:{},items:[{...summary,template_id:'T01'}]},esc);
 assert.match(host.querySelector('[role=status]').textContent,/不以部分结果冒充完整合计/);assert.match(host.querySelector('tbody').textContent,/覆盖不完整/);assert.doesNotMatch(host.querySelector('.performance-summary').textContent,/null|undefined/);
 let failNext=true;global.__read=async(url,signal,body)=>{calls.push({url,body});const q=new URL(url,location.href).searchParams;if(q.has('cursor')&&failNext){failNext=false;throw new ui.ApiError('PERFORMANCE_PAGE_CHANGED','projection changed',409)}return {view:'rounds',summary:{},environment:'PAPER',items:[],next_cursor:'later',filters:{}};};
 let controller=new AbortController();ui.bindPerformanceDrill(controller.signal,esc);host.querySelector('[data-performance-drill]').click();await wait();host.querySelector('[data-performance-body]>button').click();await wait();assert.match(host.querySelector('[data-retry-performance]').textContent,/返回首批/);host.querySelector('[data-retry-performance]').click();await wait();assert.equal(new URL(calls.at(-1).url,location.href).searchParams.get('cursor'),null);controller.abort();
 const contract={contract_id:'opt_'+'a'.repeat(64),underlying:'SPY',strike:'100',right:'C',expiry:'2026-10-16'},item={import_id:'import',bundle:{selections:[{selection_id:'selection',legs:[{contract,ratio:1}]}]},review:{items:[{selection_id:'selection',status:'REVIEWED',bindings:[{canonical_id:contract.contract_id}]}]}};
 const detail=document.querySelector('#detail');detail.innerHTML=ui.importReview(item,esc);controller=new AbortController();ui.bindImportCharts(item,controller.signal,esc);
 const bar={time:'2026-10-16T14:00:00Z',open:'1',high:'2',low:'0.5',close:'1.5',volume:'10'};let response='bars';
 global.__read=async(url,signal,body)=>{calls.push({url,body});if(response==='throw')throw new ui.ApiError('DATA_UNAVAILABLE','native unavailable',503);return {bars:[bar],coverage:response==='unavailable'?'UNAVAILABLE':'PARTIAL',complete:false,next_cursor:'later',time_from:'from',time_to:'to'};};
 detail.querySelector('[data-import-chart]').click();await wait();assert.equal(detail.querySelectorAll('.native-candle').length,1);
 response='unavailable';detail.querySelector('.contract-chart-host>button').click();await wait();assert.equal(detail.querySelectorAll('.native-candle').length,0);assert.match(detail.querySelector('[role=status]').textContent,/历史不可用/);assert.equal(detail.querySelector('.contract-chart-host>button').hidden,true);
 response='bars';detail.querySelector('form').dispatchEvent(new dom.window.Event('submit',{bubbles:true,cancelable:true}));await wait();assert.equal(detail.querySelectorAll('.native-candle').length,1);
 response='throw';detail.querySelector('.contract-chart-host>button').click();await wait();assert.equal(detail.querySelectorAll('.native-candle').length,0);assert.match(detail.querySelector('[role=status]').textContent,/native unavailable/);assert.equal(detail.querySelector('.contract-chart-host>button').hidden,true);
 assert.ok(calls.every(call=>call.body===undefined));controller.abort();dom.window.close();console.log('PASS actual main401/403 and cursor recovery; modal stale cursor reset; incomplete cash unknown; history unavailable/error clears old candles; GET only.');
})().catch(error=>{console.error(error);process.exitCode=1});
