const assert=require('node:assert/strict');
const path=require('node:path');
const {JSDOM}=require(require.resolve('jsdom',{paths:[path.resolve(__dirname,'../../frontend/node_modules')]}));
const esbuild=require(require.resolve('esbuild',{paths:[path.resolve(__dirname,'../node_modules')]}));
(async()=>{
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/workspace-charts.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-workspace-charts.cjs'});
 const dom=new JSDOM('<section id="workspace"><div class="workspace-overview"><div class="card-title"><small>ALPACA · PAPER</small></div></div><button data-open-contract="C1">L1</button><div id="workspace-market"><select data-chart-layout><option value="columns">双列</option><option value="stack">纵排</option></select><div class="workspace-charts"><article class="workspace-chart" id="one" data-market-leg="C1"><h3>L1 合约</h3><div data-leg-chart></div></article><article id="net"></article></div></div><div id="position"></div></section>',{url:'http://localhost'});
 for(const k of ['document','localStorage','HTMLElement','MutationObserver'])global[k]=dom.window[k];
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;this.dispatchEvent(new dom.window.Event('close'))};
 const workspace=document.querySelector('#workspace'),chart=document.querySelector('#one'),grid=document.querySelector('.workspace-charts'),controller=new dom.window.AbortController(),states=[];
 let requests=0;global.fetch=()=>{requests++;throw Error('Presentation may not issue trading commands')};
 require('/tmp/options-workspace-charts.cjs').bindChartWorkspace(workspace,{basket_id:'b1'},controller.signal,open=>states.push(open));
 const select=document.querySelector('select');select.value='stack';select.dispatchEvent(new dom.window.Event('change'));assert.ok(grid.classList.contains('charts-stacked'));assert.equal(localStorage.getItem('ati-options-chart-layout.v1:b1'),'stack');
 document.querySelector('[data-open-contract]').click();assert.ok(document.querySelector('dialog').open);assert.equal(document.querySelector('.contract-chart-host').firstChild,chart);
 chart.querySelector('[data-leg-chart]').textContent='live quote 4.25';document.querySelector('dialog').close();assert.equal(grid.firstElementChild,chart);assert.equal(chart.querySelector('[data-leg-chart]').textContent,'live quote 4.25');
 workspace.addEventListener('workspace-stage',()=>document.querySelector('#position').append(chart));document.querySelector('[data-open-contract]').click();workspace.dispatchEvent(new dom.window.Event('workspace-stage'));assert.equal(chart.parentElement.id,'position','Dialog restores before stage moves its live chart');assert.equal(document.querySelector('dialog').open,false);
 document.querySelector('[data-open-contract]').click();controller.abort();assert.equal(chart.parentElement.id,'position');assert.equal(document.querySelector('dialog'),null);assert.deepEqual(states,[true,false,true,false,true,false]);assert.equal(requests,0);
 dom.window.close();console.log('PASS: chart layout storage, subscribed DOM identity, live updates, Escape/close restore, stage transition, abort cleanup, no commands.');
})().catch(e=>{console.error(e);process.exitCode=1});
