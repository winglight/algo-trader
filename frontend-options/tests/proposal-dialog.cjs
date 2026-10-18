// Original quote comparison: load on click, sort locally, close without adoption.
const assert=require('node:assert/strict');
const path=require('node:path');
const {JSDOM}=require('/app/node_modules/jsdom');
const esbuild=require('/app/node_modules/esbuild');
(async()=>{
  const dom=new JSDOM('<div id="detail"></div>',{url:'http://localhost:5173/options/baskets/basket',pretendToBeVisual:true});
  Object.assign(global,{window:dom.window,document:dom.window.document,HTMLElement:dom.window.HTMLElement,AbortController:dom.window.AbortController,FormData:dom.window.FormData});
  dom.window.HTMLDialogElement.prototype.showModal=function(){this.setAttribute('open','');};
  dom.window.HTMLDialogElement.prototype.close=function(){this.removeAttribute('open');};
  const source=path.resolve(__dirname,'../src');
  await esbuild.build({stdin:{contents:`export {planActions,bindPlanActions} from '${source}/plan-actions';export {calls} from 'proposal-api';`,resolveDir:source,loader:'ts'},bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-proposal-dialog.cjs',plugins:[{name:'proposal-api',setup(build){
    build.onResolve({filter:/^(\.\/api|proposal-api)$/},()=>({path:'api',namespace:'proposal'}));
    build.onLoad({filter:/.*/,namespace:'proposal'},()=>({loader:'js',contents:`
      export const calls=[];export class ApiError extends Error {};export class StreamTransportError extends Error {};export function watchStream(){};export function downloadCsv(){};
      export async function request(path,signal,body){calls.push({path,body});if(path.endsWith('/proposals'))return {resource_id:'quote'};
        return {proposal_id:'quote',proposal_hash:'quote-hash',groups:1,valuation_at:'2026-10-13T13:30:00Z',price_layers:[],variants:[{variant_id:'T01',entry_signed_limit:'0.99',expiry_risk_cash:{max_loss_cash:'101.6'},available:true,reason_codes:[]},{variant_id:'CUSTOM',entry_signed_limit:'1.01',expiry_risk_cash:{max_loss_cash:'103.6'},available:true,reason_codes:[]},{variant_id:'T03',available:false,reason_codes:['TARGET_AT_MISSING']}]};}
    `}));
  }}]});
  const {planActions,bindPlanActions,calls}=require('/tmp/options-proposal-dialog.cjs');
  const item={basket_id:'basket',resource_version:2,status:'DRAFT',origin:{selection:{legs:[]}},execution_target:{broker:'IBKR',environment:'PAPER'},draft:{spec:{groups:1,plan_version:1,template_pins:[]}},plan:{}};
  const panel=document.querySelector('#detail');panel.dataset.object='basket';
  const esc=value=>String(value??'—').replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
  panel.innerHTML=planActions(item,esc);let failure;
  bindPlanActions(item,new AbortController().signal,esc,async()=>{},error=>{failure=error;},()=>{},()=>{});
  assert.equal(calls.length,0);assert.equal(document.querySelector('#proposal-dialog').open,false);
  document.querySelector('#generate-plan').click();
  for(let i=0;i<20 && !document.querySelector('#proposal-dialog').open;i++)await new Promise(resolve=>setImmediate(resolve));
  if(failure)throw failure;
  const dialog=document.querySelector('#proposal-dialog');assert.equal(dialog.open,true);
  assert.equal(calls.length,2);assert.equal(calls[0].body.groups,1);
  assert.equal(dialog.querySelector('[data-adopt="T03"]').disabled,true);
  assert.equal(dialog.querySelector('tbody tr').dataset.variant,'T01');
  dialog.querySelector('[data-proposal-sort="entry"]').click();
  assert.equal(dialog.querySelector('tbody tr').dataset.variant,'CUSTOM');assert.equal(calls.length,2,'Sorting never requests quotes again');
  dialog.querySelector('[data-close-proposal]').click();assert.equal(dialog.open,false);
  assert.equal(calls.some(call=>call.path.includes('/adopt')),false);
  const css=await esbuild.build({entryPoints:[path.join(source,'style.css')],bundle:true,write:false,logLevel:'silent'});
  assert.equal(css.warnings.length,0,'Prototype CSS must parse without embedded script');
  const legs=[{leg_id:'buy',ratio:1,contract:{contract_id:'call779',underlying:'SPY',strike:'779',right:'C',expiry:'2026-10-16',multiplier:'100'}},{leg_id:'sell',ratio:-1,contract:{contract_id:'call781',underlying:'SPY',strike:'781',right:'C',expiry:'2026-10-16',multiplier:'100'}}];
  const analysis={...item,origin:{selection:{underlying:'SPY',legs}},draft:{spec:{...item.draft.spec,legs},price_inputs:legs.map(leg=>({leg_id:leg.leg_id,selected_source:'A'}))}};
  panel.innerHTML=planActions(analysis,esc);failure=undefined;calls.length=0;
  assert.equal(document.querySelectorAll('#workspace-plan .draft-price-card').length,2);
  assert.equal(document.querySelectorAll('#workspace-analysis [data-leg]').length,0);
  assert.equal(document.querySelector('#preferences').hidden,false);
  assert.ok(document.querySelector('.workspace-overview'));assert.ok(document.querySelector('#workspace-market'));
  bindPlanActions(analysis,new AbortController().signal,esc,async()=>{},error=>{failure=error;},()=>{},()=>{});
  document.querySelectorAll('#preferences input[type="datetime-local"]').forEach(field=>field.value='2026-10-13T22:30');
  const card=document.querySelector('#workspace-plan [data-leg="buy"]');card.querySelector('[name="price-source"]').value='MANUAL';card.querySelector('[name="manual-price"]').value='2.75';card.querySelector('[name="override-reason"]').value='Paper quoted spread';
  document.querySelector('#preferences').dispatchEvent(new dom.window.Event('submit',{bubbles:true,cancelable:true}));
  for(let i=0;i<20 && !calls.length;i++)await new Promise(resolve=>setImmediate(resolve));
  if(failure)throw failure;
  assert.deepEqual(calls[0].body.price_inputs,[{leg_id:'buy',selected_source:'MANUAL',manual_price:'2.75',override_reason:'Paper quoted spread'},{leg_id:'sell',selected_source:'A',manual_price:null,override_reason:null}]);
  dom.window.close();process.stdout.write('PASS: quote comparison opens on generation; sorting is local; close does not adopt; original CSS parses.\n');
})().catch(error=>{process.stderr.write(error.stack+'\n');process.exitCode=1;});
