const assert=require('node:assert/strict');
const path=require('node:path'),vm=require('node:vm');
const {webcrypto}=require('node:crypto');
const esbuild=require(require.resolve('esbuild',{paths:[process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../../frontend/node_modules')]}));
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const jwt=name=>`e30.${btoa(JSON.stringify({sub:name,exp:4102444800}))}.signature`;
const first=jwt('first'),second=jwt('second');
const response=(body,status=200)=>Response.json(body,{status});
const endpoint='http://localhost:5173/api/auth/refresh';
function environment(source,transport){
 const values=new Map([['algoTrader.accessToken','obsolete-token'],['algoTrader.credentials','obsolete-password']]);
 const reads=[],writes=[],removed=[],locks=[],channels=[],events=new EventTarget();let downloads=0;
 const storage={getItem(key){reads.push(key);assert.ok(!['algoTrader.accessToken','algoTrader.credentials','algoTrader.autoLogin'].includes(key),'Never read legacy secrets');return values.get(key)||null;},setItem(key,value){writes.push({key,value});assert.ok(key.startsWith('ati.options.command.')||key.startsWith('ati-browser-intent:'));values.set(key,value);},removeItem(key){removed.push(key);values.delete(key);}};
 const window={location:{origin:'http://localhost:5173'},localStorage:storage,sessionStorage:storage,addEventListener:events.addEventListener.bind(events),BroadcastChannel:class {constructor(name){this.name=name;channels.push(this);}postMessage(value){assert.ok(!JSON.stringify(value).includes('access'));}}};
 const module={exports:{}};
 const context={module,exports:module.exports,window,document:{cookie:'',createElement(){return {click(){downloads++;}};}},
  localStorage:storage,sessionStorage:storage,fetch:transport,AbortController,DOMException,Response,TextEncoder,TextDecoder,Blob,atob,btoa,crypto:webcrypto,setTimeout,clearTimeout,
  URL:class extends URL {static createObjectURL(){return 'blob:download';}static revokeObjectURL(){}},
  navigator:{locks:{async request(name,work){locks.push(name);return work();}}}};
 vm.runInNewContext(source,context);
 return {api:module.exports,reads,writes,removed,locks,values,channels,downloads:()=>downloads,
  intent(value){values.set('ati-browser-intent:'+endpoint,JSON.stringify(value));channels[0].onmessage({data:value});}};
}
(async()=>{
 const built=await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/api.ts')],bundle:true,platform:'node',format:'cjs',write:false});
 const source=built.outputFiles[0].text;
 let refreshes=0,reads=0,release;
 const env=environment(source,async(url,options)=>{
  if(url==='/api/auth/refresh'){
   refreshes++;assert.equal(options.method,'POST');assert.equal(options.credentials,'include');assert.equal(options.headers['X-ATI-CSRF'],'1');assert.equal(options.body,'{}');
   return new Promise(resolve=>{release=()=>resolve(response({access_token:first}));});
  }
  reads++;assert.equal(options.headers.Authorization,'Bearer '+first);return response({items:[]});
 });
 const a=env.api.request('/imports',new AbortController().signal),b=env.api.request('/events?limit=1',new AbortController().signal);
 await tick();assert.equal(refreshes,1);release();await Promise.all([a,b]);assert.equal(reads,2);
 assert.equal(env.api.sessionToken(),first);assert.equal(env.writes.length,0);assert.ok(env.removed.includes('algoTrader.credentials'));
 assert.deepEqual(env.locks,['ati-browser-auth:'+endpoint]);assert.equal(env.channels[0].name,'ati-browser-auth:'+endpoint);

 // A401 refreshes once, retaining the command's original idempotency key/body.
 refreshes=0;let attempts=0;const commands=[];
 const renewal=environment(source,async(url,options)=>{
  if(url==='/api/auth/refresh')return response({access_token:++refreshes===1?first:second});
  commands.push(options);return ++attempts===1?response({detail:'expired'},401):response({ok:true});
 });
 await renewal.api.request('/baskets/example/preferences',new AbortController().signal,{groups:2});
 assert.equal(refreshes,2);assert.equal(commands.length,2);assert.equal(commands[0].body,commands[1].body);
 assert.equal(commands[0].headers['Idempotency-Key'],commands[1].headers['Idempotency-Key']);
 assert.equal(commands[1].headers.Authorization,'Bearer '+second);

 // Permission failures must not rotate or discard an authenticated session.
 refreshes=0;
 const denied=environment(source,async url=>url==='/api/auth/refresh'?(refreshes++,response({access_token:first})):response({error:{code:'FORBIDDEN',message:'denied'}},403));
 await assert.rejects(denied.api.request('/imports',new AbortController().signal),error=>error.status===403);
 assert.equal(refreshes,1);assert.equal(denied.api.sessionToken(),first);

 // Transient refresh errors remain retryable, without becoming a forced login.
 let fail=true;refreshes=0;
 const unavailable=environment(source,async url=>url==='/api/auth/refresh'?(refreshes++,fail?response({},503):response({access_token:first})):response({items:[]}));
 await assert.rejects(unavailable.api.request('/imports',new AbortController().signal),error=>error.code==='AUTH_UNAVAILABLE'&&error.status===503);
 fail=false;await unavailable.api.request('/imports',new AbortController().signal);assert.equal(refreshes,2);

 // Genuine session expiry is distinguished from an already logged-in main UI.
 let missing=true;refreshes=0;
 const expired=environment(source,async url=>url==='/api/auth/refresh'?(refreshes++,missing?response({},401):response({access_token:second})):response({items:[]}));
 await assert.rejects(expired.api.request('/imports',new AbortController().signal),error=>error.code==='AUTH_REQUIRED');
 missing=false;expired.intent({type:'login',order:1,id:'new-login'});await tick();
 await expired.api.request('/imports',new AbortController().signal);assert.equal(expired.api.sessionToken(),second);

 // Main-tab logout invalidates pending recovery and prevents stale revival.
 let finish,optionReads=0;
 const logout=environment(source,async url=>url==='/api/auth/refresh'?new Promise(resolve=>{finish=()=>resolve(response({access_token:first}));}):(optionReads++,response({items:[]})));
 const pending=logout.api.request('/imports',new AbortController().signal).catch(error=>error);await tick();
 logout.intent({type:'logout',order:1,id:'main-logout'});finish();
 assert.equal((await pending).name,'AbortError');assert.equal(optionReads,0);assert.equal(logout.api.sessionToken(),null);
 await assert.rejects(logout.api.request('/imports',new AbortController().signal),error=>error.code==='AUTH_REQUIRED');

 // SSE and exports use the same recovered cookie session and bearer transport.
 refreshes=0;let streamAttempts=0,event;
 const streams=environment(source,async(url,options)=>{
  if(url==='/api/auth/refresh')return response({access_token:++refreshes===1?first:second});
  if(url.endsWith('/events')){
   if(++streamAttempts===1)return response({},401);
   assert.equal(options.headers.Authorization,'Bearer '+second);
   return new Response('id: 1\nevent: option_event\ndata: {"event_type":"test"}\n\n',{headers:{'Content-Type':'text/event-stream'}});
  }
  assert.equal(options.headers.Accept,'text/csv');assert.equal(options.headers.Authorization,'Bearer '+second);
  return new Response('id\n1\n',{headers:{'Content-Type':'text/csv'}});
 });
 await streams.api.watchStream('/events',new AbortController().signal,value=>{event=value;});assert.equal(event.event_type,'test');
 await streams.api.downloadCsv('/performance/export','report.csv',new URLSearchParams(),new AbortController().signal);
 assert.equal(streams.downloads(),1);assert.equal(refreshes,2);
 console.log('PASS shared-cookie recovery, single-flight/lock,401 command replay,403,503 retry, main login/logout races, SSE and CSV; no stored credentials.');
})().catch(error=>{console.error(error);process.exitCode=1;});
