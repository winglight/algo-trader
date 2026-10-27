const assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os'),fs=require('node:fs');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="app"></div>',{url:'http://localhost/options/baskets',pretendToBeVisual:true});
 for(const key of ['window','document','location','history','HTMLElement','AbortController','Event','CustomEvent','FormData','localStorage','sessionStorage'])global[key]=dom.window[key];
 dom.window.scrollTo=()=>{};dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false};
 global.__libraryLive={calls:[],status:'DRAFT',hold:false,pending:[]};
 const mocks={
 './api':`export class ApiError extends Error{};export class StreamTransportError extends ApiError{};export const restoreSession=async()=>{};export const subscribeSession=()=>()=>{};export const sessionSubject=()=> 'owner';export const downloadCsv=()=>{};export const downloadPerformance=()=>{};export const downloadDiagnostics=()=>{};export const watchStream=()=>{};export async function request(path,signal){const s=globalThis.__libraryLive;s.calls.push({path,signal});if(path.startsWith('/events'))return {projection_revision:1};if(path.startsWith('/templates'))return {items:[],next_cursor:null};if(path.startsWith('/baskets?')){const page={items:[{basket_id:'b',status:s.status,underlying:'SPY',structure:'LONG_CALL',leg_summary:[{ratio:1,strike:'500',right:'C',expiry:'2026-12-18'}]}],counts:{total:1,draft:s.status==='DRAFT'?1:0,ready:s.status==='READY'?1:0,running:0},next_cursor:null};if(s.hold&&path==='/baskets?limit=50')return new Promise(resolve=>s.pending.push({signal,resolve:()=>resolve(page)}));return page;}throw Error('Unexpected '+path);}`,
 './event-sync':`export const followVisibleEvents=options=>{globalThis.__libraryLive.events=options;};`,
 './workspace-chrome':`export const bindWorkspaceChrome=()=>{};`
 };
 const file=path.join(os.tmpdir(),'ati-library-live-'+process.pid+'.cjs');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/main.ts')],bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile:file,plugins:[{name:'services',setup(b){b.onResolve({filter:/^\.\//},a=>mocks[a.path]?{path:a.path,namespace:'mock'}:undefined);b.onLoad({filter:/.*/,namespace:'mock'},a=>({contents:mocks[a.path]}));}}]});
 require(file);const settle=async()=>{for(let i=0;i<10;i++)await new Promise(r=>setImmediate(r));};await settle();
 let control,ready=0;document.addEventListener('options-control-state',event=>control=event.detail);document.addEventListener('options-stream-ready',()=>ready++);
 __libraryLive.events.event({event_type:'control.state',payload:{control_id:'receipt1'}},2);assert.equal(control.control_id,'receipt1');__libraryLive.events.recovered('');assert.equal(ready,1);
 const s=__libraryLive,reads=()=>s.calls.filter(c=>c.path==='/baskets?limit=50').length;
 const shell=document.querySelector('.shell'),header=document.querySelector('.topbar'),content=document.querySelector('#content'),refresh=document.querySelector('#refresh');
 s.hold=true;for(let n=0;n<30;n++)s.events.event({event_type:'basket.state',payload:{basket_id:'b'}},n+2);
 await settle();assert.equal(reads(),2,'A burst has only one pending list read');assert.equal(s.pending[0].signal.aborted,false);
 assert.equal(document.querySelector('.shell'),shell);assert.equal(document.querySelector('#content'),content);assert.ok(content.querySelector('.local-basket-card'),'Keep cards visible during a background read');
 s.status='READY';s.hold=false;s.pending[0].resolve();await settle();assert.equal(reads(),3,'One catch-up read covers invalidations received in flight');
 assert.equal(document.querySelector('.topbar'),header);assert.equal(document.querySelector('#refresh'),refresh);assert.match(content.querySelector('.library-metrics').textContent,/未保存设置0已保存1/);
 content.querySelector('[data-reselect-basket]').click();const dialog=content.querySelector('dialog');assert.equal(dialog.open,true);
 s.events.event({event_type:'round.state',payload:{}},40);await settle();assert.equal(reads(),3);assert.equal(dialog.open,true,'An update cannot dismiss a dialog');dialog.close();
 s.hold=true;s.events.event({event_type:'basket.state',payload:{}},41);await settle();const late=s.pending.at(-1);
 document.querySelector('.sidebar a[href="/options/templates"]').click();await settle();assert.equal(late.signal.aborted,true);
 late.resolve();await settle();assert.equal(document.querySelector('#page-title').textContent,'本地已安装模型');assert.equal(document.querySelector('.library-metrics'),null);
 dom.window.close();fs.rmSync(file);console.log('PASS basket event bursts update only cards, preserve shell/header/dialogs, coalesce in-flight reads, and cannot repaint a later route.');
})().catch(e=>{console.error(e);process.exitCode=1;global.window?.close();});

