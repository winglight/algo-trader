const assert=require('node:assert/strict'),path=require('node:path'),{spawnSync}=require('node:child_process');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules';
(async()=>{
 if(!process.argv.includes('--case')){
  const esbuild=require(path.join(modules,'esbuild')),source=path.resolve(__dirname,'../src');
  await esbuild.build({stdin:{contents:"export * from './research-time';export * from './research-plan';",resolveDir:source},bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-research-time.cjs',plugins:[{name:'isolated-api',setup(build){build.onResolve({filter:/^\.\/api$/},()=>({path:'api',namespace:'stub'}));build.onLoad({filter:/.*/,namespace:'stub'},()=>({contents:'export const request=(...args)=>globalThis.__research(...args);'}));}}]});
  for(const TZ of ['UTC','Asia/Shanghai','America/New_York']){const child=spawnSync(process.execPath,[__filename,'--case'],{env:{...process.env,TZ},encoding:'utf8'});process.stdout.write(child.stdout);process.stderr.write(child.stderr);assert.equal(child.status,0,TZ);}
  return;
 }
 const {JSDOM}=require(path.join(modules,'jsdom')),ui=require('/tmp/options-research-time.cjs');
 assert.equal(ui.researchNyInput('2026-10-19T13:30:00.123456Z'),'2026-10-19T09:30:00.123');
 assert.equal(ui.researchNyUTC('2026-10-19T09:30:00.123'),'2026-10-19T13:30:00.123Z');
 assert.equal(ui.researchNyUTC('2026-01-19T09:30'),'2026-01-19T14:30:00.000Z');
 assert.equal(ui.researchNyUTC('2028-02-29T12:34:56.007'),'2028-02-29T17:34:56.007Z');
 for(const value of ['2026-02-29T12:00','2026-10-19T24:00','2026-04-31T10:00','not-a-time','2026-10-19T09:30:00.1234'])assert.throws(()=>ui.researchNyUTC(value),/有效|非法/);
 assert.throws(()=>ui.researchNyUTC('2026-03-08T02:30'),/不存在/);assert.throws(()=>ui.researchNyUTC('2026-11-01T01:30'),/重复/);
 const fold='2026-11-01T06:30:00.123456Z';assert.equal(ui.researchNyUTC('2026-11-01T01:30:00.123',fold),fold,'Known fold occurrence and exact sub-ms original survive unchanged');
 assert.equal(ui.researchNyUTC('2026-10-19T09:30','2026-10-19T13:30:00.000000Z'),'2026-10-19T13:30:00.000000Z','Browser omission of zero seconds preserves original precision');
 const dom=new JSDOM('<div id="detail"></div><div id="proposal-results"></div>',{url:'http://localhost/options/baskets/owned'});
 for(const key of ['window','document','AbortController','FormData'])global[key]=key==='window'?dom.window:dom.window[key];
 const fixture=require('../../data/options/acceptance/fixtures/local-three-prototype-gaps.json').research,{original_target:original,valid_from:from,valid_until:until,item}=fixture;
 const detail=document.querySelector('#detail');detail.innerHTML=ui.researchPlan(item,String);let errors=[],calls=[],pending;
 global.__research=async(url,signal,body)=>{calls.push({url,body});return url.endsWith('/server-research-proposals')?{resource_id:'research'}:{variants:[]};};
 const signal=new AbortController();ui.bindResearchPlan(item,signal.signal,String,fn=>pending=fn(),()=>true,()=>true,()=>{},error=>errors.push(error.message));
 let form=document.querySelector('form');form.reportValidity=()=>true;
 const target=form.elements.namedItem('target_at');assert.equal(target.readOnly,true);assert.equal(target.value,'2026-10-19T14:30:00.123');assert.match(detail.textContent,/America\/New_York/);assert.match(target.closest('label').textContent,/纽约 ET/);
 const mode=form.querySelector('select');mode.value='server';mode.dispatchEvent(new dom.window.Event('change'));
 target.value='2030-01-01T01:00';form.dispatchEvent(new dom.window.Event('submit',{bubbles:true,cancelable:true}));await pending;
 assert.equal(calls[0].body.proposal.target_at,original,'Programmatic display edit cannot rewrite imported UTC target');assert.equal(calls[0].body.threshold.valid_from,from);assert.equal(calls[0].body.threshold.valid_until,until);
 calls=[];form.elements.namedItem('valid_from').value='2026-03-08T02:30';form.dispatchEvent(new dom.window.Event('submit',{bubbles:true,cancelable:true}));assert.equal(calls.length,0);assert.match(errors.at(-1),/不存在/);
 form.elements.namedItem('valid_from').value='2026-11-01T01:30';form.dispatchEvent(new dom.window.Event('submit',{bubbles:true,cancelable:true}));assert.equal(calls.length,0);assert.match(errors.at(-1),/重复/);
 signal.abort();dom.window.close();console.log('PASS research NY display/parse, invalid calendar/DST gap+fold, exact imported UTC and sub-ms retention under TZ='+process.env.TZ);
})().catch(error=>{console.error(error);process.exitCode=1});
