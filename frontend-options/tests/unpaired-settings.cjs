const assert=require('node:assert/strict'),path=require('node:path');
const modules=process.env.ATI_NODE_MODULES||'/app/node_modules';
const {JSDOM}=require(path.join(modules,'jsdom')),esbuild=require(path.join(modules,'esbuild'));
(async()=>{
 const dom=new JSDOM('<div id="app"></div>');global.document=dom.window.document;
 await esbuild.build({entryPoints:[path.resolve(__dirname,'../src/settings-page.ts')],bundle:true,platform:'node',format:'cjs',outfile:'/tmp/options-unpaired-settings.cjs'});
 const {settingsPage,bindSettings}=require('/tmp/options-unpaired-settings.cjs');
 const value={available:false,pairing:{connection_status:'UNCONFIGURED'}};
 document.querySelector('#app').innerHTML=settingsPage(value,String);
 assert.match(document.body.textContent,/研究上传未启用/);
 assert.match(document.body.textContent,/继续使用本地组合/);
 assert.equal(document.querySelector('form'),null);
 global.fetch=()=>assert.fail('Unpaired settings must not send a consent command');
 bindSettings(value,new AbortController().signal,String,()=>assert.fail('No reload'),()=>assert.fail('No error'),()=>assert.fail('Not dirty'));
 dom.window.close();console.log('PASS optional Studio pairing displays normal readiness, no consent form or writes.');
})().catch(error=>{console.error(error);process.exitCode=1;});
