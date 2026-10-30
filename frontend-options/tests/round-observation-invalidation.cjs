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
 const file=path.join(os.tmpdir(),'ati-round-observation-'+process.pid+'.cjs');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/main.ts')],bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile:file,plugins:[{name:'services',setup(b){b.onResolve({filter:/^\.\//},a=>mocks[a.path]?{path:a.path,namespace:'mock'}:undefined);b.onLoad({filter:/.*/,namespace:'mock'},a=>({contents:mocks[a.path]}));}}]});
 require(file);const settle=async()=>{for(let i=0;i<10;i++)await new Promise(r=>setImmediate(r));};await settle();
 const state=__libraryLive,sidebarReads=()=>state.calls.filter(c=>c.path==='/baskets?limit=20').length;
 let positions=0,lifecycle=0;const panel=document.querySelector('#detail');panel.addEventListener('position-facts-updated',()=>positions++);panel.addEventListener('workspace-lifecycle-invalidated',()=>lifecycle++);
 for(let n=0;n<30;n++){state.events.event({event_type:'round.state',aggregate_id:'round',payload:{round_id:'round',state:'OPEN',resource_version:n+1,local_observation:{observed_at:n},protection:{status:'ACTIVE',actual_legs:[],lease_expires_at:n,resource_version:n,highwater_value:n}}},n+2);await settle();}
 assert.equal(sidebarReads(),1,'Observation clocks/leases do not refetch the sidebar');assert.equal(positions,1,'Observation-only updates do not reread performance');assert.equal(lifecycle,1);
 state.events.event({event_type:'round.state',payload:{round_id:'round',state:'OPEN',protection:{status:'ACTIVE',actual_legs:[{quantity:1}]}}},40);await settle();assert.equal(positions,2,'Actual position change is not dropped');assert.equal(sidebarReads(),1);
 state.events.event({event_type:'round.state',payload:{round_id:'round',state:'CLOSED',protection:{status:'CLOSED',actual_legs:[]}}},41);await settle();assert.equal(sidebarReads(),2);assert.equal(lifecycle,2);
 state.events.event({event_type:'round.state',payload:{round_id:'preparing',state:'PREPARING',reasons:[]}},42);await settle();const beforeReason=sidebarReads();
 for(let n=0;n<20;n++){state.events.event({event_type:'round.state',payload:{round_id:'preparing',state:'PREPARING',reasons:['FEE_ESTIMATE_UNAVAILABLE'],local_observation:{at:n}}},43+n);await settle();}assert.equal(sidebarReads(),beforeReason+1,'A same-state business reason refreshes once, repeated reason does not storm');
 state.events.event({event_type:'performance.updated',payload:{round_id:'round'}},42);await settle();assert.equal(positions,5,'Late fee/performance projection remains live');
 dom.window.close();fs.rmSync(file);console.log('PASS actual main event dispatch suppresses 30 observation-only refreshes while keeping lifecycle, positions and late fees live.');
})().catch(e=>{console.error(e);process.exitCode=1;global.window?.close();});
