const assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os');
const modules=process.env.ATI_NODE_MODULES||path.resolve(__dirname,'../node_modules');
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const outfile=path.join(os.tmpdir(),'ati-execution-review-'+process.pid+'.cjs');
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/execution-review.ts')],bundle:true,platform:'node',format:'cjs',outfile});
 const {executionReview}=require(outfile),dom=new JSDOM('<main></main>'),e=v=>String(v??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const fault={code:'GREEKS_MISSING',title:'缺少计划所需的真实风险敏感度数据',kind:'FAULT',combinations:2,unfilled_combinations:1,history_status:'HISTORICAL'},wait={...fault,code:'PROTECTION_INPUTS_REQUIRED',title:'等待保护数据',kind:'WAIT'},cleanup={...fault,code:'PROTECTION_CLOSED',title:'保护会话已结束',kind:'CLEANUP'},decision={...fault,code:'ENTRY_WINDOW_CLOSED',title:'开仓窗口结束',kind:'DECISION'};
 const issue={issue_id:'greeks',title:'真实 Greeks 与恢复',implementation:'IMPLEMENTED',fix:'代码已修改；数据缺失继续等待真实输入',revision:'test-revision',observations:[fault],verification_status:'AWAITING_MARKET_RETEST'};
 const review={observations:[fault,wait,cleanup,decision],issues:[issue]};
 dom.window.document.querySelector('main').innerHTML=executionReview(review,e);
 const text=dom.window.document.body.textContent;
 assert.match(text,/代码已修复/);assert.match(text,/待开市复验/);assert.match(text,/正常等待与复核/);assert.match(text,/退出与对账收尾/);assert.match(text,/交易条件与调度结果/);assert.match(text,/历史观察/);
 assert.doesNotMatch(text,/GREEKS_MISSING|PROTECTION_CLOSED|其他执行条件尚未齐备/);
 assert.equal(dom.window.document.querySelector('tbody').textContent.includes('等待保护数据'),false,'Normal waits must not appear as faults.');
 for(const [status,expected] of [['PAPER_BASELINE_PASSED',/故障恢复仍待复验/],['PAPER_RECOVERY_PASSED',/该场景故障出现后已完成真实开平仓/],['PAPER_CANCEL_CONFIRMED',/不计交易通过/],['HISTORICAL_EVIDENCE_ONLY',/不计本次复验/],['FAILED',/该次复验未通过/]]){
  issue.verification_status=status;issue.latest_retest={round_id:'private-round-id',trade_date:'2026-10-23',note:'Native result <script>bad()</script>'};
  dom.window.document.querySelector('main').innerHTML=executionReview(review,e);
  assert.match(dom.window.document.body.textContent,expected);assert.doesNotMatch(dom.window.document.body.textContent,/private-round-id/);assert.equal(dom.window.document.querySelectorAll('script').length,0);
 }
 dom.window.close();require('node:fs').rmSync(outfile,{force:true});console.log('PASS historical faults, waits, cleanup, decisions, repair vs baseline vs recovery/cancel validation, readable descriptions and escaped notes.');
})().catch(e=>{console.error(e);process.exitCode=1;});
