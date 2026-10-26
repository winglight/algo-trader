const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules',{JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="app"></div>',{url:'http://localhost:5173/options/baskets/owned?intent=archive',pretendToBeVisual:true});
 Object.assign(global,{window:dom.window,document:dom.window.document,location:dom.window.location,history:dom.window.history,HTMLElement:dom.window.HTMLElement,AbortController:dom.window.AbortController});dom.window.scrollTo=()=>{};dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;this.dispatchEvent(new dom.window.Event('close'));};
 global.__intent={frames:0,events:0,calls:[]};
 const mocks={
 './api':`export class ApiError extends Error{};export class StreamTransportError extends Error{};export const sessionToken=()=>"token";export const restoreSession=async()=>"token";export const subscribeSession=()=>()=>{};export const sessionSubject=()=>"owner";export async function request(url,signal,body){globalThis.__intent.calls.push({url,body});if(url.startsWith('/events'))return {projection_revision:0};if(url==='/baskets/owned')return {basket_id:'owned',resource_version:1,status:'ARCHIVED',execution_target:{environment:'PAPER'},plan:{version:2,content_hash:'retained-hash',spec:{groups:1}},draft:{spec:{groups:99}},plan_reference_snapshot:{retained:true}};if(url.startsWith('/baskets?'))return {items:[],counts:{},projection_revision:0};throw Error('Unexpected read '+url)};export const watchStream=()=>{throw Error('No market subscription')};export const watch=watchStream;export const downloadCsv=watchStream;export const downloadPerformance=watchStream;export const downloadDiagnostics=watchStream;`,
 './workspace-frame':`export const workspaceGuide=()=>'<dialog id="workspace-guide"></dialog>';export const bindWorkspaceFrame=()=>{globalThis.__intent.frames++;throw Error('Archive intent must not bind market/facts/timeline')};export const panelHead=()=>'';export const workspaceSummary=()=>'';export const workspaceFooter=()=>'';export const workspaceOrigin=()=>'';`,
 './plan-actions':`export const planActions=()=>{throw Error('Archive never renders trading editor')};export const bindPlanActions=()=>{throw Error('Archive never binds trading actions')};`,
 './workspace-model':`export const savedPlanInputs=()=>({});export const workspaceSpec=()=>({legs:[],plan_version:1});export const workspaceName=()=>"Owned basket";`,
 './workspace-navigation':`export const bindWorkspaceNavigation=()=>{};export const invalidateWorkspaceNavigation=()=>{};`,
 './workspace-chrome':`export const bindWorkspaceChrome=()=>{};`,
 './event-sync':`export const followVisibleEvents=()=>{globalThis.__intent.events++;};`
 };
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/main.ts')],bundle:true,platform:'node',format:'cjs',loader:{'.css':'empty'},outfile:'/tmp/options-archive-intent.cjs',plugins:[{name:'isolated-services',setup(build){build.onResolve({filter:/^\.\//},args=>mocks[args.path]?{path:args.path,namespace:'stub'}:undefined);build.onLoad({filter:/.*/,namespace:'stub'},args=>({contents:mocks[args.path]}));}}]});
 require('/tmp/options-archive-intent.cjs');for(let i=0;i<8;i++)await new Promise(r=>setTimeout(r,0));
 assert.equal(document.querySelector('#archive-preview-dialog')?.open,false);
 assert.equal(global.__intent.frames,0);assert.equal(global.__intent.events,0);
 assert.ok(global.__intent.calls.some(call=>call.url==='/baskets/owned'));
 assert.ok(global.__intent.calls.every(call=>call.body===undefined));
 assert.ok(global.__intent.calls.every(call=>!call.url.includes('/market')));
 document.querySelector('#archive-preview-open').click();
 const dialog=document.querySelector('#archive-preview-dialog');assert.equal(dialog.open,true);
 assert.match(dialog.textContent,/v2/);assert.match(dialog.textContent,/retained-hash/);
 assert.doesNotMatch(dialog.textContent,/99/);
 assert.equal(document.querySelector('#preferences'),null);
 const count=global.__intent.calls.length;
 document.querySelector('[data-close-preview]').click();assert.equal(dialog.open,false);
 assert.equal(global.__intent.calls.length,count);
 assert.equal(document.activeElement.id,'archive-preview-open');
 document.querySelector('#close-detail').click();for(let i=0;i<8;i++)await new Promise(r=>setTimeout(r,0));
 assert.equal(location.pathname,'/options/baskets');assert.equal(location.search,'?status=ARCHIVED');
 assert.equal(global.__intent.frames,0);dom.window.close();
 console.log('PASS actual archive route opens frozen snapshot, skips editor/market/events, closes and returns without commands.');
})().catch(error=>{console.error(error);process.exitCode=1});
