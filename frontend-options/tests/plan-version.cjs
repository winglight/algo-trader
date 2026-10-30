const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs'),os=require('node:os');
const esbuild=require(path.join(process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules'),'esbuild'));
(async()=>{
 const output=path.join(os.tmpdir(),'plan-version-'+process.pid+'.cjs');
 const api=`export class ApiError extends Error{constructor(code,message,status){super(message);this.code=code;this.status=status}};export async function request(path,signal,body){signal.throwIfAborted();if(body){globalThis.__saves.push(body);if(body.expected_version===2)throw new ApiError('VERSION_CONFLICT','stale',409);return {saved:true}}globalThis.__versionReads++;return structuredClone(globalThis.__versionLatest)}`;
 await esbuild.build({stdin:{contents:`export {withCurrentPlanVersion} from './plan-version';export {saveExecutablePlan} from './saved-plan';export {ApiError} from './api';`,resolveDir:path.resolve(__dirname,'../src'),loader:'ts'},bundle:true,platform:'node',format:'cjs',outfile:output,plugins:[{name:'api',setup(b){b.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'stub'}));b.onLoad({filter:/.*/,namespace:'stub'},()=>({contents:api}));}}]});
 const {withCurrentPlanVersion,saveExecutablePlan,ApiError}=require(output),signal=new AbortController().signal;
 const initial={basket_id:'basket',resource_version:2,status:'READY',origin:{selection:{legs:[]}},plan:{content_hash:'p',spec:{groups:1}},draft:null};
 const conflict=()=>new ApiError('VERSION_CONFLICT','stale',409);
 global.__versionReads=0;global.__versionLatest={...initial,resource_version:3};let versions=[];
 const item=structuredClone(initial);
 assert.equal(await withCurrentPlanVersion('/baskets/basket',item,signal,async version=>{versions.push(version);if(version===2)throw conflict();return 'saved'}),'saved');
 assert.deepEqual(versions,[2,3]);assert.equal(item.resource_version,3);
 for(const changed of [{plan:{...initial.plan,content_hash:'new'}},{draft:{spec:{groups:2}}},{status:'RUNNING',current_round:{round_id:'new-round'}},{archived_at:'now'},{origin:{selection:{legs:['new']}}}]){
  global.__versionLatest={...initial,...changed,resource_version:3};let count=0;
  await assert.rejects(withCurrentPlanVersion('/baskets/basket',structuredClone(initial),signal,async()=>{count++;throw conflict()}),e=>e.code==='PLAN_EDIT_CONFLICT');assert.equal(count,1);
 }
 global.__versionLatest={...initial,resource_version:3};let count=0;
 await assert.rejects(withCurrentPlanVersion('/baskets/basket',structuredClone(initial),signal,async()=>{count++;throw conflict()}),e=>e.code==='VERSION_CONFLICT');assert.equal(count,2,'At most one retry');
 for(const error of [new TypeError('network outcome unknown'),new ApiError('IDEMPOTENCY_CONFLICT','idempotency',409),new ApiError('AUTH_REQUIRED','auth',401)]){
  const reads=global.__versionReads;count=0;await assert.rejects(withCurrentPlanVersion('/baskets/basket',structuredClone(initial),signal,async()=>{count++;throw error}),e=>e===error);assert.equal(count,1);assert.equal(global.__versionReads,reads);
 }
 global.__versionLatest={...initial,resource_version:3};global.__saves=[];
 const values={expected_version:2,groups:7,risk_policy:{max_loss_cash:'500'},price_inputs:[{manual_price:'1.23'}]};
 assert.match(await saveExecutablePlan('/baskets/basket',signal,values,structuredClone(initial)),/计划已保存/);
 assert.deepEqual(global.__saves,[values,{...values,expected_version:3}],'Real save retries only version without changing input');
 fs.rmSync(output);console.log('PASS safe single CAS recovery; preserves changed plans/drafts/rounds/contracts; no retry on unknown writes or authorization/idempotency errors');
})().catch(e=>{console.error(e);process.exitCode=1});
