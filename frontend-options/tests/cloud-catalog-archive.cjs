const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules';
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<dialog open><section id="catalog"></section></dialog>',{url:'http://localhost/options/inbox'});
 Object.assign(global,{window:dom.window,document:dom.window.document});
 const calls=[];
 global.__catalogRead=async url=>{
  calls.push(url);
  if(url.includes('include_imported=false'))return {items:[],next_cursor:null,hidden_imported_count:31,hidden_archived_count:31};
  return {items:[{selection_id:'saved',underlying:'SPY',name:'已有研究组合',expiry:'2026-11-30',updated_at:'2026-10-26T12:00:00Z',
   structure:'LONG_CALL',leg_summary:[],imported:true,import_id:'packet',local_basket_id:'basket-a',local_basket_status:'ARCHIVED'}],next_cursor:null};
 };
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/cloud-catalog.ts')],bundle:true,platform:'node',format:'cjs',
  outfile:'/tmp/cloud-catalog-archive.cjs',loader:{'.css':'empty'},plugins:[{name:'catalog-api',setup(build){
   build.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'catalog'}));
   build.onLoad({filter:/.*/,namespace:'catalog'},()=>({contents:'export const request=(url)=>globalThis.__catalogRead(url);',loader:'js'}));
  }}]});
 const {cloudSelectionCards}=require('/tmp/cloud-catalog-archive.cjs');
 const root=document.querySelector('#catalog'),controller=new dom.window.AbortController();
 await cloudSelectionCards(root,controller.signal,String,()=>{throw Error('Must not reopen archived imports');},()=>{});
 assert.match(root.textContent,/已隐藏 31 个本地已导入组合，其中 31 个已归档/);
 assert.match(root.textContent,/当前云端组合均已有本地导入记录/);
 assert.equal(calls.length,1,'initial view issues one visible catalog query');
 const checkbox=root.querySelector('[data-cloud-imported]');checkbox.checked=true;checkbox.dispatchEvent(new dom.window.Event('change'));
 for(let i=0;i<20&&!root.querySelector('[data-cloud-archive]');i++)await new Promise(resolve=>setImmediate(resolve));
 assert.match(root.textContent,/本地已归档/);
 assert.equal(root.querySelector('[data-cloud-import]').disabled,true);
 assert.equal(root.querySelector('[data-cloud-archive]').getAttribute('href'),'/options/baskets/basket-a?intent=archive');
 assert.equal(calls.length,2);assert.ok(calls.every(url=>url.startsWith('/cloud-selections?')));
 controller.abort();dom.window.close();console.log('PASS hidden imported/archived counts, explicit history toggle, disabled duplicate import and archive navigation.');
})().catch(error=>{console.error(error);process.exitCode=1;});
