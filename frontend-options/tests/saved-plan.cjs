const assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os'),fs=require('node:fs'),esbuild=require('../node_modules/esbuild');
(async()=>{
 const file=path.join(os.tmpdir(),'saved-plan-'+process.pid+'.cjs');
 const api=`export const calls=[];export let mode='idle';export const setMode=v=>mode=v;
 export async function request(path,signal,body){calls.push({path,body});if(path.endsWith('/plans/save')){if(mode==='save-fails')throw Error('save refused');return {plan:{spec:{exit_policy:{initial_stop_value:'1',take_profit_value:'3'},order_policy:{entry_signed_limit:'2'}}},active_round_id:mode==='idle'?null:'round'};}
 if(path.endsWith('/control-context'))return {control_context:{exit_policy:{initial_stop_value:'.5'},requests:mode==='unavailable'?{}:{'revise-prices':{context:{account_id:'paper'},expected_version:7,expected_protection_version:4}},reprice_groups:mode==='unavailable'?[]:[{action:'OPEN',signed_limit:'1.5',request:{group_id:'group',expected_group_version:8}}]}};
 if(mode==='control-fails')throw Error('broker refused');return {resource_id:'native-receipt'};}`;
 await esbuild.build({stdin:{contents:`export {saveExecutablePlan} from './saved-plan';export {calls,setMode} from './api'`,resolveDir:path.resolve(__dirname,'../src')},bundle:true,platform:'node',format:'cjs',outfile:file,plugins:[{name:'mock',setup(b){b.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'mock'}));b.onLoad({filter:/.*/,namespace:'mock'},()=>({contents:api}));}}]});
 const {saveExecutablePlan,calls,setMode}=require(file),signal=new AbortController().signal;
 let message=await saveExecutablePlan('/baskets/b',signal,{expected_version:1});assert.match(message,/可以开始交易/);assert.equal(calls.length,1);
 calls.length=0;setMode('active');message=await saveExecutablePlan('/baskets/b',signal,{});
 assert.match(message,/修改已提交/);assert.equal(calls.find(c=>c.path.endsWith('/revise-prices')).body.expected_protection_version,4);assert.equal(calls.find(c=>c.path.endsWith('/reprice')).body.expected_group_version,8);assert.equal(calls.some(c=>/\/(start|confirm|preview)$/.test(c.path)),false);
 calls.length=0;setMode('unavailable');message=await saveExecutablePlan('/baskets/b',signal,{});assert.match(message,/尚未应用/);assert.equal(calls.some(c=>c.body&&c.path.includes('/rounds/')),false);
 setMode('control-fails');message=await saveExecutablePlan('/baskets/b',signal,{});assert.match(message,/未完成.*broker refused/);
 calls.length=0;setMode('save-fails');await assert.rejects(saveExecutablePlan('/baskets/b',signal,{}),/save refused/);assert.equal(calls.length,1);
 fs.rmSync(file);console.log('PASS saved settings, native live edits, unavailable/rejected controls and no implicit entry.');
})().catch(e=>{console.error(e);process.exitCode=1});
