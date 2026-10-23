const assert=require('node:assert/strict'),path=require('node:path');
const esbuild=require(path.join(process.env.ATI_NODE_MODULES||'/app/node_modules','esbuild'));
(async()=>{
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/performance-format.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-performance-format.cjs'});
 const {performanceNumber:n,performanceMoney:m,performanceDuration:d}=require('/tmp/options-performance-format.cjs');
 assert.equal(m('123.456789'),'123.457'); assert.equal(m('-381'),'-381.000');assert.equal(m(0),'0.000');assert.equal(n('1.2345'),'1.23');
 for(const value of [null,undefined,'',NaN,Infinity,'bad',true]){assert.equal(n(value),'未知');assert.equal(m(value),'未知');assert.equal(d(value),'未知');}
 assert.equal(d('61.025'),'01:01:02');assert.equal(d('1500'),'25:00:00');assert.equal(d(0),'00:00:00');assert.equal(d(-1),'未知');
 process.stdout.write('PASS performance amount 3 digits, counts 2 digits, integer HH:MM:SS beyond 24 hours, unknowns preserved.\n');
})().catch(error=>{console.error(error);process.exitCode=1;});
