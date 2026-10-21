const assert=require('node:assert/strict');
const path=require('node:path');
const deps=process.env.ATI_NODE_MODULES||'/app/node_modules';
const {JSDOM}=require(require.resolve('jsdom',{paths:[deps]}));
const esbuild=require(require.resolve('esbuild',{paths:[deps]}));
(async()=>{
 const dom=new JSDOM('<button id="notifications-read-all">全部标为已读</button><div id="content"></div>',{url:'http://localhost:5173/options/notifications'});
 Object.assign(global,{window:dom.window,document:dom.window.document,localStorage:dom.window.localStorage,sessionStorage:dom.window.sessionStorage,HTMLElement:dom.window.HTMLElement});
 require('./browser-session-fixture.cjs').installSession('fixture-user');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/notifications-page.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-notifications.cjs'});
 const {notificationsPage,bindNotifications}=require('/tmp/options-notifications.cjs');
 const page={items:[{sequence:2,is_read:false,event_type:'command.start',event_time:'2026-10-18T02:00:00Z',aggregate_type:'LocalBasket',aggregate_id:'<script>',execution_target:null}],unread_only:false,unread_count:2,head_sequence:3,as_of:'2026-10-18T02:00:00Z',next_cursor:'older'};
 const esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
 document.querySelector('#content').innerHTML=notificationsPage(page,esc);
 assert.match(document.body.textContent,/本轮开始请求已受理/);
 assert.equal(document.querySelector('script'),null);
 const calls=[],errors=[];let refreshed=0,navigated='';
 global.fetch=async(url,options)=>{assert.match(url,/^\/options-api\/v1\/notifications\/(?:\d+\/read|read-all)$/);calls.push({url,body:JSON.parse(options.body)});return new Response('{}',{headers:{'Content-Type':'application/json'}});};
 const controller=new dom.window.AbortController();
 bindNotifications(page,controller.signal,()=>refreshed++,e=>errors.push(e),v=>navigated=v);
 assert.equal(calls.length,0,'Rendering notifications must not acknowledge anything or preload hidden data');
 const basket=document.querySelector('a[href^="/options/baskets/"]');assert.ok(basket);assert.equal(basket.getAttribute('href'),'/options/baskets/%3Cscript%3E');assert.ok(document.querySelector('a[href="/options/audit/2"]'),'Audit detail remains available');basket.addEventListener('click',event=>event.preventDefault());basket.click();assert.equal(calls.length,0,'Readonly basket navigation must not acknowledge or prefetch');
 const event=page.items[0];const withoutID={...page,items:[{...event,aggregate_id:null},{...event,aggregate_type:'ExecutionRound'}]};const temporary=document.createElement('section');temporary.innerHTML=notificationsPage(withoutID,esc);assert.equal(temporary.querySelector('a[href^="/options/baskets/"]'),null,'No guessed route for a missing ID or non-basket event');

 async function until(predicate){for(let i=0;i<100&&!predicate();i++)await new Promise(resolve=>setTimeout(resolve,5));if(errors.length)throw errors[0];assert.ok(predicate());}
 document.querySelector('[data-notification-read]').click();await until(()=>refreshed===1);
 assert.deepEqual(calls[0],{url:'/options-api/v1/notifications/2/read',body:{}});
 document.querySelector('#notifications-read-all').click();await until(()=>refreshed===2);
 assert.deepEqual(calls[1],{url:'/options-api/v1/notifications/read-all',body:{through_sequence:3}});
 const input=document.querySelector('[data-notification-unread]');input.checked=true;input.dispatchEvent(new dom.window.Event('change'));
 assert.equal(navigated,'/options/notifications?unread_only=true');
 controller.abort();document.querySelector('[data-notification-read]').click();
 assert.equal(calls.length,2,'An unmounted page cannot acknowledge or fetch more notifications');
 assert.deepEqual(errors,[]);
 console.log('PASS notification demand, exact acknowledgement head, no execution routes, cleanup');
})().catch(error=>{console.error(error);process.exitCode=1;});
