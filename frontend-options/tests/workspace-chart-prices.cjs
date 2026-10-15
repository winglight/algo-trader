const assert=require('node:assert/strict'),path=require('node:path');
const {JSDOM}=require(require.resolve('jsdom',{paths:[path.resolve(__dirname,'../../frontend/node_modules')]}));
const esbuild=require(require.resolve('esbuild',{paths:[path.resolve(__dirname,'../node_modules')]}));
(async()=>{
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/workspace-chart-prices.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-workspace-chart-prices.cjs'});
 const {priceChart,chartReferences,bindReferenceDrag}=require('/tmp/options-workspace-chart-prices.cjs');
 const dom=new JSDOM('<section id="workspace"><select id="exit-rule"><option value="trailLeg">跟随</option></select><input name="keep-tp" type="checkbox"><article data-leg="L1"><input name="leg-entry" value="3"><input name="leg-stop" value="2"><input name="leg-take_profit" value="4"></article><div id="chart"></div></section>');
 const workspace=dom.window.document.querySelector('#workspace'),spec={exit_policy:{rule:{leg_prices:[{leg_id:'L1',entry:'5',stop:'4',take_profit:'6'}]}}};
 const refs=chartReferences(workspace,spec,{plan:null},'L1');assert.deepEqual(refs.map(x=>x.value),['3','2','4']);assert.equal(refs[2].label,'TP 参考（未启用）');assert.equal(refs[0].input,'leg-entry');
 const confirmed=chartReferences(workspace,spec,{plan:{spec,version:1}},'L1');assert.deepEqual(confirmed.map(x=>x.value),['5','4','6']);assert.ok(confirmed.every(x=>!x.input),'Confirmed references cannot be dragged or changed by editing next-version fields');
 const esc=s=>String(s).replaceAll('<','&lt;');
 const empty=priceChart([],[],esc,[...refs,{value:'',label:'must-not-be-zero'}]);assert.match(empty,/暂无该序列/);assert.match(empty,/计划入场参考 <b>3/);assert.ok(!empty.includes('must-not-be-zero'));assert.ok(!empty.includes('<svg'),'Missing history must not synthesize a market series');
 const html=priceChart([[{time:1,value:1,label:'q1'},{time:60001,value:5,label:'q2'}]],['#4568df'],esc,refs);assert.match(html,/data-price-input="leg-stop"/);assert.match(html,/初始 SL 参考/);assert.match(html,/TP 参考（未启用）/);
 global.window=dom.window;global.Event=dom.window.Event;
 workspace.querySelector('#chart').innerHTML=html;const svg=workspace.querySelector('svg');svg.getBoundingClientRect=()=>({top:0,height:240});const controller=new dom.window.AbortController();bindReferenceDrag(workspace,controller.signal);
 let changed=0;workspace.addEventListener('input',()=>changed++);
 workspace.querySelector('[data-price-input="leg-stop"]').dispatchEvent(new dom.window.MouseEvent('pointerdown',{bubbles:true,clientY:100}));dom.window.dispatchEvent(new dom.window.MouseEvent('pointermove',{clientY:70}));dom.window.dispatchEvent(new dom.window.MouseEvent('pointerup'));
 assert.equal(changed,1);assert.notEqual(workspace.querySelector('[name="leg-stop"]').value,'2');assert.equal(workspace.querySelector('[name="leg-entry"]').value,'3');controller.abort();dom.window.close();console.log('PASS: plan/SL/TP references, read-only confirmation, no invented history/zero values, draft drag updates only its own field.');
})().catch(e=>{console.error(e);process.exitCode=1});
