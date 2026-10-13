// Import cards belong to the explicitly opened prototype dialog.
const assert=require('node:assert/strict');
const {JSDOM}=require('/app/node_modules/jsdom');
const esbuild=require('/app/node_modules/esbuild');
(async()=>{
  const dom=new JSDOM('<div id="app"></div>',{url:'http://localhost:5173/options/inbox',pretendToBeVisual:true});
  Object.assign(global,{window:dom.window,document:dom.window.document,location:dom.window.location,history:dom.window.history,localStorage:dom.window.localStorage,sessionStorage:dom.window.sessionStorage,HTMLElement:dom.window.HTMLElement});
  localStorage.setItem('algoTrader.accessToken','isolated-user');
  dom.window.HTMLDialogElement.prototype.showModal=function(){this.setAttribute('open','');};
  dom.window.HTMLDialogElement.prototype.close=function(){this.removeAttribute('open');this.dispatchEvent(new dom.window.Event('close'));};
  const calls=[];
  global.fetch=async(url,options)=>{calls.push({url,signal:options.signal});return new Response(JSON.stringify(String(url).includes('/events?')?{projection_revision:0}:{items:[],next_cursor:null}),{status:200,headers:{'Content-Type':'application/json'}});};
  await esbuild.build({entryPoints:[require('node:path').resolve(__dirname,'../src/main.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-import-visibility.cjs',loader:{'.css':'empty'},plugins:[{name:'events',setup(build){build.onResolve({filter:/^\.\/event-sync$/},()=>({path:'events',namespace:'events'}));build.onLoad({filter:/.*/,namespace:'events'},()=>({contents:'export async function followEvents() {}',loader:'js'}));}}]});
  require('/tmp/options-import-visibility.cjs');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.filter(c=>c.url.includes('/cloud-selections')).length,0,'Hidden import dialog must not fetch Cloud cards');
  document.querySelector('#open-cloud-import').click();
  await new Promise(resolve=>setImmediate(resolve));
  const first=calls.find(c=>c.url.includes('/cloud-selections'));
  assert.ok(first);assert.ok(document.querySelector('dialog[open]'));
  document.querySelector('#close-cloud-import').click();
  assert.equal(first.signal.aborted,true,'Closing dialog aborts its read');
  assert.equal(document.querySelector('dialog[open]'),null);
  document.querySelector('#open-cloud-import').click();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.filter(c=>c.url.includes('/cloud-selections')).length,2,'Reopening performs one current visible read');
  document.querySelector('#close-cloud-import').click();dom.window.close();
  process.stdout.write('PASS: import cards read only in visible dialog; closing aborts; reopening reads once.\n');
})().catch(error=>{process.stderr.write(String(error.stack)+'\n');process.exitCode=1;});
