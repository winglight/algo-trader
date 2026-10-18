const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules';const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<section id="detail" data-object="import"></section>',{url:'http://localhost:5173/options/inbox'});
 Object.assign(global,{window:dom.window,document:dom.window.document,HTMLElement:dom.window.HTMLElement});
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/import-actions.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-import-receipt.cjs'});
 const {importActions,bindImportActions}=require('/tmp/options-import-receipt.cjs');
 const receipt={schema:'option.import-receipt/v1',receipt_id:'receipt_safe',revision:3,results:[{status:'ACCEPTED',basket_id:'owned'}]};const item={import_id:'import',status:'ACCEPTED',last_receipt:receipt,context:null};
 document.querySelector('#detail').innerHTML=importActions(item,String);let blob,filename,revoked=0,calls=0;
 global.fetch=()=>{calls++;throw Error('Export must not issue any command')};URL.createObjectURL=value=>{blob=value;return 'blob:receipt';};URL.revokeObjectURL=value=>{assert.equal(value,'blob:receipt');revoked++;};dom.window.HTMLAnchorElement.prototype.click=function(){filename=this.download;};
 const signal=new dom.window.AbortController();bindImportActions(item,signal.signal,String,()=>{throw Error('No refresh expected')},error=>{throw error});
 document.querySelector('#export-import-receipt').click();assert.equal(filename,'receipt_safe.json');assert.deepEqual(JSON.parse(await blob.text()),receipt);assert.equal(revoked,1);assert.equal(calls,0);
 signal.abort();filename=null;document.querySelector('#export-import-receipt').click();assert.equal(filename,null);assert.equal(calls,0);dom.window.close();console.log('PASS accepted receipt exports exact retained facts without reacceptance, refresh or network.');
})().catch(error=>{console.error(error);process.exitCode=1;});
