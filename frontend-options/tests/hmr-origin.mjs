import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import vm from 'node:vm';
import {resolveConfig} from 'vite';
// Exercise Vite's real client injection without starting a server or broker.
const entry=path.resolve('node_modules/vite/dist/client/client.mjs');
const source=await fs.readFile(entry,'utf8');
async function injected(){
 const config=await resolveConfig({},'serve');
 const plugin=config.plugins.find(p=>p.name==='vite:client-inject');
 await plugin.buildStart.call({});
 return plugin.transform.call({},source,entry);
}
function socket(code,url){
 const declarations=code.slice(code.indexOf('const importMetaUrl ='),code.indexOf('let socket;',code.indexOf('const importMetaUrl ='))).replace('import.meta.url',JSON.stringify(url));
 return vm.runInNewContext(declarations+';socketProtocol+"://"+socketHost',{URL});
}
delete process.env.VITE_OPTIONS_HMR_CLIENT_PORT;
const code=await injected();
for(const [url,expected] of [
 ['http://localhost:5175/options/@vite/client','ws://localhost:5175/options/__vite_hmr'],
 ['http://localhost:5173/options/@vite/client','ws://localhost:5173/options/__vite_hmr'],
 ['https://options.example/options/@vite/client','wss://options.example:/options/__vite_hmr'],
 ['https://options.example:8443/options/@vite/client','wss://options.example:8443/options/__vite_hmr']])assert.equal(socket(code,url),expected);
process.env.VITE_OPTIONS_HMR_CLIENT_PORT='5443';
assert.equal(socket(await injected(),'https://options.example/options/@vite/client'),'wss://options.example:5443/options/__vite_hmr');
delete process.env.VITE_OPTIONS_HMR_CLIENT_PORT;
// The unchanged Vite vendor client explains why a wrong socket endpoint is not
// harmless: non-clean close pings that endpoint, then reloads on HTTP 204.
assert.match(source,/await waitForSuccessfulPing\(protocol, hostAndPath\);\s*location.reload\(\)/);
console.log('PASS real Vite client uses current origin/port for HTTP and HTTPS; explicit port override remains supported.');
