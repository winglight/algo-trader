const assert=require('node:assert/strict');
const path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules';
const {JSDOM}=require(path.join(modules,'jsdom'));
const esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="content"></div>',{url:'http://localhost:5173/options/templates',pretendToBeVisual:true});
 Object.assign(global,{window:dom.window,document:dom.window.document,HTMLElement:dom.window.HTMLElement,AbortController:dom.window.AbortController});
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.setAttribute('open','');};
 dom.window.HTMLDialogElement.prototype.close=function(){this.removeAttribute('open');};
 const source=path.resolve(__dirname,'../src');
 await esbuild.build({stdin:{contents:`export {installedTemplates,bindInstalledTemplates} from '${source}/installed-templates';export {calls} from 'help-api';`,resolveDir:source,loader:'ts'},bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-template-help-test.cjs',plugins:[{name:'api',setup(build){
  build.onResolve({filter:/^(\.\/api|help-api)$/},()=>({path:'api',namespace:'mock'}));
  build.onLoad({filter:/.*/,namespace:'mock'},()=>({loader:'js',contents:`export const calls=[];export async function request(path,signal,body){calls.push({path,signal,body});if(path.endsWith('/bad/1'))throw Error('private failure');return {template_id:'local-release:T02',version:1,name:'T02 · 被动限价等待',content_hash:'abc',definition:{algorithm:'passive-midpoint/1',user_content:'<script>bad()</script>'},required_inputs:['EXECUTABLE_BID_ASK']};}`}));
 }}]});
 const {installedTemplates,bindInstalledTemplates,calls}=require('/tmp/options-template-help-test.cjs');
 const esc=value=>String(value??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const root=document.querySelector('#content');root.innerHTML=installedTemplates({items:[{template_id:'local-release:T02',version:1,name:'T02 · 被动限价等待',references:{}}]},esc);
 const lifetime=new AbortController();bindInstalledTemplates(lifetime.signal,esc,error=>{throw error;});
 assert.equal(calls.length,0,'Opening catalog never fetches hidden definitions');
 const opener=root.querySelector('[data-template-help]');opener.focus();opener.click();
 await new Promise(resolve=>setImmediate(resolve));
 const dialog=root.querySelector('dialog');assert.equal(dialog.open,true);assert.equal(calls.length,1);assert.equal(calls[0].body,undefined,'Help uses a read only request');
 assert.match(dialog.textContent,/适用方式/);assert.match(dialog.textContent,/等待可能没有成交/);assert.match(dialog.textContent,/可执行 Bid/);assert.equal(dialog.querySelector('script'),null);
 dialog.querySelector('[data-close-template-help]').click();assert.equal(dialog.open,false);assert.equal(document.activeElement,opener);assert.equal(calls[0].signal.aborted,true);
 opener.dataset.templateHelp='bad';opener.click();await new Promise(resolve=>setImmediate(resolve));assert.match(dialog.textContent,/暂时无法读取/);assert.doesNotMatch(dialog.textContent,/private failure/);
 lifetime.abort();assert.equal(dialog.open,false);assert.equal(calls[1].signal.aborted,true);
 dom.window.close();process.stdout.write('PASS: template help is lazy, read only, descriptive, escaped, closable, and aborts on navigation.\n');
})().catch(error=>{process.stderr.write(error.stack+'\n');process.exitCode=1;});
