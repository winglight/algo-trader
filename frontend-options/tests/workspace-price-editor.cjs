const assert=require('node:assert/strict'),path=require('node:path');
const {JSDOM}=require('jsdom'),esbuild=require('esbuild');
(async()=>{
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/workspace-price-editor.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-price-editor.cjs',plugins:[{name:'mock-api',setup(build){build.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'test'}));build.onLoad({filter:/.*/,namespace:'test'},()=>({contents:`export class ApiError extends Error{};export const sessionSubject=()=> 'owner';export const request=(...args)=>globalThis.apiRequest(...args);`,loader:'js'}));}}]});
 const dom=new JSDOM('<section id="w"><div class="market-toolbar"></div><div data-leg="long"><input name="leg-entry" value="3"></div><div data-leg="short"><input name="leg-entry" value="1"></div></section>',{url:'http://localhost'});
 for(const key of ['document','HTMLElement','HTMLInputElement','CustomEvent','Event','FormData','sessionStorage'])global[key]=dom.window[key];
 dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true};dom.window.HTMLDialogElement.prototype.close=function(){this.open=false};
 const {bindPriceEditor,signedLegPrice}=require('/tmp/options-price-editor.cjs'),legs=[{leg_id:'long',ratio:2,contract:{contract_id:'C1'}},{leg_id:'short',ratio:-3,contract:{contract_id:'C2'}}];
 assert.equal(signedLegPrice(legs,{long:'0.03',short:'0.03'}),'-0.03');assert.throws(()=>signedLegPrice(legs,{long:'1'}));
 const state={round_id:'r1',resource_version:5,control_context:{requests:{},reprice_groups:[{group_id:'g1',action:'OPEN',signed_limit:'3',request:{context:{account_id:'a'},expected_version:5,expected_group_version:8,group_id:'g1',quote_snapshot_hash:'abc'}}]}};
 let posts=[],resolveReceipt,rejectReceipt,refreshes=0,receiptReads=0;
 global.apiRequest=async(url,signal,body)=>{if(body){posts.push({url,body});return {resource_id:'receipt1'};}if(url.startsWith('/controls/')){receiptReads++;return await new Promise((resolve,reject)=>{resolveReceipt=resolve;rejectReceipt=reject;});}refreshes++;return structuredClone(state);};
 const signal=new dom.window.AbortController(),workspace=document.querySelector('#w'),controller=bindPriceEditor(workspace,{basket_id:'b1',plan:{spec:{legs}}},signal.signal,String),flush=()=>new Promise(resolve=>setImmediate(resolve));
 let planOpened=0;workspace.addEventListener('workspace-edit-plan',()=>planOpened++);
 workspace.dispatchEvent(new CustomEvent('workspace-price-edit',{detail:{scope:'plan',kind:'entry',input:'leg-entry',legId:'long',value:'4'}}));
 assert.equal(workspace.querySelector('input').value,'4');assert.equal(planOpened,1);assert.equal(posts.length,0);
 workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{workspace:{round_id:'r1',round_no:1,round_state:'OPEN_REQUESTED',stage:'waiting'},quotes:[{contract_id:'C1',ask:'3',bid:'2.9'},{contract_id:'C2',ask:'1.1',bid:'1'}]}}));await flush();
 workspace.dispatchEvent(new CustomEvent('workspace-price-edit',{detail:{scope:'plan',kind:'entry',input:'leg-entry',legId:'long',value:'3.5'}}));await flush();
 const dialog=workspace.querySelector('dialog');assert.equal(dialog.open,true);assert.equal(dialog.querySelector('[data-net-preview]').value,'4.00');assert.equal(posts.length,0,'Drag only previews until explicit confirmation');
 dialog.querySelector('[name="confirmed"]').checked=true;dialog.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();
 assert.equal(posts.length,1);assert.equal(posts[0].body.new_signed_limit,'4.00');assert.equal(posts[0].body.expected_group_version,8);assert.equal(posts[0].body.leg_prices.length,2);assert.equal(sessionStorage.length,1);assert.match(dialog.textContent,/等待真实回执/);
 assert.equal(controller.references()[0].value,'3','Pending does not rewrite effective order price');
 // Pending/idle receipts do not query on a clock. Only the matching committed event invalidates.
 resolveReceipt({phase:'PENDING',reasons:[]});await flush();await new Promise(r=>setTimeout(r,1700));
 assert.equal(receiptReads,1,'No 1.5-second pending receipt poll');
 document.dispatchEvent(new CustomEvent('options-control-state',{detail:{control_id:'other'}}));await flush();assert.equal(receiptReads,1);
 document.dispatchEvent(new CustomEvent('options-control-state',{detail:{control_id:'receipt1'}}));await flush();assert.equal(receiptReads,2);
 for(let i=0;i<5;i++)document.dispatchEvent(new CustomEvent('options-control-state',{detail:{control_id:'receipt1'}}));
 resolveReceipt({phase:'PENDING',reasons:[]});await flush();assert.equal(receiptReads,3,'Events during an in-flight read coalesce into one catch-up');
 rejectReceipt(new Error('temporary read failure'));await flush();
 assert.equal(dialog.querySelector('[data-price-refresh]').disabled,false,'A pending receipt permits read-only retry');
 assert.equal(dialog.querySelector('button.primary').disabled,true,'Pending receipt still forbids duplicate command');
 document.dispatchEvent(new CustomEvent('options-stream-ready'));await flush();assert.equal(receiptReads,4,'Reconnect catches completion without requiring a future event');
 rejectReceipt(new Error('temporary read failure'));await flush();
 const retiredGroups=state.control_context.reprice_groups;state.control_context.reprice_groups=[];
 dialog.querySelector('[data-price-refresh]').click();await flush();assert.equal(receiptReads,5,'Explicit refresh retries a failed pending read');
 resolveReceipt({phase:'FAILED',reasons:['VERSION_CONFLICT']});await flush();await flush();assert.match(dialog.textContent,/改价未完成/);state.control_context.reprice_groups=retiredGroups;assert.equal(sessionStorage.length,0);assert.equal(controller.references().length,0,'Terminal receipt is read even after the old active group disappears');
 // A retry uses a newly loaded server version, never the drag's stale version.
 state.resource_version=6;state.control_context.reprice_groups[0].request.expected_group_version=9;
 dialog.querySelector('[data-price-refresh]').click();await flush();dialog.querySelector('[name="confirmed"]').checked=true;dialog.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();assert.equal(posts[1].body.expected_group_version,9);
 state.control_context.reprice_groups[0].signed_limit='4';resolveReceipt({phase:'SUCCEEDED',reasons:[]});await flush();await flush();assert.equal(controller.references()[0].value,'4');assert.match(dialog.textContent,/成交和持仓仍以实际回报为准/);
 assert.ok(refreshes>=4);
 // Both exact OPEN and CLOSE objects are independently draggable, including secondary chart-only panes.
 state.control_context.reprice_groups.push({group_id:'g2',action:'CLOSE',signed_limit:'-0.03',request:{expected_version:6,expected_group_version:10,group_id:'g2'}});
 dialog.querySelector('[data-price-refresh]').click();await flush();
 const closeRef=controller.references('long').find(r=>r.kind==='CLOSE');assert.equal(closeRef.input,'order');assert.equal(closeRef.groupId,'g2');assert.match(closeRef.label,/报价分配参考/);
 workspace.dispatchEvent(new CustomEvent('workspace-price-edit',{detail:{scope:'order',kind:'CLOSE',groupId:'g2',value:'-0.05'}}));await flush();
 assert.equal(dialog.querySelector('[name="target"]').value,'g2');assert.match(dialog.textContent,/卖出平多/);assert.match(dialog.textContent,/买入平空/);assert.equal(dialog.querySelector('[data-net-preview]').value,'-0.05','A credit net drag is not overwritten by new quote allocation');
 dialog.querySelector('[name="confirmed"]').checked=true;dialog.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));await flush();
 assert.equal(posts[2].body.group_id,'g2');assert.equal(posts[2].body.new_signed_limit,'-0.05');assert.equal(posts[2].body.leg_prices,undefined,'Direct net changes must not claim an unrelated leg allocation');
 // A receipt from the old round may not repaint a newly observed round.
 workspace.dispatchEvent(new CustomEvent('workspace-observation',{detail:{workspace:{round_id:'r2',round_state:'OPEN_REQUESTED',stage:'waiting'}}}));await flush();
 resolveReceipt({phase:'SUCCEEDED'});await flush();assert.equal(dialog.open,false);assert.ok([...Array(sessionStorage.length)].some((_,i)=>sessionStorage.key(i).includes('r1')),'Old-round receipt stays associated with its original identity');
 workspace.dataset.marketOwner='main';const nested=document.createElement('section');nested.dataset.marketOwner='secondary';nested.innerHTML='<div class="market-toolbar"></div>';workspace.append(nested);bindPriceEditor(nested,{basket_id:'b2',plan:{spec:{legs}}},signal.signal,String);nested.querySelector('[data-open-price-editor]').click();await flush();assert.equal(nested.querySelector('dialog').open,true);assert.equal(dialog.open,false,'Nested toolbar click must not open the primary price editor');
 signal.abort();assert.equal(workspace.querySelector('dialog'),null);dom.window.close();
 console.log('PASS: exact credit/ratio pricing, draft routing, active opening drag, explicit confirmation, CAS, real pending/rejected/succeeded receipts, cleanup.');
})().catch(error=>{console.error(error);process.exitCode=1});

