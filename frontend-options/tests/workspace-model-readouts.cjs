const assert=require('node:assert/strict'),path=require('node:path');
const {JSDOM}=require(require.resolve('jsdom',{paths:[path.resolve(__dirname,'../../frontend/node_modules')]}));
const esbuild=require(require.resolve('esbuild',{paths:[path.resolve(__dirname,'../node_modules')]}));
(async()=>{
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/workspace-model-readouts.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-workspace-model-readouts.cjs'});
 const dom=new JSDOM('<section id="w"><input id="enable-opinion" type="checkbox"><input name="scenario.target_spot" value="603"><p id="opinion-clock" data-target-at="2099-10-08T14:00:00Z"></p><select id="pricing-method"><option value="quote">quote</option></select><article data-market-leg="C1"></article><article data-leg="L1"><small data-price-method-note></small><div class="recommend-row b"><small></small></div></article></section>');
 global.document=dom.window.document;
 const workspace=dom.window.document.querySelector('#w'),controller=new dom.window.AbortController(),spec={legs:[{leg_id:'L1',contract:{contract_id:'C1'}}]};
 require('/tmp/options-workspace-model-readouts.cjs').bindModelReadouts(workspace,{draft:{spec}},controller.signal);
 const note=workspace.querySelector('.chart-model-readout'),opinion=workspace.querySelector('#enable-opinion');assert.equal(note.hidden,true);
 opinion.checked=true;opinion.dispatchEvent(new dom.window.Event('change',{bubbles:true}));assert.match(note.textContent,/情景估值待更新/);assert.equal(note.hidden,false);
 workspace.dispatchEvent(new dom.window.CustomEvent('workspace-model-estimate',{detail:{price_layers:[{leg_id:'L1',scenario_values:{entry:'3',target:'4',stress:'2',target_at:'2099-10-08T14:00:00Z'}}],model_inputs:{valuations:[{contract:{contract_id:'C1'},underlying_price:'600',sigma:'0.2',valuation_at:'2026-10-05T14:00:00Z'}]}}}));
 assert.match(note.textContent,/模型目标 4 \/ 压力 2/);assert.match(workspace.querySelector('.recommend-row.b').textContent,/冻结 IV 20%/);
 workspace.querySelector('[name="scenario.target_spot"]').dispatchEvent(new dom.window.Event('input',{bubbles:true}));assert.match(note.textContent,/情景估值待更新/);assert.ok(!note.textContent.includes('模型目标 4'),'Changed assumptions must not present prior model values as current');assert.equal(workspace.querySelector('#opinion-clock').dataset.targetAt,'2099-10-08T14:00:00Z');
 opinion.checked=false;opinion.dispatchEvent(new dom.window.Event('change',{bubbles:true}));assert.equal(note.hidden,true);controller.abort();dom.window.close();console.log('PASS: explicit opinion visibility, server-only scenario values, IV/source context, stale-value invalidation, fixed target time.');
})().catch(e=>{console.error(e);process.exitCode=1});
