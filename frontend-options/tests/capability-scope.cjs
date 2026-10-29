const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const ts=require(process.env.TYPESCRIPT_PATH||'typescript');
function load(name, extras={}){
 const exports={};
 const source=fs.readFileSync(require('node:path').join(__dirname,'../src',name+'.ts'),'utf8');
 const result=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020},reportDiagnostics:true});
 assert.deepEqual(result.diagnostics,[]);
 vm.runInNewContext(result.outputText,{exports,require:()=>({request:()=>{},optionLegIcons:()=>'',auditBasketName:()=>'',auditStructureLabel:()=>'',auditReasonLabel:x=>x}),...extras});
 return exports;
}
const {accountPage}=load('account-page');
for(const state of [true,false]){
 const html=accountPage({structures:[{structure:'PUT_DEBIT_VERTICAL',route:'NATIVE',status:'IMPLEMENTED',capability_ready:state,reason_codes:[]}]},x=>String(x??''));
 assert.match(html,/Adapter 结构能力（非开始交易资格）/);
 assert.match(html,/资金模型支持范围.*尚未评估/);
 assert.doesNotMatch(html,/结构能力与账户权限交集|读取时能力齐备/);
 assert.match(html,state?/资金模型范围未评估/:/Adapter 读取时不可用/);
}
load('preflight');
console.log('capability scope rendering and TS transpilation passed');
