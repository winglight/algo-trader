const assert=require('node:assert/strict');
const path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(require.resolve('jsdom',{paths:[modules]}));
const esbuild=require(require.resolve('esbuild',{paths:[modules]}));
const tick=()=>new Promise(r=>setTimeout(r,20));
(async()=>{
 const dom=new JSDOM('<div id="app"></div>',{url:'http://localhost/options/accounts'});
 for(const key of ['window','document','localStorage','sessionStorage','AbortController','FormData'])global[key]=dom.window[key];
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
 dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;};
 require('./browser-session-fixture.cjs').installSession('isolated-user');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/account-limits.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-account-limits.cjs'});
 const {accountLimitsPanel,bindAccountLimits}=require('/tmp/options-account-limits.cjs');
 const calls=[],errors=[];let dirty=0,failRead=false,failSave=false,pendingRead,pendingSave;
 let value={context:{broker:'IBKR',environment:'PAPER',account_id:'isolated',profile_id:'paper',expected_generation:34},resource_version:0,can_edit:true,configured:false,max_open_risk_cash:null,bp_limit_cash:null};
 global.fetch=async(url,options)=>{
  const method=options.method||'GET';calls.push({url,method,body:options.body});
  assert.equal(String(url).endsWith('/accounts/current/limits'),true,'No activation or other command');
  if(method==='GET'){
   if(pendingRead)await pendingRead;
   return failRead?Response.json({error:{code:'READ_UNAVAILABLE',message:'temporary'}},{status:503}):Response.json(value);
  }
  const submittedValue=value;
  if(pendingSave)await pendingSave;
  if(failSave)return Response.json({error:{code:'VERSION_CONFLICT',message:'changed'}},{status:409});
  const body=JSON.parse(options.body);assert.deepEqual(body.context,submittedValue.context);
  assert.equal(body.expected_version,submittedValue.resource_version);
  value={...value,configured:true,resource_version:value.resource_version+1,max_open_risk_cash:body.max_open_risk_cash,bp_limit_cash:body.bp_limit_cash};return Response.json(value);
 };
 const mount=()=>{document.querySelector('#app').innerHTML=accountLimitsPanel();const c=new AbortController();bindAccountLimits(c.signal,v=>String(v??''),e=>errors.push(e.message),()=>dirty++);return c;};
 const select=s=>document.querySelector(s),open=async()=>{select('#account-limits-open').click();await tick();},submit=()=>select('form').dispatchEvent(new dom.window.Event('submit',{cancelable:true}));
 let controller=mount();assert.equal(calls.length,0);assert.equal(select('#account-limits-open').textContent,'编辑账户限额');
 await open();assert.equal(select('dialog').open,true);assert.equal(select('input').value,'','Never invent a default amount');
 assert.ok(select('form button'));assert.equal(select('input').readOnly,false);
 select('[name=max_open_risk_cash]').value='100';select('[name=bp_limit_cash]').value='200';
 select('form').dispatchEvent(new dom.window.Event('input'));assert.equal(dirty,1);
 let release;pendingSave=new Promise(r=>release=r);submit();submit();await tick();await tick();
 assert.equal(calls.filter(x=>x.method==='POST').length,1,'Repeated save is single flight');release();pendingSave=null;await tick();await tick();
 assert.equal(value.resource_version,1);assert.match(select('[role=status]').textContent,/已保存/);
 failSave=true;select('[name=bp_limit_cash]').value='300';submit();await tick();await tick();
 assert.equal(select('[name=bp_limit_cash]').value,'300','CAS failure retains user input');assert.match(errors.at(-1),/版本已变化/);
 failSave=false;select('dialog').dispatchEvent(new dom.window.Event('cancel',{cancelable:true}));assert.equal(select('dialog').open,false);assert.equal(select('#account-limits-open').disabled,false);
 value={...value,can_edit:false};await open();assert.equal(select('input').readOnly,true);assert.equal(select('form button'),null);select('#account-limits-close').click();
 failRead=true;await open();assert.match(select('[role=alert]').textContent,/READ_UNAVAILABLE/);assert.equal(select('form'),null);
 failRead=false;select('#account-limits-retry').click();await tick();assert.ok(select('form'));select('#account-limits-close').click();
 let releaseRead;pendingRead=new Promise(r=>releaseRead=r);select('#account-limits-open').click();select('#account-limits-close').click();controller.abort();assert.equal(select('dialog').open,false);
 releaseRead();pendingRead=null;await tick();assert.equal(select('dialog').open,false,'Late read does not reopen dismissed dialog');
 const count=calls.length;select('#account-limits-open').click();assert.equal(calls.length,count,'Unmount removes listener');
 // A fresh page does not inherit stale dialog inputs or a pending save response.
 controller=mount();value={...value,can_edit:true};await open();pendingSave=new Promise(r=>release=r);submit();await tick();await tick();controller.abort();
 controller=mount();value={...value,context:{...value.context,account_id:'other'}};await open();release();pendingSave=null;await tick();await tick();
 assert.match(select('dialog').textContent,/other/);controller.abort();dom.window.close();
 process.stdout.write('PASS account limits: editable first setup, exact save, CAS retention, single flight, readonly permissions, retry, modal cancel/abort, stale-page isolation; no activation.\n');
})().catch(e=>{process.stderr.write(e.stack+'\n');process.exitCode=1;});
