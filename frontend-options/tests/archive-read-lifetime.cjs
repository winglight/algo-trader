const assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os'),fs=require('node:fs');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<main></main>',{pretendToBeVisual:true});
 for(const key of ['window','document','HTMLElement','AbortController','MutationObserver'])global[key]=dom.window[key];
 global.__archiveLifetime={reads:[],exports:[]};let observe;
 global.IntersectionObserver=class{constructor(callback){observe=callback}observe(){}disconnect(){}};
 const file=path.join(os.tmpdir(),'ati-archive-lifetime-'+process.pid+'.cjs');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/workspace-archive.ts')],bundle:true,platform:'node',format:'cjs',outfile:file,plugins:[{name:'api',setup(b){b.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'mock'}));b.onLoad({filter:/.*/,namespace:'mock'},()=>({contents:`export const request=(path,signal)=>new Promise(resolve=>globalThis.__archiveLifetime.reads.push({path,signal,resolve}));export const downloadCsv=(...args)=>new Promise(resolve=>globalThis.__archiveLifetime.exports.push({signal:args[3],resolve}));`}));}}]});
 const {archiveMarkup,bindWorkspaceArchive}=require(file),owner=new AbortController(),host=document.querySelector('main');
 host.innerHTML=archiveMarkup((id,title)=>'<h3>'+title+'</h3>',{basket_id:'b',execution_target:{environment:'PAPER'}});
 host.querySelector('#workspace-results').hidden=false;
 const settle=async()=>{for(let n=0;n<4;n++)await new Promise(r=>setImmediate(r));};
 const show=hidden=>{Object.defineProperty(document,'hidden',{configurable:true,value:hidden});document.dispatchEvent(new window.Event('visibilitychange'));};
 show(false);bindWorkspaceArchive(host,{basket_id:'b',execution_target:{environment:'PAPER'}},owner.signal,String);observe([{isIntersecting:true}]);await settle();
 const state=__archiveLifetime,read=state.reads[0];assert.ok(read);
 show(true);show(false);await settle();assert.equal(read.signal.aborted,false);assert.equal(state.reads.length,1,'Pending retained history survives tab switches');
 read.resolve({items:[],summary:{closed_rounds:0},as_of:'2026-10-26T11:00:00Z',environment:'PAPER',next_cursor:null});await settle();
 const exportButton=host.querySelector('#workspace-results-export');assert.equal(exportButton.disabled,false);exportButton.click();await settle();assert.equal(state.exports.length,1);
 show(true);show(false);await settle();assert.equal(state.exports[0].signal.aborted,false,'A user-requested export is owned by its route, not the visible tab');state.exports[0].resolve();await settle();assert.equal(exportButton.disabled,false);

 // Real business events update lifecycle text without replacing the workspace.
 const retainedPane=host.querySelector('#workspace-results');
 for(let n=0;n<20;n++)host.dispatchEvent(new window.Event('workspace-lifecycle-invalidated'));
 await new Promise(r=>setTimeout(r,180));await settle();
 const lifecycle=state.reads.filter(read=>read.path==='/baskets/b');assert.equal(lifecycle.length,1);
 lifecycle[0].resolve({status:'READY',plan:{version:3},current_round:null});await settle();
 assert.match(host.querySelector('[data-archive-status]').textContent,/尚未开始交易/);
 assert.equal(host.querySelector('#workspace-results'),retainedPane);
 show(true);show(false);await settle();assert.equal(state.reads.filter(read=>read.path==='/baskets/b').length,1,'focus alone cannot reload lifecycle');
 host.querySelector('#workspace-results-refresh').click();await settle();const pending=state.reads.at(-1);owner.abort();assert.equal(pending.signal.aborted,true);pending.resolve({});await settle();
 dom.window.close();fs.rmSync(file);console.log('PASS archive reads/exports survive tab switches without duplicate requests; route exit still aborts pending work.');
})().catch(e=>{console.error(e);process.exitCode=1;global.window?.close();});
