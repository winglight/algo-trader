const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules';
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<section id="detail" data-object="import"></section>',{url:'http://localhost/options/inbox'});
 Object.assign(global,{window:dom.window,document:dom.window.document});
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/import-actions.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-import-receipt.cjs'});
 const {importActions,bindImportActions}=require('/tmp/options-import-receipt.cjs');
 const receipt={receipt_id:'receipt_retained',revision:3,results:[{status:'ACCEPTED_AS_DRAFT',basket_id:'owned'}]};
 for(const status of ['RECEIVED','REVIEW_PENDING','REVIEWED','BLOCKED','ACCEPTED']){
  const item={import_id:'import',status,last_receipt:receipt,context:{broker:'IBKR'},review:{items:[{status:'REVIEWED'}],expires_at:new Date(Date.now()+60000).toISOString()}};
  document.querySelector('#detail').innerHTML=importActions(item,String);
  assert.equal(document.querySelector('.import-receipt'),null);
  assert.equal(document.querySelector('#export-import-receipt'),null);
  assert.doesNotMatch(document.querySelector('#detail').textContent,/留存回执|receipt_retained/);
  if(status==='ACCEPTED'){
   assert.equal(document.querySelector('#detail').innerHTML,'');
   global.fetch=()=>{throw Error('Accepted packets must not read account or request review');};
   const controller=new dom.window.AbortController();
   bindImportActions(item,controller.signal,String,()=>{throw Error('No refresh expected');},error=>{throw error;});
   controller.abort();
  }else assert.ok(document.querySelector('#review-sync'),'pending acceptance keeps automatic review');
  assert.equal(item.last_receipt,receipt,'presentation changes preserve retained backend facts');
 }
 dom.window.close();console.log('PASS accepted packets hide actions; every import status hides receipt UI and export.');
})().catch(error=>{console.error(error);process.exitCode=1;});
