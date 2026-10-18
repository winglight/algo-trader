const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules',{JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<p id="notice"></p><button id="performance-export">导出当前明细 CSV</button>',{url:'http://localhost/options/performance?environment=PAPER&view=days&from_date=2026-10-13&cursor=old'});
 for(const key of ['window','document','location','AbortController'])global[key]=key==='window'?dom.window:dom.window[key];
 const source=path.resolve(__dirname,'../src'),calls=[];let release,attempt=0;
 global.__export=async(search,signal)=>{calls.push({query:String(search),signal});if(++attempt===1)throw Error('期权请求超时');await new Promise(resolve=>release=resolve);};
 await esbuild.build({entryPoints:[path.join(source,'performance-export.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-performance-export.cjs',plugins:[{name:'readonly-export',setup(build){build.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'stub'}));build.onLoad({filter:/.*/,namespace:'stub'},()=>({contents:'export const downloadPerformance=(...args)=>globalThis.__export(...args);'}));}}]});
 const {bindPerformanceExport}=require('/tmp/options-performance-export.cjs'),controller=new AbortController(),button=document.querySelector('button'),notice=document.querySelector('#notice'),wait=()=>new Promise(resolve=>setImmediate(resolve));
 bindPerformanceExport(controller.signal,(message,error=false)=>{notice.textContent=message;notice.className=error?'error':'';});
 button.click();await wait();assert.equal(notice.className,'error');assert.match(notice.textContent,/超时/);assert.equal(button.disabled,false);
 button.click();assert.equal(notice.className,'');assert.match(notice.textContent,/正在导出/);assert.equal(button.disabled,true);assert.equal(button.getAttribute('aria-busy'),'true');
 button.dispatchEvent(new dom.window.Event('click'));assert.equal(calls.length,2,'Busy guard prevents duplicate requests even for dispatched events');
 release();await wait();assert.equal(button.disabled,false);assert.equal(button.hasAttribute('aria-busy'),false);assert.equal(button.textContent,'导出当前明细 CSV');assert.equal(notice.className,'');assert.match(notice.textContent,/已导出/);assert.doesNotMatch(notice.textContent,/超时/);
 const query=new URLSearchParams(calls[1].query);assert.equal(query.get('cursor'),null);assert.equal(query.get('environment'),'PAPER');assert.equal(query.get('from_date'),'2026-10-13');assert.equal(query.get('view'),'days');
 button.click();assert.equal(calls.length,3);controller.abort();release();await wait();assert.match(notice.textContent,/正在导出/,'Aborted old page cannot publish success into a new page');button.dispatchEvent(new dom.window.Event('click'));assert.equal(calls.length,3);
 dom.window.close();console.log('PASS readonly export failure→retry→success clears stale error, busy guard blocks duplicates, filters retained, abort scoped to page.');
})().catch(error=>{console.error(error);process.exitCode=1;});
