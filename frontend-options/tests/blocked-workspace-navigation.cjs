const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules';
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div data-workspace-navigation></div>',{url:'http://localhost/options/baskets/basket'});
 Object.assign(global,{window:dom.window,document:dom.window.document,location:dom.window.location,HTMLElement:dom.window.HTMLElement});
 const mocks={
 './api':`export const sessionSubject=()=> 'owner'; export const request=()=>{throw Error('Unexpected I/O')};`,
 './workspace-model':`export const workspaceName=()=> 'QQQ 看跌借记价差';`,
 './option-leg-icons':`export const optionLegIcons=()=> ''; export const optionLegLabel=()=> '696/695P';`
 };
 const result=await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/workspace-navigation.ts')],bundle:true,platform:'node',format:'cjs',write:false,plugins:[{name:'io-only',setup(build){build.onResolve({filter:/^\.\//},args=>mocks[args.path]?{path:args.path,namespace:'stub'}:undefined);build.onLoad({filter:/.*/,namespace:'stub'},args=>({contents:mocks[args.path]}));}}]});
 const mod={exports:{}};new Function('module','exports',result.outputFiles[0].text)(mod,mod.exports);
 const render=async(status,execution_summary)=>{await mod.exports.bindWorkspaceNavigation(new AbortController().signal,x=>String(x??'').replaceAll('<','&lt;'),{items:[{basket_id:'basket',status,execution_summary,leg_summary:[{expiry:'2026-10-30'}]}],next_cursor:null});return document.querySelector('[data-workspace-navigation]');};
 let host=await render('READY',{state:'BLOCKED',reasons:['FEE_ESTIMATE_UNAVAILABLE']});
 assert.match(host.textContent,/启动受阻/);assert.doesNotMatch(host.textContent,/已确认/);assert.match(host.querySelector('a').title,/原生费用估算暂不可用；本次开仓未提交/);
 host=await render('RUNNING',{state:'PREPARING',reasons:['FEE_ESTIMATE_UNAVAILABLE']});assert.match(host.textContent,/等待费用估算/);
 host=await render('RUNNING',{state:'OPEN_REQUESTED',reasons:[]});assert.match(host.textContent,/运行中/);
 host=await render('READY',null);assert.match(host.textContent,/已确认/);
 host=await render('READY',{state:'BLOCKED',reasons:['<unsafe>']});assert.equal(host.querySelector('unsafe'),null);assert.match(host.textContent,/启动受阻/);
 dom.window.close();console.log('PASS actual sidebar distinguishes blocked, fee waiting, running, and unused confirmed plans; no trading I/O.');
})().catch(e=>{console.error(e);process.exitCode=1});
