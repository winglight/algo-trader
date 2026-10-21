const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules';
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
  await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/plan-actions.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-conditional-plan.cjs'});
  const dom=new JSDOM('<main></main>',{url:'http://localhost/options/baskets/owned'});
  global.document=dom.window.document;
  let reads=0;global.fetch=()=>{reads++;throw Error('Rendering a frozen plan cannot start a request')};
  const fixture=require('../../../ati-shared-sdk/tests/options/fixtures/golden-lifecycle.json');
  const {planActions}=require('/tmp/options-conditional-plan.cjs');
  const esc=value=>String(value??'—').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
  const item={basket_id:fixture.plan.basket_id,status:'READY',resource_version:4,execution_target:fixture.plan.spec.execution_target,
    plan:fixture.plan,plan_reference_snapshot:{confirmation_basis:'CONDITIONAL_PLAN_PREPARATION',preparation_review_hash:'a'.repeat(64),legs:[]},
    round_occupancy:{used:0,reserved:0,daily_used:0,daily_reserved:0}};
  const host=document.querySelector('main');host.innerHTML=planActions(item,esc);
  assert.match(host.textContent,/盘前条件式确认/);
  assert.match(host.textContent,/可执行行情、Greeks、入场条件、资金及保护检查待启动时重新核验/);
  assert.match(host.textContent,/尚未授权下单/);
  assert.ok(host.querySelector('#start-plan'),'Starting remains a separate explicit action');
  assert.equal(reads,0);
  item.plan_reference_snapshot={legs:[]};host.innerHTML=planActions(item,esc);
  assert.ok(!host.textContent.includes('盘前条件式确认'),'Existing executable reviews retain their original basis');
  assert.equal(reads,0);dom.window.close();console.log('PASS conditional plan is visibly distinct, pending live checks and no automatic start/read.');
})().catch(error=>{console.error(error);process.exitCode=1});
