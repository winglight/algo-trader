const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
const output=path.join(os.tmpdir(),'ati-plan-recommendation-wire-'+process.pid+'.cjs');
(async()=>{
 await esbuild.build({stdin:{contents:"export {planRecommendationHtml} from './plan-recommendation';",resolveDir:path.resolve(__dirname,'../src'),loader:'ts'},bundle:true,platform:'node',format:'cjs',outfile:output});
 const {planRecommendationHtml}=require(output),fixture=JSON.parse(fs.readFileSync(path.join(__dirname,'fixtures/plan-recommendation-wire.json'),'utf8'));
 assert.deepEqual(fixture.generated_from,['src.options_service.quote_plan_profiles.alternatives','ati_shared_sdk.common.options.model_pricing.calculate_research_proposals']);
 const esc=value=>String(value??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;');
 for(const [name,result] of Object.entries(fixture.cases)){
  const dom=new JSDOM(planRecommendationHtml(result,esc)),doc=dom.window.document;
  const facts=Object.fromEntries([...doc.querySelectorAll('.plan-facts>div')].map(node=>[node.querySelector('dt').textContent,node.querySelector('dd').textContent]));
  const candidate=result.proposal.variants[0],base=result.basket.draft.spec;
  const displayed=[...doc.querySelectorAll('tbody tr')].map(node=>[...node.querySelectorAll('td')].map(cell=>cell.textContent));
  if(name==='model_research'){
   assert.equal(candidate.spec,null,'Research builder has not produced a final execution spec');
   assert.equal(facts['模型建议入场上限（研究计算）'],candidate.entry_signed_limit);
   assert.equal(facts['当前保留组合开仓限价'],base.order_policy.entry_signed_limit);
   assert.equal(facts['当前草稿组合 SL'],base.exit_policy.initial_stop_value);
   assert.equal(facts['当前草稿组合 TP'],base.exit_policy.take_profit_value);
   assert.equal(facts['组合开仓净限价'],undefined,'Do not relabel a model cap as the adopted order limit');
   assert.match(doc.querySelector('.notice').textContent,/尚无最终执行计划/);
   assert.ok(displayed.every(cells=>cells[4]==='当前草稿参考'));
  }else{
   const spec=candidate.spec,rule=spec.exit_policy.rule;
   assert.equal(facts['组合开仓净限价'],spec.order_policy.entry_signed_limit);
   assert.equal(facts['组合 SL'],spec.exit_policy.initial_stop_value);
   assert.equal(facts['含费用最大损失（计算）'],candidate.expiry_risk_cash.max_loss_cash);
   for(const [index,leg] of spec.legs.entries()){
    const reference=rule?.leg_prices.find(value=>value.leg_id===leg.leg_id),layer=candidate.price_layers.find(value=>value.leg_id===leg.leg_id);
    assert.equal(displayed[index][1],reference?.entry??layer.effective_reference_price);
    assert.equal(displayed[index][2],reference?.stop??'按组合值');
    assert.equal(displayed[index][3],reference?.take_profit??'按组合值');
   }
   if(name==='passive'){
    assert.equal(spec.order_policy.entry_signed_limit,'1.43');
    assert.notEqual(candidate.price_layers[0].effective_reference_price,result.proposal.price_layers[0].effective_reference_price,'Real backend midpoint allocation differs from top-level quote reference');
    assert.match(displayed[0][4],/中点.*净价取整/);
   }
   if(name==='trailing_without_tp')assert.equal(facts['组合 TP'],'未启用固定 TP');
   if(name==='profit_gate'){
    assert.equal(rule??null,null);assert.match(facts['退出执行'],/盈利后保本/);
    assert.equal(facts['保本激活净利润 / 每组'],spec.exit_policy.profit_gate.activation_profit_cash_per_group);
    assert.ok(displayed.every(cells=>cells[2]==='按组合值'&&cells[3]==='按组合值'));
   }
  }
  assert.equal(facts['最大损失预算（沿用）'],base.risk_policy.max_loss_cash);
  assert.equal(facts['组数（沿用）'],String(base.groups));
  dom.window.close();
 }
 fs.rmSync(output,{force:true});console.log('PASS actual backend proposal wire: native variant allocations, signed net prices and stops, retained risk, disabled TP, T08 gates, model caps distinct from preserved execution terms.');
})().catch(error=>{console.error(error);process.exitCode=1});
