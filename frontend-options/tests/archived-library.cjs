const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules',{JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="content"></div>',{url:'http://localhost/options/baskets?status=ARCHIVED&environment=PAPER&cursor=old'});global.document=dom.window.document;
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/basket-library.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-archived-library.cjs'});
 const {basketLibrary}=require('/tmp/options-archived-library.cjs'),esc=value=>String(value??'—').replaceAll('&','&amp;').replaceAll('"','&quot;'),host=document.querySelector('#content');
 const archived=require('../../data/options/acceptance/fixtures/local-three-prototype-gaps.json').archived_basket;
 host.innerHTML=basketLibrary({items:[archived],counts:{total:1}},esc,esc,new URLSearchParams(dom.window.location.search));
 assert.equal(host.querySelector('[data-library-view=archived]').getAttribute('aria-current'),'page');
 const active=new URL(host.querySelector('[data-library-view=current]').getAttribute('href'),dom.window.location.href);assert.equal(active.searchParams.get('status'),null);assert.equal(active.searchParams.get('cursor'),null);assert.equal(active.searchParams.get('environment'),'PAPER');
 assert.match(host.querySelector('.portfolio-group').textContent,/历史与失效/);assert.equal(host.querySelector('a[href*="intent=settings"]'),null);assert.ok(host.querySelector('.local-basket-card button[disabled]'));
 assert.equal(host.querySelector('a[href*="intent=archive"]').getAttribute('href'),'/options/baskets/old%2Fowned?intent=archive');assert.equal(host.querySelector('[data-detail]'),null,'Archive card never binds live workspace detail');
 host.innerHTML=basketLibrary({items:[]},esc,esc,new URLSearchParams('status=ARCHIVED'));assert.match(host.textContent,/暂无匹配的已归档组合/);
 host.innerHTML=basketLibrary({items:[{...archived,status:'DRAFT',portfolio_stage:'HISTORICAL'}]},esc,esc);assert.ok(host.querySelector('[data-detail]'),'Expired draft remains editable; not silently archived');assert.ok(host.querySelector('a[href*="intent=settings"]'));
 dom.window.close();console.log('PASS explicit archived directory preserves filters/resets cursor, disables settings and links readonly snapshot; expired drafts remain separate.');
})().catch(error=>{console.error(error);process.exitCode=1});
